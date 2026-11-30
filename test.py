"""Run the packaged QA configuration with python -m nmdb_seed."""

import argparse
import importlib
import json
import sys
from pathlib import Path

from .ticket_qa import coverage
from .runner import FEATURES, SeedError, run


DEFAULTS = Path(__file__).with_name("defaults.json")


def _use_existing_settings(config, only):
    if only and set(only) <= {"nrd", "update_nominations"}:
        return
    previous = Path("examples/app2.json")
    if previous.is_file():
        old = json.loads(previous.read_text(encoding="utf-8-sig"))
        if "platform" in old:
            config.setdefault("platform", old["platform"])
        mission = config["features"].get("mission_management")
        sample_files = old.get("features", {}).get("mission_management", {}).get("options", {}).get("qa_artifacts")
        if mission is not None and sample_files is not None:
            mission.setdefault("options", {}).setdefault("qa_artifacts", sample_files)
    selected = set(only or config["features"])
    if "platform" not in config and selected.intersection({"ew_tracks", "activity_reports"}):
        raise ValueError("Copy the existing top-level QA platform (platform_type and platform_instance_id) "
                         "into nmdb_seed/defaults.json for a linked full run.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed a configured sample dataset")
    parser.add_argument("--config", type=Path, default=DEFAULTS,
                        help="Seed configuration (default: nmdb_seed/defaults.json)")
    parser.add_argument("--bindings", default="nmdb_seed.nmdb_bindings",
                        help="Python module exporting HANDLERS and SESSIONS (default: nmdb_seed.nmdb_bindings)")
    parser.add_argument("--feature", choices=sorted(FEATURES), action="append",
                        help="Select a feature and its prerequisites. Repeat to select several.")
    parser.add_argument("--ticket-557", action="store_true",
                        help="Report all eight acceptance items and exit nonzero for incomplete coverage")
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text(encoding="utf-8-sig"))
        if args.config.resolve() == DEFAULTS.resolve() and args.bindings == "nmdb_seed.nmdb_bindings":
            _use_existing_settings(config, args.feature)
        bindings = importlib.import_module(args.bindings)
        report = run(config, bindings.HANDLERS, bindings.SESSIONS, args.feature)
    except SeedError as exc:
        if args.ticket_557:
            exc.report["ticket_557"] = coverage(exc.report)
        print(json.dumps(exc.report, indent=2), file=sys.stderr)
        return 1
    except (AttributeError, ImportError, OSError, ValueError, TypeError) as exc:
        if args.ticket_557:
            report = {"completed": {}, "error": str(exc)}
            report["ticket_557"] = coverage(report)
            print(json.dumps(report, indent=2), file=sys.stderr)
        else:
            print(str(exc), file=sys.stderr)
        return 2
    if args.ticket_557:
        report["ticket_557"] = coverage(report)
    print(json.dumps(report, indent=2))
    return int(args.ticket_557 and not report["ticket_557"]["passed"])


if __name__ == "__main__":
    raise SystemExit(main())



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


def _execution_order(features: dict, selected: list[str], linked: bool = False) -> list[str]:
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
        for dep in deps:
            visit(dep)
        active.pop()
        order.append(name)

    for name in selected:
        visit(name)
    return order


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
    if "platform" in config and (
        not isinstance(platform, dict)
        or platform.keys() != {"platform_type", "platform_instance_id"}
        or not all(isinstance(v, str) and v.strip() for v in platform.values())
    ):
        raise ValueError("platform requires platform_type and platform_instance_id")
    order = _execution_order(features, list(features) if only is None else only, platform is not None)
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
        try:
            with sessions[targets[name]]() as db:
                try:
                    options = deepcopy(features[name].get("options", {}))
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
                    db.commit()
                    completed[name] = snapshot
                except Exception:
                    db.rollback()
                    raise
        except Exception as exc:
            raise SeedError(name, exc, report) from exc
    return report


{
  "dataset": "qa-557-default",
  "features": {
    "nrd": {
      "options": {
        "count": 5,
        "output_dir": "Sample/generated/nrd",
        "technical": {
          "xsd": "app/schemas/xsd/tech.xsd",
          "root": "Root"
        },
        "tactical": {
          "xsd": "app/schemas/xsd/tact.xsd",
          "root": "Root"
        },
        "nomination_targets": {
          "table_prefix": "nrd_",
          "text_field": "name"
        }
      }
    },
    "sensor_catalog": {
      "depends_on": [
        "nrd"
      ]
    },
    "sensor_status": {
      "depends_on": [
        "sensor_catalog"
      ],
      "options": {
        "start_at": "2026-01-01T08:00:00+00:00"
      }
    },
    "mission_management": {
      "depends_on": [
        "sensor_catalog"
      ],
      "options": {
        "count": 5
      }
    },
    "ew_tracks": {
      "depends_on": [
        "mission_management"
      ],
      "options": {
        "track_count": 10,
        "points_per_track": 10
      }
    },
    "activity_reports": {
      "depends_on": [
        "ew_tracks"
      ],
      "options": {
        "submitted_by": "qa-seeding",
        "count": 10,
        "tracks_per_report": 3,
        "mission_linked_reports": 8
      }
    },
    "update_nominations": {
      "depends_on": [
        "nrd"
      ],
      "options": {
        "count": 10
      }
    }
  }
}



"""Generate the two QA documents, ingest them and then resolve nomination targets."""

import hashlib
import json
import tempfile
from pathlib import Path

from lxml import etree

from .xml_upload import XMLUploader, UploadRejected
from .xsd_fixture_generator.fixture_links import audit_links
from .xsd_fixture_generator.generate_xml import generate_document


KINDS = ("technical", "tactical")


def _store_json(path, value):
    with tempfile.TemporaryDirectory(dir=path.parent) as stage:
        temp = Path(stage) / path.name
        temp.write_text(json.dumps(value, indent=2), encoding="utf-8")
        temp.replace(path)


def _upload(api, plans, paths, kinds, state_dir):
    # Scope a receipt to the exact server, operation, request fields and file bytes.
    # A succeeded technical upload can therefore be reused if the tactical POST fails.
    key = hashlib.sha256(str(api.api.base_url).encode())
    for kind in kinds:
        key.update(json.dumps(plans[kind], sort_keys=True).encode())
        key.update(hashlib.sha256(paths[kind].read_bytes()).digest())
    receipt = state_dir / (key.hexdigest() + ".json")
    try:
        handle = receipt.open("x", encoding="utf-8")
    except FileExistsError:
        try:
            saved = json.loads(receipt.read_text(encoding="utf-8"))
        except ValueError:
            saved = {}
        if saved.get("confirmed"):
            return {k: {**saved["results"][k], "reused": True} for k in kinds}
        raise ValueError(f"An upload is running or its outcome is unknown. Check the API import log "
                         f"before retrying. Receipt: {receipt}") from None
    with handle:
        json.dump({"confirmed": False, "kinds": kinds, "state": "submitting"}, handle)
    try:
        if len(kinds) == 2:
            results = api.upload_pair(plans, paths)
        else:
            kind = kinds[0]
            results = {kind: api.upload(plans[kind], paths[kind])}
    except UploadRejected:
        receipt.unlink()
        raise
    except Exception as exc:
        raise ValueError(f"{exc}. Check import outcome before replaying. Receipt: {receipt}") from exc
    _store_json(receipt, {"confirmed": True, "results": results})
    return {k: {**results[k], "reused": False} for k in kinds}


def nrd(db, dataset, options, prior_results):
    if all(options[kind].get("xml") for kind in KINDS) and "output_dir" not in options:
        # Existing file-based configurations explicitly supply inputs to validate.
        for kind in KINDS:
            paths = options[kind]
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            schema = etree.XMLSchema(etree.parse(paths["xsd"], parser))
            schema.assertValid(etree.parse(paths["xml"], parser))
        result = {"validated_documents": list(KINDS), "mode": "validate_existing"}
        if "nomination_targets" in options:
            from .nomination_targets import discover_nomination_targets
            result.update(discover_nomination_targets(db, options["nomination_targets"]))
        return result
    count = options.get("count", 5)
    output = Path(options.get("output_dir", "Sample/generated/nrd")).resolve()
    output.mkdir(parents=True, exist_ok=True)
    reports = {}
    object_ids = set()
    with tempfile.TemporaryDirectory(dir=output) as stage:
        files = {}
        fingerprint = hashlib.sha256(dataset.encode())
        for kind in KINDS:
            config = options[kind]
            files[kind] = Path(stage) / f"{kind}.xml"
            reports[kind] = generate_document(
                xsd=config["xsd"], root=config.get("root"), output=files[kind],
                count=count, namespace=f"{dataset}/{kind}",
            )
            audit_links(etree.parse(str(files[kind])).getroot(), object_ids)
            fingerprint.update(hashlib.sha256(files[kind].read_bytes()).digest())
        folder = output / fingerprint.hexdigest()[:24]
        folder.mkdir(exist_ok=True)
        paths = {kind: folder / files[kind].name for kind in KINDS}
        for kind in KINDS:
            if paths[kind].exists():
                if paths[kind].read_bytes() != files[kind].read_bytes():
                    raise ValueError(f"Previously generated file has been modified: {paths[kind]}")
            else:
                files[kind].replace(paths[kind])
            reports[kind]["xml_path"] = str(paths[kind])
    _store_json(folder / "coverage.json", reports)

    with XMLUploader(options.get("upload")) as api:
        plans = api.prepare()
        jobs = [KINDS] if plans["technical"]["joint"] else [(kind,) for kind in KINDS]
        receipts = output / ".receipts"
        receipts.mkdir(exist_ok=True)
        uploads = {}
        for kinds in jobs:
            uploads.update(_upload(api, plans, paths, kinds, receipts))

    result = {"validated_documents": list(KINDS), "coverage_file": str(folder / "coverage.json"),
              "documents": reports, "uploads": uploads}
    if "nomination_targets" in options:
        from .nomination_targets import discover_nomination_targets

        result.update(discover_nomination_targets(db, options["nomination_targets"],
                                                  generated_ids=object_ids))
    return result







"""Generate one XML document and verify its per-entity coverage against a local XSD."""

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import tempfile
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5

from lxml import etree

if __package__:
    from .fixture_links import audit_links, resolve_links
    from .fixture_schema import Schema, XS
    from .fixture_values import accepts_value, class_values, sample_value
else:
    from fixture_links import audit_links, resolve_links
    from fixture_schema import Schema, XS
    from fixture_values import accepts_value, class_values, sample_value


@dataclass
class Particle:
    kind: str
    minimum: int = 1
    maximum: int | None = 1
    children: list = field(default_factory=list)
    attrs: list = field(default_factory=list)
    decl: object = None
    path: tuple = ()
    text: bool = False
    entity: bool = False
    covers: set = field(default_factory=set)


def kind(node):
    return etree.QName(node).localname


def children(node):
    return [child for child in node if isinstance(child.tag, str)
            and child.tag != XS + "annotation"]


def content(schema, typ):
    """Expand complex-content extension and attribute groups."""
    result = []
    for item in children(typ):
        tag = kind(item)
        if tag in ("complexContent", "simpleContent"):
            result.extend(content(schema, item))
        elif tag == "extension":
            base = schema.resolve(item, "complexType", item.get("base"))
            if base is not None:
                result.extend(content(schema, base))
            result.extend(content(schema, item))
        elif tag == "attributeGroup":
            result.extend(content(schema, schema.declaration(item)))
        elif tag == "restriction":
            raise ValueError(f"Complex type restriction unsupported at line {item.sourceline}")
        else:
            result.append(item)
    return result


def compile_particle(schema, use, parent=(), stack=(), repeated=False):
    name = kind(use)
    maximum = use.get("maxOccurs", "1")
    p = Particle(name, int(use.get("minOccurs", "1")),
                 None if maximum == "unbounded" else int(maximum))
    if p.maximum == 0:
        return p
    many = repeated or p.maximum != 1
    decl = schema.declaration(use)
    if name == "element":
        p.decl = decl
        p.path = (*parent, schema.tag(decl))
        typ = schema.type_of(decl)
        complex_type = typ is not None and typ.tag == XS + "complexType"
        if typ is not None and typ in stack:
            raise ValueError(f"Recursive type requires an explicit fixture at {p.path}")
        if decl.get("abstract") in ("true", "1") or decl.get("substitutionGroup"):
            raise ValueError(f"Substitution groups require explicit fixtures at {p.path}")
        p.text = not complex_type or typ.find(XS + "simpleContent") is not None
        if complex_type:
            for item in content(schema, typ):
                if kind(item) == "attribute":
                    if item.get("use") != "prohibited":
                        p.attrs.append(item)
                else:
                    p.children.append(compile_particle(schema, item, p.path, (*stack, typ)))
        # A singleton complex element is often just an envelope (e.g. Root/Items).
        # Inspect its immediate XML fields through any intervening XSD groups.
        p.entity = bool(parent) and (many or any(
            etree.QName(tag).localname == "ObjectId" for tag in direct_fields(p)
        ))
    elif name in ("group", "all", "sequence", "choice"):
        p.children = [compile_particle(schema, item, parent, stack, many)
                      for item in children(decl)]
        if name == "choice":
            p.children = [c for c in p.children if c.maximum != 0]
    else:
        raise ValueError(f"Unsupported xs:{name} under {parent}, line {use.sourceline}")
    p.covers = set().union(*(child.covers for child in p.children))
    if p.entity:
        p.covers.add(p.path)
    return p


def direct_fields(p):
    for child in p.children:
        if child.maximum == 0:
            continue
        if child.kind == "element":
            yield child.path[-1]
        else:
            yield from direct_fields(child)


class Writer:
    def __init__(self, schema, identity_seed):
        self.schema = schema
        self.counts = Counter()
        self.id_ordinals = Counter()
        self.serial = 0
        self.identity_seed = uuid5(NAMESPACE_URL, identity_seed)
        self.issued = set()
        self.declarations = {}

    def accepts(self, decl, value):
        return accepts_value(decl, value, self.schema.resolve)

    def classes_for(self, decl, preferred):
        return class_values(decl, preferred, self.schema.resolve)

    def object_id(self, decl, path):
        self.id_ordinals[path] += 1
        ordinal = self.id_ordinals[path]
        token = uuid5(self.identity_seed, json.dumps([path, ordinal], separators=(",", ":")))
        for candidate in (f"QA-{token}", str(token), token.hex):
            if candidate not in self.issued and self.accepts(decl, candidate):
                self.issued.add(candidate)
                return candidate
        # Some schemas restrict IDs to short strings, numbers or enum values.
        for offset in range(max(2, len(self.issued) + 1)):
            for start in (token.int % 2**31, ordinal):
                try:
                    candidate = sample_value(decl, start, offset, self.schema.resolve)
                except ValueError:
                    continue
                if candidate not in self.issued:
                    self.issued.add(candidate)
                    return candidate
        raise ValueError(f"Cannot generate a unique ObjectId at XSD line {decl.sourceline}")

    def need(self, p, goals):
        return sum(max(0, goals[path] - self.counts[path]) for path in p.covers)

    def value(self, node):
        self.serial += 1
        return sample_value(node, self.serial, 0, self.schema.resolve)

    def emit(self, p, parent, goals):
        if p.maximum == 0:
            return
        repetitions = 0
        while p.maximum is None or repetitions < p.maximum:
            before = self.need(p, goals)
            include_optional_value = repetitions == 0 and not p.covers
            if repetitions >= p.minimum and not before and not include_optional_value:
                break
            if p.kind == "element":
                el = etree.SubElement(parent, p.path[-1])
                if p.entity:
                    self.counts[p.path] += 1
                child_goals = goals
                if p.entity and p.children:
                    # Reserve descendant rows for future occurrences of this same
                    # parent so required child rows aren't all emitted in its first copy.
                    future = max(p.minimum - repetitions - 1, goals[p.path] - self.counts[p.path], 0)
                    if p.maximum is not None:
                        future = min(future, p.maximum - repetitions - 1)
                    if future:
                        child_goals = {path: max(self.counts[path], goals[path] - future)
                                       for path in p.covers}
                for use in p.attrs:
                    decl = self.schema.declaration(use)
                    val = use.get("fixed", use.get("default"))
                    el.set(self.schema.tag(decl), val if val is not None else self.value(decl))
                if p.text:
                    local = etree.QName(el).localname
                    if local in ("SourceId", "DestinationId", "SourceClass", "DestinationClass"):
                        self.declarations[el] = p.decl
                    if local == "ObjectId":
                        el.text = self.object_id(p.decl, p.path)
                    elif local not in ("SourceId", "DestinationId"):
                        el.text = self.value(p.decl)
                for child in p.children:
                    self.emit(child, el, child_goals)
            elif p.kind == "choice":
                if p.children:
                    branch = max(p.children, key=lambda child: self.need(child, goals))
                    self.emit(branch, parent, goals)
            else:
                for child in p.children:
                    self.emit(child, parent, goals)
            repetitions += 1
            if repetitions >= p.minimum and self.need(p, goals) == before:
                break


def recount(node, expected, counts, parent=()):
    path = (*parent, node.tag)
    if path in expected:
        counts[path] += 1
    for child in node:
        recount(child, expected, counts, path)


def generate_document(*, xsd, output, root=None, count=5, namespace=None):
    """Write exactly one validated XML with at least count rows per entity path."""
    if type(count) is not int or count < 1:
        raise ValueError("count must be a positive integer")
    if namespace is not None and (not isinstance(namespace, str) or not namespace.strip()):
        raise ValueError("namespace must be a nonempty string")
    schema_path = Path(xsd).resolve()
    dest = Path(output).resolve()
    if dest.suffix.lower() != ".xml" or dest == schema_path:
        raise ValueError("output must name an XML file distinct from the XSD")
    schema = Schema(schema_path)
    roots = [r for r in schema.globals if root is None or root in (r.get("name"), schema.tag(r))]
    if len(roots) != 1:
        choices = ", ".join(r.get("name") for r in schema.globals)
        raise ValueError(f"Choose one document root using --root. Available: {choices}")
    model = compile_particle(schema, roots[0])
    if not model.covers:
        raise ValueError("No entity paths found below the document root. Expected a repeating "
                         "element or a record with a direct ObjectId field.")

    identity_seed = namespace if namespace is not None else sha256(schema_path.read_bytes()).hexdigest()
    writer = Writer(schema, identity_seed)
    wrapper = etree.Element("fixture")
    writer.emit(model, wrapper, dict.fromkeys(model.covers, count))
    doc = wrapper[0]
    observed = Counter()
    recount(doc, model.covers, observed)
    missing = [f"{'/'.join(path)}={observed[path]}" for path in sorted(model.covers)
               if observed[path] < count]
    if missing:
        raise ValueError(f"One {schema.tag(roots[0])} document did not reach {count} per entity. "
                         "Check maxOccurs and exclusive choices for: " + ", ".join(missing))

    resolve_links(doc, writer.declarations, writer.accepts, writer.classes_for)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        staged = Path(tmp) / dest.name
        etree.ElementTree(doc).write(str(staged), encoding="UTF-8", xml_declaration=True,
                                     pretty_print=True)
        saved = etree.parse(str(staged))
        schema.validator.assertValid(saved)
        ids = set()
        endpoints = audit_links(saved.getroot(), ids)
        staged.replace(dest)

    return {"xml_path": str(dest), "schema": str(schema_path), "documents_validated": 1,
            "minimum_requested": count, "unique_object_ids": len(ids),
            "verified_endpoints": endpoints,
            "coverage": [{"path": list(path), "entries": observed[path]} for path in sorted(model.covers)]}


def generate(schema_path, root_name, count, out, namespace=None):
    """Legacy output-directory entry point, now producing one XML per schema."""
    out = Path(out)
    prior = list(out.glob(Path(schema_path).stem + "-[0-9][0-9][0-9].xml"))
    if prior:
        raise ValueError(f"Legacy numbered XML files exist in {out}. Choose a fresh output directory.")
    return generate_document(xsd=schema_path, root=root_name, count=count, namespace=namespace,
                             output=out / (Path(schema_path).stem + ".xml"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xsd", type=Path, required=True)
    parser.add_argument("--root", help="Document root name if the XSD has several global elements")
    parser.add_argument("--count", type=int, default=5, help="Minimum rows per entity in one document")
    parser.add_argument("--out", type=Path, required=True, help="Output directory")
    parser.add_argument("--namespace", help="Stable fixture identity scope, such as demo/catalog")
    args = parser.parse_args()
    try:
        report = generate(args.xsd, args.root, args.count, args.out, args.namespace)
        coverage = args.out / "coverage.json"
        coverage.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Generated {report['xml_path']} with {len(report['coverage'])} entity paths. "
              f"See {coverage}")
    except (OSError, ValueError, etree.LxmlError) as exc:
        parser.exit(1, f"Generation failed: {exc}\n")


if __name__ == "__main__":
    main()




"""Submit generated QA XML through upload operations declared by a FastAPI app."""

import math
import os
import re
import time
from contextlib import ExitStack
from pathlib import Path

import httpx


class UploadRejected(ValueError):
    """The server rejected the request before accepting an import."""


def _resolve(spec, obj):
    """Follow ordinary local OpenAPI component references."""
    seen = set()
    while "$ref" in obj:
        ref = obj["$ref"]
        if not ref.startswith("#/") or ref in seen:
            raise ValueError(f"Unsupported OpenAPI reference {ref}")
        seen.add(ref)
        obj = spec
        for part in ref[2:].split("/"):
            obj = obj[part.replace("~1", "/").replace("~0", "~")]
    return obj


def _file_field(spec, schema):
    schema = _resolve(spec, schema)
    if schema.get("type") == "array":
        return _file_field(spec, schema["items"])
    if schema.get("contentMediaType") in {"application/octet-stream", "application/xml", "text/xml"}:
        return True
    return schema.get("format") == "binary" or any(
        _file_field(spec, item) for item in schema.get("anyOf", [])
    )


_KINDS = {"technical": {"technical", "tech"}, "tactical": {"tactical", "tact", "tac"}}


def _words(text):
    return set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()))


def _select(spec, kind, selector):
    candidates = []
    for path, item in spec["paths"].items():
        if "post" not in item:
            continue
        op = item["post"]
        if selector:
            if selector in (path, op.get("operationId")):
                candidates.append((path, op))
            continue
        body = _resolve(spec, op.get("requestBody", {})).get("content", {})
        if not any(t in body for t in ("multipart/form-data", "application/xml", "text/xml")):
            continue
        label = " ".join([path, op.get("operationId", ""), op.get("summary", ""), *op.get("tags", [])])
        words = _words(label)
        if "nrd" not in words or not words.intersection({"upload", "ingest", "import"}):
            continue
        specific = set.union(*_KINDS.values()) & words
        if not specific or specific & _KINDS[kind]:
            candidates.append((path, op))
    if len(candidates) != 1:
        paths = [path for path, _ in candidates]
        raise ValueError(f"Set upload.operations.{kind} to its POST path or operationId; matches: {paths}")
    return candidates[0]


_COMPLETE = {"success", "succeeded", "successful", "ok", "completed", "done", "imported", "ingested"}
_PENDING = {"accepted", "pending", "queued", "running", "processing", "in_progress", "submitted", "started"}


def _receipt(res):
    media = res.headers.get("content-type", "").lower()
    if "text/html" in media:
        raise ValueError("Upload API returned an HTML page; check the QA API URL")
    if not res.content or "json" not in media:
        return None, None
    payload = res.json()
    rows = payload if isinstance(payload, list) else [payload]
    if isinstance(payload, dict):
        data = payload.get("data")
        rows += data if isinstance(data, list) else [data]

    status_url = None
    states = set()
    job = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        status_url = status_url or row.get("status_url")
        if row.get("success") is False or row.get("errors") or row.get("error"):
            raise ValueError("Upload API reported errors; check the QA import log")
        job |= any(k in row for k in ("job_id", "task_id", "status_url"))
        state = row.get("status", row.get("state"))
        if state is not None:
            states.add(str(state).strip().lower().replace(" ", "_").replace("-", "_"))
    if states - _COMPLETE - _PENDING:
        raise ValueError("Upload API returned a failed or unknown state; check the QA import log")
    if states & _PENDING or (job and not states):
        return "pending", status_url
    return ("completed" if states else None), status_url


class XMLUploader:
    def __init__(self, config=None):
        self.config = config or {}
        self.completion_timeout = float(self.config.get("completion_timeout", 120))
        if not math.isfinite(self.completion_timeout) or self.completion_timeout <= 0:
            raise ValueError("upload.completion_timeout must be a positive number of seconds")
        base = self.config.get("base_url") or os.getenv("NMDB_API_BASE_URL") or "http://127.0.0.1:8000"
        username = self.config.get("username") or os.getenv("NMDB_QA_USERNAME")
        self.api = httpx.Client(base_url=base.rstrip("/") + "/", timeout=120.0,
                                headers={"x-username": username} if username else {})

    def __enter__(self):
        self.api.__enter__()
        return self

    def __exit__(self, *args):
        return self.api.__exit__(*args)

    def prepare(self):
        """Resolve and check BOTH requests before callers submit either document."""
        route = self.config.get("openapi_path", "/openapi.json")
        if "://" in route or route.startswith("//"):
            raise ValueError("openapi_path must be a path on the configured QA API")
        res = self.api.get(route.lstrip("/"))
        res.raise_for_status()
        spec = res.json()
        plans = {kind: self._plan(spec, kind) for kind in _KINDS}
        tech, tact = plans.values()
        same_request = all(tech[key] == tact[key] for key in ("path", "params", "fields"))
        if same_request and tech["multi"] and tact["multi"]:
            tech["joint"] = tact["joint"] = True
        if tech["joint"] or tact["joint"]:
            if tech["joint"] != tact["joint"] or not same_request:
                raise ValueError("A paired upload requires the same operation, query and form fields for both documents")
            if tech["field"] == tact["field"] and not tech["multi"]:
                raise ValueError("A paired upload requires a distinct binary field per document")
        return plans

    def _plan(self, spec, kind):
        selector = self.config.get("operations", {}).get(kind)
        path, op = _select(spec, kind, selector)
        if not path.startswith("/") or path.startswith("//") or "{" in path:
            raise ValueError(f"{kind} upload requires a static API path; found {path}")
        params = self.config.get("params", {}).get(kind, {})
        fields = self.config.get("fields", {}).get(kind, {})
        declared = {}
        for item in [*spec["paths"][path].get("parameters", []), *op.get("parameters", [])]:
            prm = _resolve(spec, item)
            declared[prm["in"], prm["name"]] = prm
        for (loc, name), prm in declared.items():
            if not prm.get("required"):
                continue
            if (loc == "query" and name in params) or (loc == "header" and name in self.api.headers):
                continue
            raise ValueError(f"{kind} upload requires {loc} parameter {name!r}")
        if any(("query", name) not in declared for name in params):
            raise ValueError(f"{kind} upload.params contains an undeclared query parameter")

        body = _resolve(spec, op.get("requestBody", {})).get("content", {})
        joint = multi = False
        if "multipart/form-data" in body:
            schema = _resolve(spec, body["multipart/form-data"]["schema"])
            props = schema["properties"]
            files = [name for name, prop in props.items() if _file_field(spec, prop)]
            if len(files) == 2:
                assigned = self.config.get("file_fields", {}).get(kind)
                matches = [f for f in files if _words(f) & _KINDS[kind]]
                if assigned is not None:
                    matches = [f for f in files if f == assigned]
                if len(matches) != 1:
                    raise ValueError(f"Set upload.file_fields.{kind} to a binary field of {path}: {files}")
                field, joint = matches[0], True
            elif len(files) == 1:
                field = files[0]
                prop = _resolve(spec, props[field])
                multi = prop.get("type") == "array" and prop.get("maxItems", 2) >= 2
            else:
                raise ValueError(f"Expected one file or one technical/tactical pair for {path}: {files}")
            missing = set(schema.get("required", [])) - set(files) - fields.keys()
            if missing or fields.keys() - (props.keys() - set(files)):
                raise ValueError(f"Check upload.fields.{kind}; required extra fields: {sorted(missing)}")
            media = "multipart/form-data"
        else:
            media = next((t for t in ("application/xml", "text/xml") if t in body), None)
            if not media or fields:
                raise ValueError(f"{path} must declare XML or a multipart file body")
            field = None
        return dict(kind=kind, path=path, media=media, field=field, fields=fields, params=params, joint=joint, multi=multi)

    def upload(self, plan, xml_path):
        """Perform a single POST. Never replay a request after an ambiguous outcome."""
        path = Path(xml_path)
        if plan["joint"]:
            raise ValueError("Both documents must be submitted together for this operation")
        with path.open("rb") as stream:
            if plan["field"] is not None:
                args = dict(files={plan["field"]: (path.name, stream, "application/xml")}, data=plan["fields"])
            else:
                args = dict(content=stream, headers={"Content-Type": plan["media"]})
            return self._submit(plan, args, plan["kind"])

    def upload_pair(self, plans, paths):
        """Submit both documents together if the API declares a paired multipart form."""
        if not all(plan["joint"] for plan in plans.values()):
            raise ValueError("This operation expects separate uploads")
        with ExitStack() as stack:
            files = []
            for kind, plan in plans.items():
                path = Path(paths[kind])
                files.append((plan["field"], (path.name, stack.enter_context(path.open("rb")), "application/xml")))
            plan = plans["technical"]
            result = self._submit(plan, {"files": files, "data": plan["fields"]}, "technical/tactical")
            return {kind: dict(result) for kind in plans}

    def _submit(self, plan, args, kind):
        route = plan["path"]
        try:
            res = self.api.post(route.lstrip("/"), params=plan["params"], **args)
        except httpx.RequestError as exc:
            raise ValueError(f"{kind} upload outcome unknown; check the QA import log before retrying") from exc
        if not 200 <= res.status_code < 300:
            error = UploadRejected if res.status_code in {400, 401, 403, 404, 405, 413, 415, 422} else ValueError
            raise error(f"{kind} upload to {route} returned HTTP {res.status_code}; check the QA import log")
        state, status_url = _receipt(res)
        summary = {"http_status": res.status_code, "route": route}
        if res.status_code == 202 or state == "pending":
            location = res.headers.get("location") or status_url
            if not isinstance(location, str) or not location.strip():
                raise ValueError(f"{kind} upload pending without a status URL; check the QA import log before retrying")
            self._wait(res.request.url, location, kind)
            summary["completion_status"] = "completed"
        return summary

    def _wait(self, request_url, location, kind):
        url = request_url.join(location)
        if ((url.scheme, url.host, url.port) != (request_url.scheme, request_url.host, request_url.port)
                or url.username or url.password):
            raise ValueError(f"{kind} import status URL must be on the same QA API origin")
        deadline = time.monotonic() + self.completion_timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                res = self.api.get(url, timeout=min(remaining, 120.0))
            except httpx.RequestError as exc:
                raise ValueError(f"{kind} import status is unknown; check the QA import log before retrying") from exc
            if not 200 <= res.status_code < 300:
                raise ValueError(f"{kind} import status returned HTTP {res.status_code}; check the QA import log")
            state, _ = _receipt(res)
            if state == "completed" and res.status_code != 202:
                return
            if state is None and res.status_code != 202:
                raise ValueError(f"{kind} import status response has no completion state; check the QA import log")
            time.sleep(max(0, min(1.0, deadline - time.monotonic())))
        raise ValueError(f"{kind} import still pending at timeout; check the QA import log before retrying")


"""Find imported objects for the QA draft-proposal handler."""

from itertools import zip_longest

from sqlalchemy import Enum, MetaData, String, Table, any_, bindparam, func, inspect, select
from sqlalchemy.dialects.postgresql import ARRAY


def discover_nomination_targets(db, cfg, *, generated_ids=None):
    """Use actual object IDs from the import; preserve name-based QA configs."""
    conn = db.connection()
    field_name = cfg.get("text_field", "name")
    only_table = cfg.get("table")
    if only_table is not None:
        if not only_table.startswith("nrd_") or cfg.get("entity_type", only_table) != only_table:
            raise ValueError("Use the NRD table name as entity_type")
        tables = [only_table]
    else:
        prefix = cfg.get("table_prefix", "nrd_")
        if not isinstance(prefix, str) or not prefix.startswith("nrd_"):
            raise ValueError("table_prefix must start with nrd_")
        tables = sorted(t for t in inspect(conn).get_table_names(schema="public") if t.startswith(prefix))

    names = cfg.get("qa_names")
    if names is not None and (
        not isinstance(names, list) or not names
        or not all(isinstance(s, str) and s.strip() for s in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError("qa_names must contain distinct, nonempty QA names")
    prefix = cfg.get("qa_prefix", "QA-")
    if not isinstance(prefix, str) or not prefix.strip():
        raise ValueError("qa_prefix must be nonempty")

    imported = None if generated_ids is None else sorted(set(generated_ids))
    by_table = {}
    for name in tables:
        table = Table(name, MetaData(), schema="public", autoload_with=conn, resolve_fks=False)
        field = table.c.get(field_name)
        oid = table.c.get("object_id")
        if oid is None or field is None or not isinstance(field.type, String) or isinstance(field.type, Enum):
            if only_table:
                raise ValueError(f"{name} requires object_id and text field {field_name!r}")
            continue
        object_id = oid if isinstance(oid.type, String) else oid.cast(String)
        query = select(object_id, field).where(object_id.is_not(None), field.is_not(None))
        if imported is not None:
            query = query.where(object_id == any_(bindparam("source_ids", imported, type_=ARRAY(String))))
        if names is not None:
            query = query.where(field.in_(names))
        elif imported is None or "qa_prefix" in cfg:
            query = query.where(field.startswith(prefix, autoescape=True))
        if "to_be_removed" in table.c:
            removed = func.lower(table.c.to_be_removed.cast(String))
            query = query.where(func.coalesce(removed, "false") == "false")
        if "deleted_at" in table.c:
            query = query.where(table.c.deleted_at.is_(None))

        seen = set()
        rows = []
        for entity_id, current in db.execute(query.order_by(object_id)):
            if not entity_id.strip():
                continue
            if entity_id in seen:
                raise ValueError(f"Multiple active rows in {name} have object_id {entity_id!r}")
            seen.add(entity_id)
            rows.append({"entity_type": name, "entity_id": entity_id,
                         "field_name": field_name, "current_text": current})
        by_table[name] = rows

    if names is not None and only_table:
        by_name = {t["current_text"]: t for t in by_table[only_table]}
        if len(by_name) != len(by_table[only_table]) or set(names) != by_name.keys():
            raise ValueError(f"Expected one active {only_table}.{field_name} row for each configured QA name")
        by_table[only_table] = [by_name[value] for value in names]
    targets = [row for group in zip_longest(*by_table.values()) for row in group if row is not None]
    return {"qa_edit_targets": targets,
            "matching_targets_by_table": {name: len(rows) for name, rows in by_table.items()}}



"""Submit one draft EDIT proposal per imported QA target."""
import os
from uuid import NAMESPACE_URL, uuid5

import httpx
from sqlalchemy import select

from .enum_values import resolve_enum


def update_nominations(db, dataset, options, prior_results):
    from app.models.nrd.nrd_update_proposals import ProposedCellEdit as Edit
    from app.models.nrd.nrd_update_proposals import ProposedUpdate as Proposal

    targets = prior_results.get("nrd", {}).get("qa_edit_targets")
    if not isinstance(targets, list):
        raise ValueError("The nrd feature must return qa_edit_targets")
    count = options.get("count", len(targets))
    if type(count) is not int or count < 0:
        raise ValueError("update_nominations.options.count must be a nonnegative integer")
    if len(targets) < count:
        raise ValueError(f"Requested {count} draft proposals, found {len(targets)} matching QA objects. "
                         f"Shortfall {count - len(targets)}. No proposals submitted.")
    targets = targets[:count]
    if not targets:
        return {"ids": [], "created": 0, "reused": 0}
    owner = os.environ.get("NMDB_SEED_ACTOR_ID")
    base = os.environ.get("NMDB_API_BASE_URL", "http://localhost:8000")
    if not owner:
        raise ValueError("Set NMDB_SEED_ACTOR_ID to the QA proposal owner's ID")

    headers = {}
    if username := os.environ.get("NMDB_QA_USERNAME"):
        headers["x-username"] = username
    ids = []
    created = 0
    with httpx.Client(base_url=base.rstrip("/") + "/", headers=headers, timeout=30) as api:
        for target in targets:
            kind, obj, field = (target[k] for k in ("entity_type", "entity_id", "field_name"))
            suffix = uuid5(NAMESPACE_URL, f"{dataset}/{kind}/{obj}/{field}").hex[:12]
            new_value = f"QA-{suffix}"
            if new_value == target["current_text"]:
                raise ValueError(f"Proposed value already equals {kind}.{field} for {obj}")

            edit = {"entity_type": kind, "entity_id": obj, "field_name": field,
                    "delta_type": "EDIT", "proposed_value": new_value,
                    "value_type": "string", "field_label": field}
            query = select(Proposal.id, Proposal.status).join(
                Edit, Edit.proposed_update_id == Proposal.id
            ).where(
                Proposal.original_owner_id == owner, Proposal.is_deleted.is_(False),
                Edit.is_deleted.is_(False), Edit.entity_type == kind, Edit.entity_id == obj,
                Edit.field_name == field, Edit.delta_type == resolve_enum(Edit.delta_type, "EDIT"),
                Edit.proposed_value == new_value,
            )
            saved = db.execute(query).one_or_none()
            if saved is None:
                response = api.post("nrd-updates/proposals", json={
                    "original_owner_id": owner, "initial_edits": [edit],
                })
                if response.status_code not in (201, 409):
                    raise ValueError(f"Proposal for {obj}: HTTP {response.status_code} {response.text}")
                saved = db.execute(query).one_or_none()
                if saved is None:
                    if response.status_code == 409:
                        raise ValueError(f"Proposal conflict for {obj}: {response.text}")
                    raise ValueError(f"API returned 201 but the draft for {obj} is absent in the seeder DB")
                created += int(response.status_code == 201)
            if saved.status != resolve_enum(Proposal.status, "DRAFT"):
                raise ValueError(f"QA proposal {saved.id} has already left DRAFT")
            ids.append(str(saved.id))
    return {"ids": ids, "created": created, "reused": len(ids) - created}


"""Application bindings for the supplied NMDB QA model contracts."""
from app.core.database import SessionLocal

from nmdb_seed.catalog_qa import sensor_catalog, sensor_status
from nmdb_seed.nmdb_adapters import ew_tracks, mission_management
from nmdb_seed.nrd_qa import nrd
from nmdb_seed.nomination_qa import update_nominations
from nmdb_seed.report_qa import activity_reports

SESSIONS = {"nmdb": SessionLocal}
HANDLERS = {
    "nrd": nrd,
    "update_nominations": update_nominations,
    "sensor_catalog": sensor_catalog,
    "sensor_status": sensor_status,
    "mission_management": mission_management,
    "ew_tracks": ew_tracks,
    "activity_reports": activity_reports,
}


