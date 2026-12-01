"""Check the mission export API with one class record from the generated QA import."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from lxml import etree

from .xml_upload import XMLUploader

QA_CLASS = "SpacePlatformClass"


def _has_object(content, object_id):
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.fromstring(content, parser)
    if etree.QName(root).localname == "qa-sample":
        return False
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        key = etree.QName(elem).localname.replace("_", "").lower()
        if key == "objectid" and (elem.text or "").strip() == object_id:
            return True
        for name, value in elem.attrib.items():
            if etree.QName(name).localname.replace("_", "").lower() in {"id", "objectid"} and value == object_id:
                return True
    return False


def _ensure_export(api, state_dir, mission_id, object_id):
    route = f"missions/{mission_id}/exports/threat"
    key = hashlib.sha256(json.dumps([str(api.base_url), route, QA_CLASS, object_id]).encode()).hexdigest()
    receipt = state_dir / f"{key}.json"
    try:
        stream = receipt.open("x", encoding="utf-8")
    except FileExistsError:
        try:
            files = json.loads(receipt.read_text(encoding="utf-8"))["files"]
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Unconfirmed POST for {mission_id}. Check the QA API import/export log before retrying. Receipt: {receipt}") from exc
        state = "reused"
    else:
        with stream:
            json.dump({"mission_id": mission_id, "state": "submitting"}, stream)
        reply = api.post(route, json={"selections": [{"entity_type": QA_CLASS, "object_ids": [object_id]}]})
        if reply.status_code != 201:
            if reply.status_code in {400, 401, 403, 404, 405, 415, 422}:
                receipt.unlink()
            raise ValueError(f"Export POST for {mission_id} returned {reply.status_code}: {reply.text[:500]}")
        data = reply.json()
        count = data.get("exported_entity_count")
        if data.get("mission_id") != mission_id or not data.get("files") or type(count) is not int or count < 1:
            raise ValueError(f"Export for {mission_id} returned incomplete metadata. Inspect receipt {receipt}")
        files = [str(UUID(item["id"])) for item in data["files"]]
        with TemporaryDirectory(dir=state_dir) as temp:
            staged = Path(temp) / "receipt.json"
            staged.write_text(json.dumps({"mission_id": mission_id, "files": files}), encoding="utf-8")
            staged.replace(receipt)
        state = "created"

    matched = []
    for file_id in files:
        response = api.get(f"{route}/{UUID(file_id)}/download", headers={"accept": "application/xml"})
        response.raise_for_status()
        if _has_object(response.content, object_id):
            matched.append(file_id)
    if not matched:
        raise ValueError(f"Downloaded export for {mission_id} does not contain the QA ObjectId {object_id}")
    listing = api.get(route)
    listing.raise_for_status()
    listed = listing.json()
    listed_ids = {row["id"] for row in listed["exports"]}
    if listed.get("mission_id") != mission_id or not set(matched) <= listed_ids:
        raise ValueError(f"The export list for {mission_id} is missing a verified file")
    return state, matched


def check_qa_exports(nrd, missions, upload_options):
    if not all(kind in nrd.get("uploads", {}) for kind in ("technical", "tactical")):
        raise ValueError("QA export needs the generated NRD import from this run")
    technical = Path(nrd["documents"]["technical"]["xml_path"])
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    root = etree.parse(str(technical), parser)
    records = root.xpath("//*[local-name()=$tag or local-name()=$typed]/*[local-name()='ObjectId']/text()",
                         tag=QA_CLASS, typed=QA_CLASS + "Type")
    candidates = sorted(value.strip() for value in records if value.strip().startswith("QA-"))
    if not candidates:
        raise ValueError(f"The generated technical fixture contains no QA ObjectId for {QA_CLASS}")
    object_id = candidates[0]
    mission_ids = [str(UUID(value)) for value in missions["ids"]]
    if not mission_ids:
        raise ValueError("No committed QA mission IDs to check")
    state_dir = technical.parent.parent / ".receipts" / "mission-export-qa"
    state_dir.mkdir(parents=True, exist_ok=True)
    result = {"created": 0, "reused": 0, "verified_files_by_mission": {}}
    with XMLUploader(upload_options) as importer:
        for mission_id in mission_ids:
            state, files = _ensure_export(importer.api, state_dir, mission_id, object_id)
            result[state] += 1
            result["verified_files_by_mission"][mission_id] = files
    return result



"""Run selected sample-data features with their declared prerequisites."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from copy import deepcopy
from typing import Any

FEATURES = frozenset({
    "nrd", "update_nominations", "sensor_catalog", "sensor_status", "mission_management",
    "intercept_correlation", "ew_tracks", "activity_reports", "nec",
})


class SeedError(RuntimeError):
    """A feature failed. Completed features are recorded in report."""

    def __init__(self, feature: str, cause: Exception, report: dict):
        super().__init__(f"{feature}: {cause}")
        self.report = {**report, "failed": feature, "error": str(cause)}


# Defaults for linked QA runs that declare one shared platform.
_LINKED_PARENT = {
    "sensor_status": "sensor_catalog",
    "mission_management": "sensor_catalog",
    "ew_tracks": "mission_management",
    "activity_reports": "ew_tracks",
}


def _execution_order(
    features: dict, selected: list[str], linked: bool = False, *, fixture_platform: bool = False,
) -> list[str]:
    order: list[str] = []
    active: list[str] = []

    def visit(name: str) -> None:
        if name in order:
            return
        if name in active:
            raise ValueError("Dependency cycle: " + " -> ".join([*active, name]))
        if name not in features:
            raise ValueError(f"Missing feature configuration for {name!r}")
        settings = features[name]
        if not isinstance(settings, dict) or settings.keys() - {"depends_on", "options"}:
            raise ValueError(f"{name}: expected a feature object with depends_on/options")
        parent = _LINKED_PARENT.get(name) if linked else None
        deps = settings.get("depends_on", [parent] if parent else [])
        if not isinstance(deps, list) or not all(isinstance(key, str) for key in deps):
            raise ValueError(f"{name}.depends_on must be a list of feature names")
        if not isinstance(settings.get("options", {}), dict):
            raise ValueError(f"{name}.options must be an object")
        active.append(name)
        if name != "nrd" and "nrd" in features:
            visit("nrd")
        if fixture_platform and name == "mission_management":
            visit("sensor_catalog")
        for dep in deps:
            visit(dep)
        active.pop()
        order.append(name)

    for name in selected:
        visit(name)
    return order


def _shared_platform(value, source):
    if (not isinstance(value, dict)
            or value.keys() != {"platform_type", "platform_instance_id"}
            or not all(isinstance(v, str) and v.strip() for v in value.values())):
        raise ValueError(f"{source} requires platform_type and platform_instance_id")
    return value


def run(
    config: dict, handlers: dict[str, Callable], sessions: dict[str, Callable],
    only: list[str] | None = None,
) -> dict:
    """Each callback gets (session, dataset, options, previously committed results)."""
    if not isinstance(config, dict):
        raise ValueError("Expected a configuration object")
    dataset = config.get("dataset")
    if not isinstance(dataset, str) or not dataset.strip():
        raise ValueError("A nonempty dataset name is required")
    features = config.get("features")
    if not isinstance(features, dict) or not features:
        raise ValueError("Configure at least one feature")
    unknown = set(features) - FEATURES
    if unknown:
        raise ValueError(f"Unknown feature names: {sorted(unknown)}")
    if only is not None and (not isinstance(only, list) or not only
                             or not all(isinstance(k, str) for k in only)):
        raise ValueError("Feature selection must be a nonempty list of names")
    platform = config.get("platform")
    if "platform" in config:
        _shared_platform(platform, "platform")
    auto_platform = platform is None and {"nrd", "mission_management"} <= features.keys()
    order = _execution_order(
        features, list(features) if only is None else only,
        linked=auto_platform or platform is not None, fixture_platform=auto_platform,
    )
    resolve_platform = auto_platform and "sensor_catalog" in order
    targets = {name: "nec" if name == "nec" else "nmdb" for name in order}
    missing = [name for name in order if not callable(handlers.get(name))]
    if missing:
        raise ValueError(f"Missing feature handlers: {', '.join(missing)}")
    for target in dict.fromkeys(targets.values()):
        if not callable(sessions.get(target)):
            raise ValueError(f"Missing session factory for {target!r}")

    completed: dict[str, Any] = {}
    report = {"dataset": dataset, "completed": completed}
    for name in order:
        verify_export = False
        try:
            with sessions[targets[name]]() as db:
                try:
                    options = deepcopy(features[name].get("options", {}))
                    if name == "mission_management":
                        verify_export = options.pop("verify_qa_export", False)
                        if type(verify_export) is not bool:
                            raise ValueError("verify_qa_export must be true or false")
                        if verify_export and "nrd" not in completed:
                            raise ValueError("verify_qa_export requires the nrd feature")
                    if name == "nrd" and resolve_platform:
                        options["_resolve_fixture_platform"] = True
                    if platform is not None and name in {"sensor_catalog", "mission_management"}:
                        field, value = ("platform", platform) if name == "sensor_catalog" else ("platforms", [platform])
                        if field in options and options[field] != value:
                            raise ValueError(f"{name}.{field} conflicts with the shared platform")
                        options[field] = deepcopy(value)
                    if name in {"sensor_status", "mission_management"} and "created_by" not in options:
                        actor = os.environ.get("NMDB_SEED_ACTOR_ID")
                        if not actor:
                            raise ValueError("Set NMDB_SEED_ACTOR_ID to the QA user's UUID")
                        options["created_by"] = actor
                    result = handlers[name](db, dataset, options, deepcopy(completed))
                    if not isinstance(result, dict):
                        raise TypeError("A feature must return a JSON-compatible dictionary")
                    # Capture plain data before commit can expire ORM objects.
                    snapshot = json.loads(json.dumps(result, allow_nan=False))
                    if name == "nrd" and resolve_platform:
                        platform = _shared_platform(snapshot.get("fixture_platform"), "nrd.fixture_platform")
                    db.commit()
                    completed[name] = snapshot
                except Exception:
                    db.rollback()
                    raise
        except Exception as exc:
            raise SeedError(name, exc, report) from exc
        if verify_export:
            try:
                from .mission_export_qa import check_qa_exports

                upload = features["nrd"].get("options", {}).get("upload")
                completed[name]["qa_export"] = check_qa_exports(completed["nrd"], completed[name], upload)
            except Exception as exc:
                raise SeedError("mission_export_qa", exc, report) from exc
    return report
