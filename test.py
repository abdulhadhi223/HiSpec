"""NRD deletion policy. The caller owns the transaction."""

from collections.abc import Iterable, Mapping
from typing import Any

from lxml import etree
from sqlalchemy import Table, inspect, or_, select, text
from sqlalchemy.orm import Session

from app.core.enum import EntityDeletionMode as Mode
from app.core.error_codes import ErrorCode
from app.core.exception import InvalidNrdUploadError
from app.models.nrd import nrd_technical_models as tech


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
    """Collect NRD content models and owned child tables."""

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
    """Check whether existing NRD content is available."""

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
    """Clear approved NRD content for a complete EDB."""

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
    """Validate the replacement scope before deletion."""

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
    """Remove EM modes owned by deleted radar entities."""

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
    """Protect entities belonging to the other section."""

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
            _protect_references(db, protected)

    db.flush()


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

            # Subsequent ingestion with explicit deletion.
            if self.mode == Mode.TO_BE_REMOVED and marked:
                ids.add(key)
                continue

            # Single XML snapshot comparison.
            if self.mode == Mode.MISSING_RECORD:
                ids.add(key)

            # Normal ingestion, including first upload.
            yield el

    def finish(
        self,
        db: Session,
        upload_id: int,
        protected: set[Table],
    ) -> None:

        db.flush()

        if self.mode is None:
            return

        targets: list[Any] = []

        for (model, dictionary_id), ids in self.ids.items():

            if not ids and self.mode == Mode.TO_BE_REMOVED:
                continue

            scope = model.upload_id.is_not(None)

            if dictionary_id is not None:
                scope = scope & (
                    model.dictionary_type_id
                    == dictionary_id
                )

            if self.mode == Mode.MISSING_RECORD:
                stored = set(
                    db.scalars(
                        select(model.object_id)
                        .where(scope)
                    )
                )

                if None in stored or not ids.issubset(stored):
                    raise invalid(
                        "An incoming ObjectId "
                        "was not ingested."
                    )

                # Core missing-record comparison.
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

        _remove_targets(
            db,
            targets,
            upload_id,
            protected,
        )


def _protected(
    registry: Any,
    extra: tuple[type[Any], ...],
    sections: set[str],
) -> set[Table]:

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
    """Process a validated and flushed upload."""

    if (
        not files
        or (not is_edb and len(files) != 1)
        or not upload_log.is_valid
    ):
        raise invalid(
            "Expected one valid XML or a validated EDB."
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

    # Check once before processing any XML.
    existing = has_data(db, tables)

    # Full EDB replacement.
    if is_edb and mode == Mode.MISSING_RECORD:
        if existing:
            purge_nrd_data(db, tables)

        existing = False

    # First ingestion or fresh EDB replacement.
    changes = Changes(
        mode if existing else None
    )

    totals: dict[str, int] = {}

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

    changes.finish(
        db,
        upload_log.id,
        protected,
    )

    return totals


-----
    counts: dict[str, int] = {}

    for tag, handler, model in mappings:
        elements = _fa(technical, tag)

        for el in changes.rows(
            "Technical",
            model,
            elements,
        ):
            handler(db, el, upload_id)

            counts[tag] = counts.get(tag, 0) + 1

    rel_el = _f(
        technical,
        "TechnicalRelations",
    )

    if rel_el is not None:
        rel_count = ingest_technical_relations(
            db,
            rel_el,
            upload_id,
        )

        counts["TechnicalRelations"] = rel_count

    return counts
-----
    counts: dict[str, int] = {}

    for tag, handler, model in mappings:
        elements = _fa(tactical, tag)

        for el in changes.rows(
            "Tactical",
            model,
            elements,
        ):
            handler(db, el, upload_id)

            counts[tag] = counts.get(tag, 0) + 1

    rel_el = _f(
        tactical,
        "TacticalRelations",
    )

    if rel_el is not None:
        rel_count = ingest_tactical_relations(
            db,
            rel_el,
            upload_id,
        )

        counts["TacticalRelations"] = rel_count

    return counts
-----
def ingest_dictionaries(
    root: etree._Element,
    upload_id: int,
    db: Session,
    changes: Changes,
) -> dict[str, int]:

    section = _f(root, "Dictionaries")

    counts: dict[str, int] = {}

    if section is None:
        return counts

    for group in section:
        if not isinstance(group.tag, str):
            continue

        tag = _ln(group)

        version = parse_version(
            _t(_f(group, "Version"))
        )

        name = _t(_f(group, "Name"))

        dtype = upsert_dict_type(
            db,
            upload_id,
            tag,
            version,
            name,
        )

        if dtype.id is None:
            db.flush()

        entries = [
            el
            for el in group
            if isinstance(el.tag, str)
            and _ln(el) not in ("Name", "Version")
        ]

        for el in changes.rows(
            "Dictionaries",
            NrdDictionaryEntry,
            entries,
            dtype.id,
        ):
            entry = upsert_dictionary_entry(
                db,
                dtype.id,
                upload_id,
                el,
            )

            db.add(entry)

            counts[tag] = counts.get(tag, 0) + 1

    return counts

-----
def _ingest_document(
    xml_bytes: bytes,
    upload_log: tech.NrdUploadLog,
    db: Session,
    changes: Changes,
) -> dict[str, int]:

    root = parse_root(xml_bytes)

    counts: dict[str, int] = {}

    for handler in (
        ingest_dictionaries,
        ingest_technical,
        ingest_tactical,
    ):
        result = handler(
            root,
            upload_log.id,
            db,
            changes,
        )

        for tag, count in result.items():
            counts[tag] = (
                counts.get(tag, 0) + count
            )

    return counts


def ingest_files(
    db: Session,
    upload_log: tech.NrdUploadLog,
    xml_files: list[tuple[str, bytes]],
    deletion_mode: EntityDeletionMode,
    *,
    is_edb: bool,
) -> dict[str, int]:

    return ingest_validated(
        db,
        upload_log,
        xml_files,
        deletion_mode,
        is_edb=is_edb,
        registry=ExportService(),
        extra=(
            NrdDictionaryType,
            NrdDictionaryEntry,
            NrdAttachment,
        ),
        ingest=_ingest_document,
    )


def ingest_xml(
    xml_bytes: bytes,
    upload_log: tech.NrdUploadLog,
    db: Session,
    deletion_mode: EntityDeletionMode = (
        EntityDeletionMode.TO_BE_REMOVED
    ),
) -> dict[str, int]:

    lock_upload(db)

    return ingest_files(
        db,
        upload_log,
        [(upload_log.filename, xml_bytes)],
        deletion_mode,
        is_edb=False,
    )

-----
@staticmethod
def process_xml_files(
    xml_files: list[tuple[str, bytes]],
    attachments: dict[str, bytes] | None,
    db: Session,
    force: bool,
    deletion_mode: EntityDeletionMode = (
        EntityDeletionMode.TO_BE_REMOVED
    ),
    is_edb: bool = False,
    original_filename: str | None = None,
) -> list[UploadResponse]:

    try:
        if not xml_files or (
            not is_edb and len(xml_files) != 1
        ):
            raise invalid(
                "Expected one XML or one EDB."
            )

        lock_upload(db)

        if is_edb:
            results = NrdIngestionService._process_edb(
                xml_files=xml_files,
                attachments=attachments,
                db=db,
                force=force,
                deletion_mode=deletion_mode,
                original_filename=original_filename,
            )

        else:
            filename, data = xml_files[0]

            results = [
                NrdIngestionService._process_one_xml(
                    db=db,
                    xml_filename=filename,
                    xml_bytes=data,
                    force=force,
                    deletion_mode=deletion_mode,
                )
            ]

        if any(
            result.is_valid and not result.duplicate
            for result in results
        ):
            increment_nrd_revision(db)

        db.commit()

        return results

    except Exception:
        db.rollback()
        raise
-----
def _duplicate(
    db: Session,
    digest: str,
    files: list[tuple[str, bytes]],
    mode: EntityDeletionMode,
    force: bool,
) -> NrdUploadLog | None:

    if not can_skip(files, mode, force):
        return None

    latest = db.scalar(
        select(NrdUploadLog)
        .where(
            NrdUploadLog.is_valid.is_(True),
            NrdUploadLog.processed_at.is_not(None),
        )
        .order_by(NrdUploadLog.id.desc())
        .limit(1)
    )

    return (
        latest
        if latest is not None
        and latest.file_hash == digest
        else None
    )
    


