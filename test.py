"""Select and clear a validated NRD snapshot in the caller's transaction."""

from collections.abc import Mapping
from typing import Any

from lxml import etree
from sqlalchemy import Table, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.ddl import sort_tables

from app.core.error_codes import ErrorCode
from app.core.exception import DatabaseError, InvalidNrdUploadError


FULL = frozenset({"Dictionaries", "Technical", "Tactical"})


def _invalid(detail: str) -> InvalidNrdUploadError:
    return InvalidNrdUploadError(
        ErrorCode.INVALID_NRD_UPLOAD,
        detail=detail,
    )


def _unsafe(detail: str) -> DatabaseError:
    return DatabaseError(
        ErrorCode.INGESTION_FAILED,
        detail=detail,
    )


def _has_entities(
    section: etree._Element,
    models: Mapping[str, Any],
) -> bool:
    """Check whether a section contains a recognized entity."""

    for item in section:
        if not isinstance(item.tag, str):
            continue

        model = models.get(etree.QName(item).localname)

        if model is None or isinstance(model, Mapping):
            continue

        if (
            item.findtext(
                "{*}ObjectId",
                default="",
                namespaces={},
            )
            or ""
        ).strip():
            return True

    return False


def replacement_scope(
    xml_files: list[tuple[str, bytes]],
    technical: Mapping[str, Any],
    tactical: Mapping[str, Any],
    *,
    raw_xml: bool,
) -> frozenset[str]:
    """
    Determine which NRD sections should be replaced.

    Supported uploads:
    - Technical XML
    - Tactical XML
    - Complete EDB
    - Combined XML containing all three sections
    """

    if not xml_files or (raw_xml and len(xml_files) != 1):
        raise _invalid(
            "Expected one raw XML file or a nonempty EDB."
        )

    models = {
        "Technical": technical,
        "Tactical": tactical,
    }

    seen: set[str] = set()
    populated: set[str] = set()

    for _, data in xml_files:
        for name, section in _sections(data).items():
            seen.add(name)

            if name == "Dictionaries":
                ids = section.iterfind(
                    "*/*/{*}ObjectId",
                    namespaces={},
                )

                if any((item.text or "").strip() for item in ids):
                    populated.add(name)

            elif _has_entities(section, models[name]):
                populated.add(name)

    # Standalone Technical or Tactical XML
    if (
        raw_xml
        and seen in ({"Technical"}, {"Tactical"})
        and seen == populated
    ):
        return frozenset(seen)

    # Full EDB or combined XML
    if populated != FULL:
        missing = ", ".join(sorted(FULL - populated))

        raise _invalid(
            f"Missing or empty NRD sections: {missing}."
        )

    return FULL


def _sections(
    data: bytes,
) -> dict[str, etree._Element]:
    """Parse XML and identify the available NRD sections."""

    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        huge_tree=False,
    )

    try:
        root = etree.fromstring(
            data,
            parser=parser,
        )
    except etree.XMLSyntaxError as exc:
        raise _invalid(
            "Invalid XML in replacement upload."
        ) from exc

    sections: dict[str, etree._Element] = {}

    for child in root:
        if not isinstance(child.tag, str):
            continue

        name = etree.QName(child).localname

        if name in FULL:
            if name in sections:
                raise _invalid(
                    f"Repeated {name} section in one XML file."
                )

            sections[name] = child

    return sections


def _table(model: type[Any]) -> Table:
    """Return the SQLAlchemy table associated with an ORM model."""

    table = getattr(model, "__table__", None)

    if not isinstance(table, Table):
        raise _unsafe(
            "Expected a mapped NRD model."
        )

    return table


def replacement_tables(
    technical: Mapping[str, Any],
    tactical: Mapping[str, Any],
    *other_models: type[Any],
) -> set[Table]:
    """
    Collect NRD entity and relation tables
    from the existing export registries.
    """

    tables = {
        _table(model)
        for model in other_models
    }

    for registry in (technical, tactical):
        for value in registry.values():

            models = (
                value.values()
                if isinstance(value, Mapping)
                else (value,)
            )

            tables.update(
                _table(model)
                for model in models
            )

    return tables


def clear_previous_nrd(
    db: Session,
    upload_log_model: type[Any],
    current_upload_id: int,
    tables: set[Table],
    *,
    protected: set[Table] | frozenset[Table] = frozenset(),
    standalone_links: frozenset[Table] = frozenset(),
) -> None:
    """
    Clear previous NRD content before replacement.

    Preserve upload history and the current upload log.
    Delete dependent tables before parent tables.
    """

    log = _table(upload_log_model)

    if (
        not tables
        or log in tables
        or not standalone_links.issubset(tables)
    ):
        raise _unsafe(
            "Invalid NRD replacement table list."
        )

    if (
        current_upload_id is None
        or db.get(upload_log_model, current_upload_id) is None
    ):
        raise _unsafe(
            "Create and flush the new upload log first."
        )

    # Protect unrelated sections against shared tables
    # and declared foreign-key cascades.
    for table in protected | {log}:
        if table in tables or any(
            (fk.ondelete or "").upper()
            in {"CASCADE", "SET NULL", "SET DEFAULT"}
            and fk.column.table in tables
            for fk in table.foreign_keys
        ):
            raise _unsafe(
                f"Replacement could change protected table "
                f"{table.name}."
            )

    # Verify table ownership before deleting anything.
    for table in tables:
        if (
            "upload_id" not in table.c
            and table not in standalone_links
        ):
            raise _unsafe(
                f"Unverified ownership for {table.name}."
            )

    # Select all previous upload IDs.
    old_ids = select(log.c.id).where(
        log.c.id != current_upload_id
    )

    # Resolve foreign-key dependency order.
    ordered = sort_tables(
        sorted(
            tables,
            key=lambda t: t.fullname,
        )
    )

    # Delete child tables before parent tables.
    for table in reversed(ordered):
        stmt = table.delete()

        if "upload_id" in table.c:
            stmt = stmt.where(
                table.c.upload_id.in_(old_ids)
            )

        db.execute(stmt)

    # Verify cleanup before re-ingestion.
    if any(
        db.scalar(
            select(1).select_from(t).limit(1)
        ) is not None
        for t in tables
    ):
        raise _unsafe(
            "Unexpected NRD rows remain after cleanup."
        )




    @staticmethod
    def purge_nrd_data(
        db: Session,
        current_upload_id: int,
        xml_files: list[tuple[str, bytes]],
        *,
        raw_xml: bool = False,
    ) -> None:
        """
        Purge previous NRD data based on upload scope.

        Technical XML:
            Replace Technical entities and relations.

        Tactical XML:
            Replace Tactical entities and relations.

        Full EDB:
            Replace Technical, Tactical, dictionaries
            and attachments.
        """

        registry = ExportService()

        scope = replacement_scope(
            xml_files,
            registry.technical,
            registry.tactical,
            raw_xml=raw_xml,
        )

        # Technical entities and Technical relations
        tech = replacement_tables(
            registry.technical,
            {},
        )

        # Tactical entities and Tactical relations
        tact = replacement_tables(
            {},
            registry.tactical,
        )

        # Dictionaries and attachments
        extras = replacement_tables(
            {},
            {},
            *NRD_DICTIONARY_MODELS,
            NrdAttachment,
        )

        if scope == {"Technical"}:
            tables = tech
            protected = tact | extras

        elif scope == {"Tactical"}:
            tables = tact
            protected = tech | extras

        elif scope == FULL:
            tables = tech | tact | extras
            protected = set()

        else:
            raise InvalidNrdUploadError(
                ErrorCode.INVALID_NRD_UPLOAD
            )

        clear_previous_nrd(
            db,
            NrdUploadLog,
            current_upload_id,
            tables,
            protected=protected,
        )


-----
        db.add(upload_log)
        db.flush()

        ingestion_counts: dict[str, int] = {}

        if is_valid:

            if deletion_mode == EntityDeletionMode.MISSING_RECORD:
                NrdIngestionService.purge_nrd_data(
                    db,
                    upload_log.id,
                    [(xml_filename, xml_bytes)],
                    raw_xml=True,
                )

            ingestion_counts = ingest_xml(
                xml_bytes,
                upload_log,
                db,
                deletion_mode,
            )

        upload_log.processed_at = datetime.now(UTC)


----
        db.add(upload_log)
        db.flush()

        ingestion_counts: dict[str, int] = {}

        if metadata["overall_is_valid"]:

            if deletion_mode == EntityDeletionMode.MISSING_RECORD:
                NrdIngestionService.purge_nrd_data(
                    db,
                    upload_log.id,
                    xml_files,
                    raw_xml=False,
                )

            for _, xml_bytes in xml_files:
                counts = ingest_xml(
                    xml_bytes,
                    upload_log,
                    db,
                    deletion_mode,
                )

                for tag, count in counts.items():
                    ingestion_counts[tag] = (
                        ingestion_counts.get(tag, 0) + count
                    )


----- 


