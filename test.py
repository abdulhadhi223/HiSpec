"""NRD deletion policy. The caller validates the XML and owns the transaction."""

import logging
from collections.abc import Iterable, Mapping
from typing import Any

from lxml import etree
from sqlalchemy import Integer, Table, inspect, or_, select, text
from sqlalchemy.orm import Session

from app.core.enum import EntityDeletionMode as Mode
from app.core.error_codes import ErrorCode
from app.core.exception import InvalidNrdUploadError
from app.models.nrd import nrd_technical_models as tech


logger = logging.getLogger(__name__)


def invalid(message: str) -> InvalidNrdUploadError:
    return InvalidNrdUploadError(
        ErrorCode.INVALID_NRD_UPLOAD,
        detail=message,
    )


def lock_upload(db: Session) -> None:
    """Prevent concurrent NRD ingestion transactions."""

    db.execute(
        text("SELECT pg_advisory_xact_lock(72810, 726)")
    )


def content_tables(
    registry: Any,
    log: Table,
    *extra: type[Any],
) -> set[Table]:
    """Collect approved NRD models and their owned children."""

    pending: list[Any] = [
        *extra,
        tech.NrdTechEmModeType,
    ]

    for group in (
        registry.technical,
        registry.tactical,
    ):
        for value in group.values():
            pending.extend(
                value.values()
                if isinstance(value, Mapping)
                else [value]
            )

    tables = {
        table
        for table in log.metadata.tables.values()
        if table.info.get("nrd_content") is True
    }

    seen: set[type[Any]] = set()

    while pending:
        model = pending.pop()

        if model in seen:
            continue

        seen.add(model)
        tables.add(model.__table__)

        for rel in inspect(model).relationships:
            if rel.cascade.delete_orphan and not rel.viewonly:
                pending.append(rel.mapper.class_)

    if log in tables or any(
        table.metadata is not log.metadata
        for table in tables
    ):
        raise invalid("Invalid NRD content registry.")

    return tables


def has_data(
    db: Session,
    tables: set[Table],
) -> bool:
    """Check whether NRD data already exists."""

    checks = [
        select(1).select_from(table).exists()
        for table in tables
    ]

    return bool(
        db.scalar(select(or_(*checks)))
    )


def purge_nrd_data(
    db: Session,
    tables: set[Table],
) -> None:
    """Clear approved NRD content for a full EDB upload."""

    conn = db.connection()
    quote = conn.dialect.identifier_preparer

    names: list[str] = []

    for table in sorted(
        tables,
        key=lambda table: table.fullname,
    ):
        name = quote.format_table(
            table,
            use_schema=False,
        )

        schema = conn.schema_for_object(table)

        if schema is not None:
            name = (
                f"{quote.quote_schema(schema)}."
                f"{name}"
            )

        names.append(f"ONLY {name}")

    conn.exec_driver_sql(
        "TRUNCATE TABLE "
        + ", ".join(names)
        + " CONTINUE IDENTITY RESTRICT"
    )


def _field(
    el: etree._Element,
    name: str,
) -> str:
    """Read a direct XML child field."""

    child = el.find(
        "{*}" + name,
        namespaces={},
    )

    return (
        (child.text or "").strip()
        if child is not None
        else ""
    )


def parse_root(data: bytes) -> etree._Element:
    """Parse an NRD XML document."""

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )

    try:
        return etree.fromstring(
            data,
            parser=parser,
        )

    except etree.XMLSyntaxError as exc:
        raise invalid("Invalid NRD XML.") from exc


def can_skip(
    files: list[tuple[str, bytes]],
    mode: Mode,
    force: bool,
) -> bool:
    """Determine whether duplicate checking is applicable."""

    if force or mode == Mode.MISSING_RECORD:
        return False

    return not any(
        (flag.text or "").strip().upper()
        in {"TRUE", "1"}
        for _, data in files
        for flag in parse_root(data).iter(
            "{*}ToBeRemoved"
        )
    )


def check_snapshot(
    files: list[tuple[str, bytes]],
    registry: Any,
    is_edb: bool,
) -> set[str]:
    """Validate the replacement scope."""

    groups = {
        "Technical": registry.technical,
        "Tactical": registry.tactical,
    }

    full = {
        "Technical",
        "Tactical",
        "Dictionaries",
    }

    found: set[str] = set()

    for _, data in files:
        root = parse_root(data)

        for name in full:
            sections = root.findall(
                "{*}" + name,
                namespaces={},
            )

            if not sections:
                continue

            if len(sections) != 1:
                raise invalid(
                    f"Repeated {name} section."
                )

            section = sections[0]

            if name == "Dictionaries":
                entities = [
                    entry
                    for group in section
                    for entry in group
                ]

            else:
                entities = [
                    el
                    for el in section
                    if isinstance(el.tag, str)
                    and etree.QName(el).localname
                    in groups[name]
                    and not isinstance(
                        groups[name][
                            etree.QName(el).localname
                        ],
                        Mapping,
                    )
                ]

            if not any(
                _field(el, "ObjectId")
                for el in entities
            ):
                raise invalid(
                    f"Empty or unrecognized {name} section."
                )

            found.add(name)

    if is_edb and found != full:
        raise invalid(
            "A full EDB requires Dictionaries, "
            "Technical and Tactical."
        )

    if not is_edb and found not in (
        {"Technical"},
        {"Tactical"},
    ):
        raise invalid(
            "Upload one complete Technical or Tactical XML."
        )

    return found


def _delete_modes(
    db: Session,
    rows: list[Any],
    upload_id: int,
) -> None:
    """Delete EM modes owned by removed radar entities."""

    classes = {
        row.id
        for row in rows
        if isinstance(
            row,
            tech.NrdTechRadarClassType,
        )
    }

    instances = {
        row.id
        for row in rows
        if isinstance(
            row,
            tech.NrdTechRadarInstanceType,
        )
    }

    if not classes and not instances:
        return

    model = tech.NrdTechEmModeType

    linked = or_(
        model.radar_class_id.in_(classes),
        model.radar_instance_id.in_(instances),
    )

    allowed_classes = classes | {None}
    allowed_instances = instances | {None}

    for mode in db.scalars(
        select(model).where(linked)
    ):
        if (
            mode.upload_id in (None, upload_id)
            or mode.radar_class_id
            not in allowed_classes
            or mode.radar_instance_id
            not in allowed_instances
        ):
            raise invalid(
                "A retained radar or incoming record "
                "still uses this EM mode."
            )

        db.delete(mode)


def _protect_references(
    db: Session,
    protected: set[Table],
) -> None:
    """Protect records belonging to another NRD section."""

    for row in db.deleted:
        if row.__table__ in protected:
            raise invalid(
                "Deletion would change another NRD section."
            )

    for table in protected:
        for fk in table.foreign_keys:
            parent = fk.column.table

            values = {
                getattr(row, fk.column.key)
                for row in db.deleted
                if row.__table__ is parent
            }

            if values and db.scalar(
                select(1)
                .select_from(table)
                .where(fk.parent.in_(values))
                .limit(1)
            ):
                raise invalid(
                    "Another NRD section still refers "
                    "to an omitted entity."
                )


def _remove_targets(
    db: Session,
    targets: list[Any],
    upload_id: int,
    protected: set[Table],
) -> None:
    """Delete eligible entities and their owned children."""

    if any(
        row.upload_id == upload_id
        for row in targets
    ):
        raise invalid(
            "An entity was both upserted "
            "and selected for removal."
        )

    with db.no_autoflush:
        _delete_modes(
            db,
            targets,
            upload_id,
        )

        for row in targets:
            db.delete(row)

        if protected and targets:
            _protect_references(
                db,
                protected,
            )

    db.flush()


# -----------------------------------------------------
# NEW: Active link validation
# -----------------------------------------------------


def _string(value: Any) -> str:
    """Normalize enum and database field values."""

    value = getattr(
        value,
        "value",
        value,
    )

    return (
        ""
        if value is None
        else str(value).strip()
    )


def _xml_references(
    files: list[tuple[str, bytes]],
) -> Iterable[tuple[str, str, str]]:
    """Find active source and destination references in XML."""

    for _, data in files:
        root = parse_root(data)

        for node in root.iter(
            "{*}SourceId",
            "{*}DestinationId",
        ):
            link = node.getparent()

            if link is None:
                continue

            if _field(
                link,
                "ToBeRemoved",
            ).upper() in {"TRUE", "1"}:
                continue

            end = etree.QName(node).localname

            kind = _field(
                link,
                end.removesuffix("Id") + "Class",
            )

            label = (
                f"{etree.QName(link).localname}."
                f"{end}"
            )

            yield (
                _string(node.text),
                kind,
                label,
            )


def _stored_references(
    db: Session,
    tag: str,
    model: Any,
    keys: list[str],
) -> Iterable[tuple[str, str, str]]:
    """Find active references already stored in the database."""

    fields = model.__table__.info.get(
        "nrd_link_fields",
        {},
    )

    def column(name: str) -> Any:
        return getattr(
            model,
            fields.get(name, name),
            None,
        )

    source = column("source_id")
    destination = column("destination_id")

    # Protect records when endpoint columns cannot
    # be matched safely to XML ObjectIds.
    if any(
        col is None
        or isinstance(
            getattr(col, "type", None),
            Integer,
        )
        for col in (source, destination)
    ):
        if db.scalar(
            select(1)
            .select_from(model)
            .limit(1)
        ):
            for key in keys:
                yield (
                    key,
                    "",
                    f"{tag} (unmapped link endpoints)",
                )

        return

    columns = (
        source,
        column("source_class"),
        destination,
        column("destination_class"),
        column("to_be_removed"),
    )

    # Query matching IDs in batches.
    for offset in range(0, len(keys), 1000):
        chunk = keys[offset : offset + 1000]

        stmt = select(*columns).where(
            or_(
                source.in_(chunk),
                destination.in_(chunk),
            )
        )

        for src, sc, dst, dc, removed in db.execute(stmt):

            # Ignore inactive links.
            if _string(removed).upper() in {
                "TRUE",
                "1",
            }:
                continue

            yield (
                _string(src),
                _string(sc),
                f"{tag}.SourceId",
            )

            yield (
                _string(dst),
                _string(dc),
                f"{tag}.DestinationId",
            )


def _references(
    db: Session,
    registry: Any,
    files: list[tuple[str, bytes]],
    keys: list[str],
) -> Iterable[tuple[str, str, str]]:
    """Collect active XML and database references."""

    # Check incoming XML files.
    yield from _xml_references(files)

    # Check all registered Technical and Tactical links.
    for group in (
        registry.technical,
        registry.tactical,
    ):
        for relations in group.values():
            if isinstance(relations, Mapping):
                for tag, model in relations.items():
                    yield from _stored_references(
                        db,
                        tag,
                        model,
                        keys,
                    )


def _unlinked_targets(
    db: Session,
    targets: list[Any],
    upload_id: int,
    registry: Any,
    files: list[tuple[str, bytes]],
) -> list[Any]:
    """
    Filter entities selected for deletion.

    Keep entities referenced by active links.
    Log one warning per skipped entity.
    """

    by_id: dict[str, list[Any]] = {}

    for row in targets:
        by_id.setdefault(
            _string(row.object_id),
            [],
        ).append(row)

    keys = list(by_id)

    # Map XML entity class names to ORM models.
    kinds = {
        tag.casefold(): model
        for group in (
            registry.technical,
            registry.tactical,
        )
        for tag, model in group.items()
        if not isinstance(model, Mapping)
    }

    blocked: dict[int, str] = {}

    for key, kind, reference in _references(
        db,
        registry,
        files,
        keys,
    ):
        model = kinds.get(kind.casefold())

        for row in by_id.get(key, []):
            if model is None or isinstance(row, model):
                blocked.setdefault(
                    id(row),
                    reference,
                )

    allowed: list[Any] = []

    for row in targets:
        reason = blocked.get(id(row))

        if reason is None:
            allowed.append(row)

        else:
            logger.warning(
                "Skipped NRD deletion "
                "upload_id=%s model=%s "
                "object_id=%r reference=%r",
                upload_id,
                type(row).__name__,
                row.object_id,
                reason,
            )

    return allowed


# -----------------------------------------------------
# Entity deletion processing
# -----------------------------------------------------


class Changes:
    """Track entity ObjectIds during one ingestion."""

    def __init__(
        self,
        mode: Mode | None,
    ) -> None:

        self.mode = mode

        self.ids: dict[
            tuple[type[Any], int | None],
            set[str],
        ] = {}

        self.sections: set[str] = set()

    def rows(
        self,
        section: str,
        model: type[Any],
        elements: Iterable[etree._Element],
        dictionary_id: int | None = None,
    ) -> Iterable[etree._Element]:

        if (section == "Dictionaries") != (
            dictionary_id is not None
        ):
            raise invalid(
                "Missing dictionary scope."
            )

        ids = self.ids.setdefault(
            (model, dictionary_id),
            set(),
        )

        for el in elements:
            key = _field(el, "ObjectId")

            if not key:
                raise invalid(
                    f"Missing ObjectId in {section}."
                )

            self.sections.add(section)

            marked = _field(
                el,
                "ToBeRemoved",
            ).upper() in {"TRUE", "1"}

            # Collect explicitly marked ObjectIds.
            if (
                self.mode == Mode.TO_BE_REMOVED
                and marked
            ):
                ids.add(key)
                continue

            # Collect incoming ObjectIds for comparison.
            if self.mode == Mode.MISSING_RECORD:
                ids.add(key)

            # Continue with the existing upsert handler.
            yield el

    def finish(
        self,
        db: Session,
        upload_id: int,
        protected: set[Table],
        *,
        registry: Any,
        files: list[tuple[str, bytes]],
    ) -> None:
        """Apply deletions after all entities and links are processed."""

        db.flush()

        # First ingestion or fresh full EDB replacement.
        if self.mode is None:
            return

        targets: list[Any] = []

        for (
            model,
            dictionary_id,
        ), ids in self.ids.items():

            if (
                not ids
                and self.mode == Mode.TO_BE_REMOVED
            ):
                continue

            scope = model.upload_id.is_not(None)

            if dictionary_id is not None:
                scope = scope & (
                    model.dictionary_type_id
                    == dictionary_id
                )

            # Missing-record comparison.
            if self.mode == Mode.MISSING_RECORD:
                stored = set(
                    db.scalars(
                        select(model.object_id)
                        .where(scope)
                    )
                )

                if (
                    None in stored
                    or not ids.issubset(stored)
                ):
                    raise invalid(
                        "An incoming ObjectId "
                        "was not ingested."
                    )

                ids = stored - ids

            keys = list(ids)

            for start in range(0, len(keys), 1000):
                match = model.object_id.in_(
                    keys[start : start + 1000]
                )

                targets.extend(
                    db.scalars(
                        select(model).where(
                            scope,
                            match,
                        )
                    )
                )

        # NEW: Skip parents with active links.
        if (
            self.mode == Mode.TO_BE_REMOVED
            and targets
        ):
            targets = _unlinked_targets(
                db,
                targets,
                upload_id,
                registry,
                files,
            )

        # Delete only eligible entities.
        _remove_targets(
            db,
            targets,
            upload_id,
            protected,
        )


# -----------------------------------------------------
# Main ingestion entry point
# -----------------------------------------------------


def ingest_validated(
    db: Session,
    upload_log: Any,
    files: list[tuple[str, bytes]],
    mode: Mode,
    *,
    is_edb: bool,
    registry: Any,
    extra: tuple[type[Any], ...],
    ingest: Any,
) -> dict[str, int]:
    """Process a validated NRD upload."""

    if (
        not files
        or (not is_edb and len(files) != 1)
        or not upload_log.is_valid
    ):
        raise invalid(
            "Expected one valid XML "
            "or a validated EDB."
        )

    sections = (
        check_snapshot(
            files,
            registry,
            is_edb,
        )
        if mode == Mode.MISSING_RECORD
        else None
    )

    tables = content_tables(
        registry,
        upload_log.__table__,
        *extra,
    )

    # Determine first ingestion once per upload.
    existing = has_data(db, tables)

    # Full EDB replacement.
    if is_edb and mode == Mode.MISSING_RECORD:
        if existing:
            purge_nrd_data(
                db,
                tables,
            )

        existing = False

    changes = Changes(
        mode if existing else None
    )

    totals: dict[str, int] = {}

    # Process all XML files before applying deletion.
    for _, data in files:
        counts = ingest(
            data,
            upload_log,
            db,
            changes,
        )

        for tag, count in counts.items():
            totals[tag] = (
                totals.get(tag, 0) + count
            )

    if (
        sections is not None
        and sections != changes.sections
    ):
        raise invalid(
            "The parser did not ingest "
            "all required sections."
        )

    protected = (
        _protected(
            registry,
            extra,
            changes.sections,
        )
        if not is_edb
        else set()
    )

    # UPDATED: Pass registry and files for active link checks.
    changes.finish(
        db,
        upload_log.id,
        protected,
        registry=registry,
        files=files,
    )

    return totals


def _protected(
    registry: Any,
    extra: tuple[type[Any], ...],
    sections: set[str],
) -> set[Table]:
    """Identify tables belonging to the other NRD section."""

    protected: set[Table] = set()

    if sections in (
        {"Technical"},
        {"Tactical"},
    ):
        other = (
            registry.tactical
            if "Technical" in sections
            else registry.technical
        )

        protected.update(
            model.__table__
            for model in extra
        )

        for item in other.values():
            models = (
                item.values()
                if isinstance(item, Mapping)
                else [item]
            )

            protected.update(
                model.__table__
                for model in models
            )

    return protected
