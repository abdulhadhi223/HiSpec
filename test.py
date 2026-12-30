"""Apply NRD changes in the caller's upload transaction, after validation."""

import logging
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from lxml import etree
from sqlalchemy import (
    Table,
    and_,
    any_,
    bindparam,
    delete,
    func,
    inspect,
    literal,
    or_,
    select,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session
from sqlalchemy.sql import ColumnElement

from app.core.enum import EntityDeletionMode as Mode
from app.core.error_codes import ErrorCode
from app.core.exception import InvalidNrdUploadError
from app.models.nrd import nrd_technical_models as tech

logger = logging.getLogger(__name__)

Files = list[tuple[str, bytes]]
Owner = tuple[Table, int]
Scope = dict[Table, ColumnElement[bool]]

BATCH_SIZE = 1000


def invalid(message: str) -> InvalidNrdUploadError:
    """Return a validation error handled at the NRD request boundary."""
    return InvalidNrdUploadError(
        ErrorCode.INVALID_NRD_UPLOAD,
        detail=message,
    )


def lock_upload(db: Session) -> None:
    """Serialize ingestion until commit or rollback."""
    logger.debug("Waiting for NRD upload lock")

    db.execute(
        text("SELECT pg_advisory_xact_lock(72810, 726)")
    )

    logger.debug("NRD upload lock acquired")


def _picture_name(
    oid: str | None,
    picture: str | None,
) -> str:
    """Prefer the stored reference and derive an extensionless name when absent."""
    value = (picture or "").strip(" \t\r\n")

    if not value and oid:
        value = "Picture" + oid

    return (
        value
        if value.startswith("Picture") and len(value) > 7
        else ""
    )


def _picture_column(table: Table) -> Any:
    """Read the mapped Picture column or rely on the exact ObjectId convention."""
    key = table.info.get(
        "nrd_picture_column",
        "picture",
    )

    if key not in table.c and "nrd_picture_column" in table.info:
        raise invalid(
            "An NRD Picture column is not mapped."
        )

    return table.c.get(key)


@dataclass(frozen=True)
class AttachmentLookup:
    """Resolve stored pictures without loading files or using partial filename matches."""

    model: type[Any]
    owners: frozenset[Table]

    @classmethod
    def for_registry(
        cls,
        model: type[Any],
        registry: Any,
        groups: dict[str, set[Table]],
    ) -> "AttachmentLookup":
        """Recognize entity owners plus any additional table with an explicit Picture."""
        tables = {
            item.__table__
            for group in (
                registry.technical,
                registry.tactical,
            )
            for item in group.values()
            if not isinstance(item, Mapping)
            and hasattr(item, "object_id")
        }

        tables.update(
            table
            for group in groups.values()
            for table in group
            if _picture_column(table) is not None
        )

        return cls(
            model,
            frozenset(tables),
        )

    def snapshot(
        self,
        db: Session,
        candidates: set[str] | None = None,
    ) -> dict[Owner, str]:
        """Check only IDs and references that can match a stored picture filename."""
        if candidates is None:
            filename = self.model.filename

            candidates = set(
                db.scalars(
                    select(filename).where(
                        filename.startswith("Picture")
                    )
                )
            )

        result = {}
        names = sorted(candidates)

        for offset in range(0, len(names), BATCH_SIZE):
            batch = names[offset : offset + BATCH_SIZE]

            suffixes = [
                name.removeprefix("Picture")
                for name in batch
            ]

            for table in self.owners:
                oid = table.c.get("object_id")
                picture = _picture_column(table)

                filters = []

                if oid is not None:
                    filters.append(
                        oid.in_(suffixes)
                    )

                if picture is not None:
                    filters.append(
                        func.btrim(
                            picture,
                            " \t\r\n",
                        ).in_(batch)
                    )

                stmt = select(
                    table.c.id,
                    oid if oid is not None else literal(None),
                    picture if picture is not None else literal(None),
                ).where(
                    or_(*filters)
                )

                for key, object_id, value in db.execute(stmt):
                    name = _picture_name(
                        object_id,
                        value,
                    )

                    if name in candidates:
                        result[table, key] = name

        return result

    def cleanup(
        self,
        db: Session,
        candidates: set[str],
        upload_id: int,
    ) -> None:
        """Retain shared files, local files and any attachment outside the deleted owners."""
        if not candidates:
            return

        shared = set(
            self.snapshot(
                db,
                candidates,
            ).values()
        )

        names = sorted(
            candidates - shared
        )

        count = 0

        for offset in range(0, len(names), BATCH_SIZE):
            group = names[offset : offset + BATCH_SIZE]

            table = self.model.__table__

            matches = and_(
                table.c.filename.in_(group),
                table.c.upload_id.is_not(None),
            )

            _protect_references(
                db,
                {table: matches},
            )

            stmt = (
                delete(self.model)
                .where(matches)
                .returning(self.model.id)
            )

            count += len(
                db.scalars(stmt).all()
            )

        db.flush()

        logger.info(
            "NRD attachment cleanup upload_id=%s "
            "candidates=%d shared=%d staged=%d",
            upload_id,
            len(candidates),
            len(shared),
            count,
        )


@dataclass
class _LocalRows:
    """Preserve existing rows with NULL upload_id before a TBR upsert can claim them."""

    keys: set[tuple[Table, int | None, str]] = field(
        default_factory=set
    )

    original: dict[Table, set[int]] = field(
        default_factory=dict
    )

    filenames: set[str] = field(
        default_factory=set
    )

    skipped: int = 0

    def capture(
        self,
        db: Session,
        groups: dict[str, set[Table]],
        lookup: AttachmentLookup,
    ) -> None:
        """Index existing local identities by table and, for entries, dictionary."""
        tables: set[Table] = {
            lookup.model.__table__
        }

        for group in groups.values():
            tables.update(group)

        for table in tables:
            upload = table.c.get("upload_id")

            if upload is None or not upload.nullable:
                continue

            columns = [table.c.id]

            for key in (
                "object_id",
                "dictionary_type_id",
                "filename",
            ):
                if key in table.c:
                    columns.append(
                        table.c[key]
                    )

            picture = (
                _picture_column(table)
                if table in lookup.owners
                else None
            )

            if picture is not None:
                columns.append(
                    picture.label("_picture")
                )

            stmt = select(*columns).where(
                upload.is_(None)
            )

            for row in db.execute(stmt).mappings():
                self.original.setdefault(
                    table,
                    set(),
                ).add(row["id"])

                oid = row.get("object_id")

                if oid:
                    self.keys.add(
                        (
                            table,
                            row.get("dictionary_type_id"),
                            oid,
                        )
                    )

                if table is lookup.model.__table__:
                    self.filenames.add(
                        row["filename"]
                    )

                elif table in lookup.owners:
                    name = _picture_name(
                        oid,
                        row.get("_picture"),
                    )

                    if name:
                        self.filenames.add(name)

    def skip(
        self,
        model: type[Any],
        oid: str,
        dictionary: int | None = None,
    ) -> bool:
        """Keep the original row untouched and count the ignored XML element."""
        if (
            model.__table__,
            dictionary,
            oid,
        ) not in self.keys:
            return False

        self.skipped += 1

        return True

    def verify(
        self,
        db: Session,
    ) -> None:
        """Refuse indirect changes that would delete or reassign a local record."""
        for table, keys in self.original.items():
            retained = set(
                db.scalars(
                    select(table.c.id).where(
                        table.c.upload_id.is_(None)
                    )
                )
            )

            if not keys.issubset(retained):
                raise invalid(
                    "An NRD change would remove or claim a local row."
                )


def _owned_tables(
    models: Iterable[type[Any]],
) -> set[Table]:
    """Collect registered models and children explicitly owned through the ORM."""
    pending = list(models)

    seen: set[type[Any]] = set()

    while pending:
        model = pending.pop()

        if model in seen:
            continue

        seen.add(model)

        for rel in inspect(model).relationships:
            if rel.cascade.delete_orphan and not rel.viewonly:
                pending.append(
                    rel.mapper.class_
                )

    return {
        model.__table__
        for model in seen
    }


def _models(
    group: Mapping[str, Any],
) -> Iterable[type[Any]]:
    """Include top-level entities and the registry's nested relation models."""
    for value in group.values():
        if isinstance(value, Mapping):
            yield from value.values()
        else:
            yield value


def _sections(
    registry: Any,
    log: Table,
    dictionaries: tuple[type[Any], ...],
    attachment: Table,
) -> dict[str, set[Table]]:
    """Identify table ownership without matching prefixes or clearing audit tables."""
    groups = {
        "Technical": _owned_tables(
            [
                *_models(registry.technical),
                tech.NrdTechEmModeType,
            ]
        ),
        "Tactical": _owned_tables(
            _models(registry.tactical)
        ),
        "Dictionaries": _owned_tables(
            dictionaries
        ),
    }

    for table in log.metadata.tables.values():
        if table.info.get("nrd_content") is True:
            label = table.info.get("nrd_section")

            if label is None and any(
                table in group
                for group in groups.values()
            ):
                continue

            if label not in groups:
                raise invalid(
                    "An NRD content table needs a valid nrd_section."
                )

            groups[label].add(table)

    seen = {
        log,
        attachment,
    }

    for tables in groups.values():
        if tables & seen or any(
            table.metadata is not log.metadata
            for table in tables
        ):
            raise invalid(
                "Invalid or overlapping NRD table ownership."
            )

        seen.update(tables)

    return groups


def _check_database_actions(
    db: Session,
    scope: Scope,
) -> None:
    """Reject PostgreSQL cascade or SET actions absent from the ORM FK map.

    Resolve tables through the same schema translation as the actual DELETE.
    PostgreSQL already rejects conflicting NO ACTION or RESTRICT constraints.
    """
    conn = db.connection()

    quote = conn.dialect.identifier_preparer

    def name(table: Table) -> str:
        """Quote one possibly schema-translated SQLAlchemy table."""
        schema = conn.schema_for_object(table)

        prefix = (
            quote.quote_schema(schema) + "."
            if schema is not None
            else ""
        )

        return prefix + quote.format_table(
            table,
            use_schema=False,
        )

    mapped = {
        (
            name(fk.referred_table),
            name(child),
            tuple(
                pair.column.name
                for pair in fk.elements
            ),
            tuple(
                pair.parent.name
                for pair in fk.elements
            ),
        )
        for child in next(iter(scope)).metadata.tables.values()
        for fk in child.foreign_key_constraints
        if fk.referred_table in scope
    }

    query = text("""
        WITH known AS (
            SELECT
                label,
                pg_catalog.to_regclass(label) AS oid
            FROM unnest(
                CAST(:names AS text[])
            ) AS labels(label)
        )
        SELECT
            p.label,
            c.label,
            ARRAY(
                SELECT a.attname::text
                FROM unnest(f.confkey)
                    WITH ORDINALITY AS k(num, pos)
                JOIN pg_catalog.pg_attribute a
                    ON a.attrelid = f.confrelid
                    AND a.attnum = k.num
                ORDER BY k.pos
            ),
            ARRAY(
                SELECT a.attname::text
                FROM unnest(f.conkey)
                    WITH ORDINALITY AS k(num, pos)
                JOIN pg_catalog.pg_attribute a
                    ON a.attrelid = f.conrelid
                    AND a.attnum = k.num
                ORDER BY k.pos
            )
        FROM pg_catalog.pg_constraint f
        JOIN known p
            ON p.oid = f.confrelid
        LEFT JOIN known c
            ON c.oid = f.conrelid
        WHERE f.contype = 'f'
            AND f.confdeltype IN ('c', 'n', 'd')
            AND p.label = ANY(
                CAST(:targets AS text[])
            )
    """)

    targets = [
        name(table)
        for table in scope
    ]

    names = set(targets) | {
        entry[1]
        for entry in mapped
    }

    for parent, child, remote, local in db.execute(
        query,
        {
            "names": list(names),
            "targets": targets,
        },
    ):
        if (
            parent,
            child,
            tuple(remote),
            tuple(local),
        ) not in mapped:
            raise invalid(
                "A database cascade is missing from the NRD foreign key map."
            )


def _protect_references(
    db: Session,
    scope: Scope,
) -> None:
    """Block a physical foreign key from any retained row, including cascading FKs.

    Use the application's complete SQLAlchemy metadata. Text SourceId and
    DestinationId values are independent references and never block a removal.
    """
    if not scope:
        return

    _check_database_actions(
        db,
        scope,
    )

    metadata = next(iter(scope)).metadata

    for child in metadata.tables.values():
        retained = (
            ~scope[child]
            if child in scope
            else true()
        )

        for fk in child.foreign_key_constraints:
            parent = fk.referred_table

            if parent not in scope:
                continue

            selected = (
                select(parent)
                .where(scope[parent])
                .subquery()
            )

            matches = and_(
                *(
                    pair.parent == selected.c[pair.column.key]
                    for pair in fk.elements
                )
            )

            query = (
                select(1)
                .select_from(
                    child.join(
                        selected,
                        matches,
                    )
                )
                .where(retained)
                .limit(1)
            )

            if db.scalar(query):
                raise invalid(
                    "A retained row has a foreign key to an NRD deletion target."
                )


def _delete_order(
    tables: set[Table],
) -> Iterable[Table]:
    """Delete child tables before parents and reject unresolved FK cycles."""
    remaining = tables.copy()

    while remaining:
        parents = {
            fk.column.table
            for table in remaining
            for fk in table.foreign_keys
            if fk.column.table is not table
        }

        leaves = remaining - parents

        if not leaves:
            raise invalid(
                "The NRD deletion scope contains a foreign key cycle."
            )

        yield from sorted(
            leaves,
            key=lambda table: table.fullname,
        )

        remaining -= leaves


def _clear(
    db: Session,
    groups: dict[str, set[Table]],
    sections: set[str],
    before: dict[Owner, str],
) -> set[str]:
    """Replace full Technical or Tactical sections once. Descriptions always upsert."""
    names = sections & {
        "Technical",
        "Tactical",
    }

    tables: set[Table] = set().union(
        *(groups[name] for name in names)
    )

    order = list(
        _delete_order(tables)
    )

    _protect_references(
        db,
        {
            table: true()
            for table in tables
        },
    )

    candidates = {
        name
        for (table, _), name in before.items()
        if table in tables
    }

    for table in order:
        db.execute(
            delete(table)
        )

    db.expire_all()

    logger.info(
        "NRD replacement staged sections=%s tables=%d",
        ",".join(sorted(names)),
        len(order),
    )

    return candidates


def _field(
    el: etree._Element,
    name: str,
) -> str:
    """Read a direct XML child without matching a nested ObjectId."""
    child = el.find(
        "{*}" + name,
        namespaces={},
    )

    return (
        (child.text or "").strip()
        if child is not None
        else ""
    )


def parse_root(
    data: bytes,
) -> etree._Element:
    """Parse one XML document with external entity resolution disabled."""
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
        logger.debug(
            "Malformed NRD XML line=%s column=%s",
            exc.lineno,
            exc.offset,
        )

        raise invalid(
            "Invalid NRD XML."
        ) from exc


def can_skip(
    files: list[tuple[str, bytes]],
    mode: Mode,
    force: bool,
) -> bool:
    """Prevent a previous mode from hiding a flagged upload with the same hash."""
    if force or mode == Mode.REPLACE:
        return False

    return not any(
        (flag.text or "").strip().upper() in {
            "TRUE",
            "1",
        }
        for _, data in files
        for flag in parse_root(data).iter(
            "{*}ToBeRemoved"
        )
    )


def has_local_input(
    db: Session,
    files: Files,
    registry: Any,
) -> bool:
    """Detect a possible TBR skip before treating an unmarked NONE upload as a duplicate."""
    ids = {
        (node.text or "").strip()
        for _, data in files
        for node in parse_root(data).iter(
            "{*}ObjectId"
        )
    }

    for group in (
        registry.technical,
        registry.tactical,
    ):
        for model in _models(group):
            table = model.__table__

            upload = table.c.get("upload_id")

            if (
                upload is None
                or not upload.nullable
                or "object_id" not in table.c
            ):
                continue

            # A prior TBR upload may have skipped a local collision.
            stmt = select(
                table.c.object_id
            ).where(
                upload.is_(None)
            )

            if any(
                key in ids
                for key in db.scalars(stmt)
            ):
                return True

    return False


def _check_historic_locations(
    root: etree._Element,
    filename: str,
    seen: dict[str, str],
) -> None:
    """Reject duplicate location IDs before any replacement writes."""
    for node in root.iterfind(
        "{*}Tactical//{*}HistoricLocation"
    ):
        key = _field(
            node,
            "ObjectId",
        )

        where = f"{filename}:{node.sourceline}"

        if not key:
            raise invalid(
                f"Missing HistoricLocation ObjectId at {where}."
            )

        if key in seen:
            raise invalid(
                f"Duplicate HistoricLocation ObjectId "
                f"at {seen[key]} and {where}."
            )

        seen[key] = where


def check_snapshot(
    files: list[tuple[str, bytes]],
    registry: Any,
    is_edb: bool,
) -> set[str]:
    """Validate every member and resolve the complete scope before clearing rows."""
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

    seen_locations: dict[str, str] = {}

    for filename, data in files:
        root = parse_root(data)

        _check_historic_locations(
            root,
            filename,
            seen_locations,
        )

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


class _Flags:
    """Track a direct ObjectId within its model and optional dictionary scope."""

    def __init__(self) -> None:
        """Start with an empty set of decisions for this upload."""
        self.by_model: dict[
            tuple[type[Any], int | None],
            dict[str, bool],
        ] = {}

    def add(
        self,
        model: type[Any],
        oid: str,
        marked: bool,
        dictionary: int | None = None,
    ) -> None:
        """Reject conflicting instructions for the same row across members."""
        flags = self.by_model.setdefault(
            (model, dictionary),
            {},
        )

        if flags.setdefault(oid, marked) != marked:
            raise invalid(
                "Conflicting ToBeRemoved flags for one ObjectId."
            )

    def rows(
        self,
        db: Session,
        upload_id: int,
        *,
        marked_only: bool,
    ) -> Iterable[Any]:
        """Load matching rows in batches and detect an incomplete parser write."""
        for (model, dictionary), flags in self.by_model.items():
            keys = [
                oid
                for oid, marked in flags.items()
                if marked or not marked_only
            ]

            for start in range(0, len(keys), BATCH_SIZE):
                batch = keys[start : start + BATCH_SIZE]

                stmt = select(
                    model if marked_only else model.object_id
                ).where(
                    model.object_id.in_(batch),
                    model.upload_id == upload_id,
                )

                if dictionary is not None:
                    stmt = stmt.where(
                        model.dictionary_type_id == dictionary
                    )

                rows = list(
                    db.scalars(stmt)
                )

                observed = (
                    {
                        row.object_id
                        for row in rows
                    }
                    if marked_only
                    else set(rows)
                )

                if (
                    len(rows) != len(batch)
                    or observed != set(batch)
                ):
                    raise invalid(
                        "An incoming ObjectId was not ingested uniquely."
                    )

                if marked_only:
                    yield from rows


class _LinkRemovals(_Flags):
    """Collect link decisions while protecting pre-existing local link rows."""

    def collect(
        self,
        data: bytes,
        registry: Any,
        local: _LocalRows | None = None,
    ) -> bytes:
        """Use the link's model and own ObjectId, independently of either endpoint."""
        root = parse_root(data)

        changed = False

        for name, group in (
            ("TechnicalRelations", registry.technical),
            ("TacticalRelations", registry.tactical),
        ):
            for container in root.iter(
                "{*}" + name
            ):
                models = group.get(name, {})

                if not isinstance(models, Mapping):
                    raise invalid(
                        f"Expected a relation mapping for {name}."
                    )

                for node in list(container):
                    if not isinstance(node.tag, str):
                        continue

                    tag = etree.QName(node).localname

                    model = models.get(tag)

                    oid = _field(
                        node,
                        "ObjectId",
                    )

                    marked = _field(
                        node,
                        "ToBeRemoved",
                    ).upper() in {
                        "TRUE",
                        "1",
                    }

                    if (
                        not oid
                        or not hasattr(model, "object_id")
                        or not hasattr(model, "upload_id")
                    ):
                        if marked:
                            raise invalid(
                                f"Missing ObjectId or link mapping for {tag}."
                            )

                        continue

                    if local is not None and local.skip(
                        model,
                        oid,
                    ):
                        container.remove(node)
                        changed = True
                        continue

                    self.add(
                        model,
                        oid,
                        marked,
                    )

        return (
            etree.tostring(
                root,
                encoding="UTF-8",
            )
            if changed
            else data
        )


def _radar_modes(
    db: Session,
    rows: list[Any],
) -> Iterable[Any]:
    """Include owned EM modes created before or during the current upload."""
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

    stmt = select(model).where(
        or_(
            model.radar_class_id.in_(classes),
            model.radar_instance_id.in_(instances),
        )
    )

    for mode in db.scalars(stmt):
        if (
            mode.upload_id is None
            or (
                mode.radar_class_id is not None
                and mode.radar_class_id not in classes
            )
            or (
                mode.radar_instance_id is not None
                and mode.radar_instance_id not in instances
            )
        ):
            raise invalid(
                "An EM mode is local or shared with a retained radar."
            )

        yield mode


def _remove_targets(
    db: Session,
    rows: list[Any],
    allowed: set[Table],
    lookup: AttachmentLookup,
    before: dict[Owner, str],
) -> set[str]:
    """Flush explicit targets with their owned children and return their filenames."""
    if not rows:
        return set()

    direct = {
        id(row)
        for row in rows
    }

    direct_tables = {
        row.__table__
        for row in rows
    }

    ids: dict[Table, set[int]] = defaultdict(set)

    with db.no_autoflush:
        for row in rows:
            db.delete(row)

        for row in db.deleted:
            if (
                getattr(row, "upload_id", 0) is None
                or row.__table__ not in allowed
                or (
                    row.__table__ in direct_tables
                    and id(row) not in direct
                )
            ):
                raise invalid(
                    "An ORM cascade would delete a protected row."
                )

            ids[row.__table__].add(row.id)

        _protect_references(
            db,
            {
                table: table.c.id
                == any_(
                    bindparam(
                        None,
                        list(keys),
                        type_=ARRAY(table.c.id.type),
                    )
                )
                for table, keys in ids.items()
            },
        )

        current = (
            lookup.snapshot(db)
            if ids.keys() & lookup.owners
            else {}
        )

        names: set[str] = set()

        for table, keys in ids.items():
            for key in keys:
                for mapping in (
                    before,
                    current,
                ):
                    if name := mapping.get(
                        (table, key)
                    ):
                        names.add(name)

    db.flush()

    return names


class Changes:
    """Collect flags as the parser ingests every entity in the validated batch."""

    def __init__(
        self,
        mode: Mode | None = None,
    ) -> None:
        """Use upsert-only behavior when no deletion policy was supplied."""
        self.mode = (
            Mode.NONE
            if mode is None
            else mode
        )

        self.local = _LocalRows()

        self.links = _LinkRemovals()

        self.relations: set[Table] = set()

        self.entities = _Flags()

        self.removed_pictures: set[str] = set()

        self.retained_pictures: set[str] = set()

        self.sections: set[str] = set()

    def rows(
        self,
        section: str,
        model: type[Any],
        elements: Iterable[etree._Element],
        dictionary_id: int | None = None,
    ) -> Iterable[etree._Element]:
        """Yield even marked rows so all normal upsert handlers run before cleanup."""
        if (section == "Dictionaries") != (
            dictionary_id is not None
        ):
            raise invalid(
                "Missing dictionary scope."
            )

        for el in elements:
            key = _field(
                el,
                "ObjectId",
            )

            if not key:
                logger.debug(
                    "NRD missing ObjectId section=%s "
                    "model=%s line=%s",
                    section,
                    model.__name__,
                    el.sourceline,
                )

                raise invalid(
                    f"Missing ObjectId in {section}."
                )

            if self.local.skip(
                model,
                key,
                dictionary_id,
            ):
                continue

            self.sections.add(section)

            if (
                self.mode != Mode.NONE
                and section != "Dictionaries"
            ):
                marked = (
                    self.mode == Mode.TO_BE_REMOVED
                    and _field(
                        el,
                        "ToBeRemoved",
                    ).upper() in {
                        "TRUE",
                        "1",
                    }
                )

                self.entities.add(
                    model,
                    key,
                    marked,
                    dictionary_id,
                )

                # Some handlers accept Picture in XML without
                # persisting a separate Picture column.
                if name := _picture_name(
                    None,
                    _field(el, "Picture"),
                ):
                    pictures = (
                        self.removed_pictures
                        if marked
                        else self.retained_pictures
                    )

                    pictures.add(name)

            yield el

    def finish(
        self,
        db: Session,
        upload_id: int,
        groups: dict[str, set[Table]],
        lookup: AttachmentLookup,
        before: dict[Owner, str],
    ) -> set[str]:
        """Apply the batch's marked links before its explicitly marked parents."""
        if self.mode == Mode.REPLACE:
            list(
                self.entities.rows(
                    db,
                    upload_id,
                    marked_only=False,
                )
            )

            return set()

        if self.mode != Mode.TO_BE_REMOVED:
            return set()

        links = list(
            self.links.rows(
                db,
                upload_id,
                marked_only=True,
            )
        )

        parents = list(
            self.entities.rows(
                db,
                upload_id,
                marked_only=True,
            )
        )

        allowed = (
            groups.get("Technical", set())
            | groups.get("Tactical", set())
        )

        if any(
            row.__table__ not in allowed
            for row in links + parents
        ):
            raise invalid(
                "A deletion target is outside the registered NRD content."
            )

        # Logical links are independent.
        # Physical foreign keys must still be respected.
        link_tables = {
            row.__table__
            for row in links
        }

        names = _remove_targets(
            db,
            links,
            link_tables,
            lookup,
            before,
        )

        owned = list(
            _radar_modes(
                db,
                parents,
            )
        )

        allowed_entities = (
            _owned_tables(
                type(row)
                for row in parents + owned
            )
            & allowed
        ) - self.relations

        names.update(
            _remove_targets(
                db,
                owned + parents,
                allowed_entities,
                lookup,
                before,
            )
        )

        logger.info(
            "NRD explicit removal staged upload_id=%s "
            "links=%d entities=%d",
            upload_id,
            len(links),
            len(parents),
        )

        return names


def ingest_validated(
    db: Session,
    upload_log: Any,
    files: Files,
    mode: Mode | None = None,
    *,
    is_edb: bool,
    registry: Any,
    extra: tuple[type[Any], ...],
    ingest: Callable[
        [bytes, Any, Session, Changes],
        dict[str, int],
    ],
    attachment_model: type[Any],
    save_attachments: Callable[
        [frozenset[str]],
        None,
    ] | None = None,
) -> dict[str, int]:
    """Apply one validated upload.

    The caller owns the lock, upload log and transaction.

    Pass dictionary models in extra. Supply attachments separately.
    Each member is processed once. Counts report parser upserts,
    including marked records.
    """
    if (
        not files
        or (not is_edb and len(files) != 1)
        or not upload_log.is_valid
        or upload_log.id is None
    ):
        raise invalid(
            "Expected one valid XML or a validated EDB "
            "and a flushed upload log."
        )

    mode = (
        Mode.NONE
        if mode is None
        else Mode(mode)
    )

    changes = Changes(mode)

    expected = (
        check_snapshot(
            files,
            registry,
            is_edb,
        )
        if mode == Mode.REPLACE
        else None
    )

    if attachment_model.__table__ is upload_log.__table__:
        raise invalid(
            "An upload log cannot be an attachment."
        )

    logger.info(
        "NRD ingestion plan upload_id=%s "
        "source=%s mode=%s files=%d",
        upload_log.id,
        "EDB" if is_edb else "XML",
        mode.value,
        len(files),
    )

    names: set[str] = set()

    before: dict[Owner, str] = {}

    groups: dict[str, set[Table]] = {}

    lookup = AttachmentLookup(
        attachment_model,
        frozenset(),
    )

    if mode != Mode.NONE:
        groups = _sections(
            registry,
            upload_log.__table__,
            extra,
            lookup.model.__table__,
        )

        lookup = AttachmentLookup.for_registry(
            attachment_model,
            registry,
            groups,
        )

        db.flush()

        before = lookup.snapshot(db)

    if mode == Mode.TO_BE_REMOVED:
        changes.local.capture(
            db,
            groups,
            lookup,
        )

        changes.relations = {
            model.__table__
            for group in (
                registry.technical,
                registry.tactical,
            )
            for relations in group.values()
            if isinstance(relations, Mapping)
            for model in relations.values()
        }

    if expected:
        names = _clear(
            db,
            groups,
            expected,
            before,
        )

    totals: dict[str, int] = {}

    for index, (_, data) in enumerate(
        files,
        start=1,
    ):
        logger.debug(
            "NRD processing member upload_id=%s "
            "member=%d/%d",
            upload_log.id,
            index,
            len(files),
        )

        if mode == Mode.TO_BE_REMOVED:
            data = changes.links.collect(
                data,
                registry,
                changes.local,
            )

        for tag, count in ingest(
            data,
            upload_log,
            db,
            changes,
        ).items():
            totals[tag] = (
                totals.get(tag, 0)
                + count
            )

    if expected and expected != changes.sections:
        raise invalid(
            "The parser did not ingest all required sections."
        )

    db.flush()

    if save_attachments is not None:
        save_attachments(
            frozenset(
                changes.local.filenames
            )
        )

        db.flush()

    if changes.local.skipped:
        logger.info(
            "NRD local rows preserved upload_id=%s "
            "skipped=%d",
            upload_log.id,
            changes.local.skipped,
        )

    names.update(
        changes.finish(
            db,
            upload_log.id,
            groups,
            lookup,
            before,
        )
    )

    names.update(
        changes.removed_pictures
    )

    if names:
        lookup.cleanup(
            db,
            names - changes.retained_pictures,
            upload_log.id,
        )

    changes.local.verify(db)

    logger.debug(
        "NRD batch staged upload_id=%s "
        "sections=%s processed=%d",
        upload_log.id,
        ",".join(sorted(changes.sections)),
        sum(totals.values()),
    )

    return totals


----
def ingest_dictionaries(
    root: etree._Element,
    upload_id: int,
    db: Session,
    changes: Changes,
) -> dict[str, int]:
    """Upsert supplied dictionary types and entries and preserve all omitted data."""
    section = _f(
        root,
        "Dictionaries",
    )

    counts: dict[str, int] = {}

    if section is None:
        return counts

    for group in section:
        if not isinstance(group.tag, str):
            continue

        tag = _ln(group)

        version = parse_version(
            _t(
                _f(group, "Version")
            )
        )

        name = _t(
            _f(group, "Name")
        )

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
            and _ln(el) not in (
                "Name",
                "Version",
            )
        ]

        for el in changes.rows(
            "Dictionaries",
            NrdDictionaryEntry,
            entries,
            dtype.id,
        ):
            db.add(
                upsert_dictionary_entry(
                    db,
                    dtype.id,
                    upload_id,
                    el,
                )
            )

            counts[tag] = counts.get(tag, 0) + 1

    return counts

----

def _ingest_document(
    xml_bytes: bytes,
    upload_log: tech.NrdUploadLog,
    db: Session,
    changes: Changes,
) -> dict[str, int]:
    """Process one XML member and log a summary for each populated section."""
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

        if result and logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "NRD XML section processed upload_id=%s "
                "handler=%s types=%d processed=%d",
                upload_log.id,
                handler.__name__,
                len(result),
                sum(result.values()),
            )

        for tag, count in result.items():
            counts[tag] = (
                counts.get(tag, 0)
                + count
            )

    return counts

----
def ingest_files(
    db: Session,
    upload_log: tech.NrdUploadLog,
    xml_files: list[tuple[str, bytes]],
    deletion_mode: EntityDeletionMode = EntityDeletionMode.NONE,
    *,
    is_edb: bool,
    save_attachments: Callable[
        [frozenset[str]],
        None,
    ] | None = None,
) -> dict[str, int]:
    """Stage all members and attachments inside the caller's transaction."""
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
        ),
        attachment_model=NrdAttachment,
        ingest=_ingest_document,
        save_attachments=save_attachments,
    )

----
def ingest_xml(
    xml_bytes: bytes,
    upload_log: tech.NrdUploadLog,
    db: Session,
    deletion_mode: EntityDeletionMode = EntityDeletionMode.NONE,
) -> dict[str, int]:
    """Run an already validated standalone document in the caller's transaction."""
    lock_upload(db)

    return ingest_files(
        db,
        upload_log,
        [
            (
                upload_log.filename,
                xml_bytes,
            )
        ],
        deletion_mode,
        is_edb=False,
    )

----
def _duplicate(
    db: Session,
    digest: str,
    files: list[tuple[str, bytes]],
    mode: EntityDeletionMode,
    force: bool,
) -> NrdUploadLog | None:
    """Reuse only the latest completed valid upload when skipping is safe."""
    if not can_skip(
        files,
        mode,
        force,
    ):
        return None

    latest = db.scalar(
        select(NrdUploadLog)
        .where(
            NrdUploadLog.is_valid.is_(True),
            NrdUploadLog.processed_at.is_not(None),
        )
        .order_by(
            NrdUploadLog.id.desc()
        )
        .limit(1)
    )

    if latest is None or latest.file_hash != digest:
        return None

    if (
        mode == EntityDeletionMode.NONE
        and has_local_input(
            db,
            files,
            ExportService(),
        )
    ):
        return None

    return latest

----

def _save_attachments(
    db: Session,
    upload_id: int,
    attachments: dict[str, bytes] | None,
    protected: frozenset[str],
) -> None:
    """Stage the uploaded bytes before deletion and final reference checks."""
    for filename, data in (attachments or {}).items():
        if filename in protected:
            continue

        row = db.scalars(
            select(NrdAttachment).where(
                NrdAttachment.filename == filename
            )
        ).one_or_none()

        if row is None:
            row = NrdAttachment(
                filename=filename,
            )

            db.add(row)

        row.upload_id = upload_id

        row.mime_type = get_mime_type(
            filename
        )

        row.file_size = len(data)

        row.data = data

----

def _ingest_valid_edb(
    db: Session,
    upload_log: NrdUploadLog,
    xml_files: list[tuple[str, bytes]],
    attachments: dict[str, bytes] | None,
    deletion_mode: EntityDeletionMode,
) -> dict[str, int]:
    """Stage all EDB members and pictures together, then apply the selected mode once."""
    return ingest_files(
        db,
        upload_log,
        xml_files,
        deletion_mode,
        is_edb=True,
        save_attachments=lambda protected: _save_attachments(
            db,
            upload_log.id,
            attachments,
            protected,
        ),
    )

----

    @staticmethod
    def process_xml_files(
        xml_files: list[tuple[str, bytes]],
        attachments: dict[str, bytes] | None,
        db: Session,
        force: bool,
        deletion_mode: EntityDeletionMode = EntityDeletionMode.NONE,
        is_edb: bool = False,
        original_filename: str | None = None,
    ) -> list[UploadResponse]:
        """Process one upload and report its outcome after the transaction ends."""
        source = (
            "EDB"
            if is_edb
            else "XML"
        )

        mode = deletion_mode.value

        started = perf_counter()

        logger.info(
            "NRD upload started source=%s mode=%s "
            "files=%d attachments=%d force=%s",
            source,
            mode,
            len(xml_files or ()),
            len(attachments or ()),
            force,
        )

        stage = "input"

        try:
            if not xml_files or (
                not is_edb
                and len(xml_files) != 1
            ):
                raise invalid(
                    "Expected one XML or one EDB."
                )

            stage = "lock"

            lock_upload(db)

            stage = "ingestion"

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
                result.is_valid
                and not result.duplicate
                for result in results
            ):
                stage = "revision"

                increment_nrd_revision(db)

            stage = "commit"

            db.commit()

        except Exception as exc:
            try:
                db.rollback()

            except Exception as rollback_error:
                logger.error(
                    "NRD rollback failed source=%s "
                    "mode=%s stage=%s error_type=%s "
                    "rollback_error=%s",
                    source,
                    mode,
                    stage,
                    type(exc).__name__,
                    type(rollback_error).__name__,
                )

                raise

            rejected = (
                isinstance(exc, AppError)
                and 400 <= exc.status_code < 500
            )

            logger.log(
                logging.WARNING
                if rejected
                else logging.ERROR,
                "NRD upload %s source=%s mode=%s "
                "stage=%s error_type=%s rollback=completed",
                "rejected"
                if rejected
                else "failed",
                source,
                mode,
                stage,
                type(exc).__name__,
            )

            raise

        elapsed_ms = round(
            (perf_counter() - started) * 1000
        )

        for result in results:
            if not result.is_valid:
                logger.warning(
                    "NRD validation failed upload_id=%s "
                    "source=%s mode=%s errors=%d elapsed_ms=%d",
                    result.upload_id,
                    source,
                    mode,
                    len(result.validation_errors or ()),
                    elapsed_ms,
                )

            elif result.duplicate:
                logger.info(
                    "NRD duplicate skipped upload_id=%s "
                    "source=%s mode=%s elapsed_ms=%d",
                    result.upload_id,
                    source,
                    mode,
                    elapsed_ms,
                )

            else:
                logger.info(
                    "NRD ingestion committed upload_id=%s "
                    "source=%s mode=%s elapsed_ms=%d",
                    result.upload_id,
                    source,
                    mode,
                    elapsed_ms,
                )

        return results

----
async def upload_edb(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    force: bool = Query(False),
    deletion_mode: EntityDeletionMode = Query(
        EntityDeletionMode.NONE,
        description=(
            "none stores all flags. "
            "to_be_removed ingests the full upload, "
            "then removes imported rows marked TRUE "
            "in this upload only. "
            "replace reloads the supplied Technical "
            "or Tactical section, or both for a "
            "validated full EDB. "
            "Descriptions always upsert. "
            "Upload history is preserved."
        ),
    ),
    db: Session = Depends(get_db),
) -> list[UploadResponse]:
    """Ingest a standalone XML or EDB and schedule cleanup once after a real import."""
    results = await UploadService.process_edb_upload(
        file,
        db,
        force,
        deletion_mode=deletion_mode,
    )

    if any(
        item.is_valid
        and not item.duplicate
        for item in results
    ):
        background_tasks.add_task(
            dirty_detection.run_dirty_cleanup_background
        )

    return results

