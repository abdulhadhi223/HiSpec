@staticmethod
def purge_nrd_data(
    db: Session,
    current_upload_id: int,
    xml_files: list[tuple[str, bytes]],
) -> None:
    """Clear previous NRD content before full ingestion."""

    require_full_upload(xml_files)

    logger.info(
        "Starting NRD data cleanup for upload_id=%s",
        current_upload_id,
    )

    registry = ExportService()

    tables = replacement_tables(
        registry.technical,
        registry.tactical,
        *NRD_DICTIONARY_MODELS,
        NrdAttachment,
    )

    clear_previous_nrd(
        db,
        NrdUploadLog,
        current_upload_id,
        tables,
    )

    logger.info(
        "NRD cleanup staged for %s tables",
        len(tables),
    )

"""Full NRD replacement helpers."""

from collections.abc import Iterable, Mapping
from typing import Any

from lxml import etree
from sqlalchemy import Table, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.ddl import sort_tables


class InvalidNrdUpload(ValueError):
    """The selected upload operation cannot be applied safely."""


def require_full_upload(
    xml_files: Iterable[tuple[str, bytes]],
) -> None:
    """Check all XML members as one upload after XSD validation."""

    def roots() -> Iterable[etree._Element]:
        for _, data in xml_files:
            parser = etree.XMLParser(
                resolve_entities=False,
                no_network=True,
                load_dtd=False,
                huge_tree=False,
                remove_blank_text=True,
            )

            yield etree.fromstring(data, parser=parser)

    require_full_sections(roots())


def require_full_sections(
    roots: Iterable[etree._Element],
    required: frozenset[str] = frozenset(
        {"Dictionaries", "Technical", "Tactical"}
    ),
) -> None:
    """Verify that the full NRD upload contains required sections."""

    present = {
        etree.QName(child).localname
        for root in roots
        for child in root
        if isinstance(child.tag, str)
        and any(
            isinstance(item.tag, str)
            for item in child
        )
    }

    if not required or not required.issubset(present):
        raise InvalidNrdUpload(
            "The replacement upload is missing a required section."
        )


def _table(model: type[Any]) -> Table:
    """Return the SQLAlchemy table associated with an ORM model."""

    table = getattr(model, "__table__", None)

    if not isinstance(table, Table):
        raise InvalidNrdUpload(
            "Expected a mapped NRD model."
        )

    return table


def replacement_tables(
    technical: Mapping[str, Any],
    tactical: Mapping[str, Any],
    *other_models: type[Any],
) -> set[Table]:
    """Collect NRD entity and relationship tables."""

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
    standalone_links: frozenset[Table] = frozenset(),
) -> None:
    """
    Clear previous NRD content before full ingestion.

    Preserve upload history and the current upload log.
    Delete dependent tables before parent tables.
    """

    log = _table(upload_log_model)

    if (
        not tables
        or log in tables
        or not standalone_links.issubset(tables)
    ):
        raise InvalidNrdUpload(
            "Invalid NRD replacement table list."
        )

    if (
        current_upload_id is None
        or db.get(upload_log_model, current_upload_id) is None
    ):
        raise InvalidNrdUpload(
            "Create and flush the new upload log first."
        )

    # Verify table ownership before deleting any records.
    for table in tables:
        if (
            "upload_id" not in table.c
            and table not in standalone_links
        ):
            raise InvalidNrdUpload(
                f"Unverified ownership for {table.name}."
            )

    # Select all previous upload IDs.
    old_ids = select(log.c.id).where(
        log.c.id != current_upload_id
    )

    # Sort tables according to foreign key dependencies.
    sorted_tables = sort_tables(
        sorted(tables, key=lambda table: table.fullname)
    )

    # Delete child records before parent records.
    for table in reversed(sorted_tables):
        stmt = table.delete()

        if "upload_id" in table.c:
            stmt = stmt.where(
                table.c.upload_id.in_(old_ids)
            )

        db.execute(stmt)

    # Verify that previous NRD content has been cleared.
    for table in tables:
        remaining = db.scalar(
            select(1)
            .select_from(table)
            .limit(1)
        )

        if remaining is not None:
            raise InvalidNrdUpload(
                f"Rows remain in {table.name}."
            )
