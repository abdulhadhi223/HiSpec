from enum import Enum
from types import SimpleNamespace

import pytest
from lxml import etree
from sqlalchemy import (
    Boolean,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    select,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Session, relationship

from app.core.enum import EntityDeletionMode as Policy
from app.core.exception import InvalidNrdUploadError
from app.services.nrd import nrd_purge as sync


class Base(DeclarativeBase):
    """Define shared IDs and isolate all sample tables in PostgreSQL's temporary schema."""

    metadata = MetaData(schema="pg_temp")
    __table_args__ = {"prefixes": ["TEMPORARY"]}
    id = Column(Integer, primary_key=True)
    upload_id = Column(Integer, nullable=False)


class Log(Base):
    """Represent a valid upload whose history must survive content replacement."""

    __tablename__ = "sample_log"
    is_valid = True


class State(Base):
    """Represent application state excluded from the NRD content tables."""

    __tablename__ = "sample_state"


class Attachment(Base):
    """Represent a file that a full EDB replacement should clear."""

    __tablename__ = "sample_file"


class ClassRow(Base):
    """Represent a radar class that can own EM modes."""

    __tablename__ = "sample_radar_class"
    object_id = Column(String(36), unique=True)
    em_modes = relationship("Mode", back_populates="radar_class")


class Instance(Base):
    """Represent a radar instance with its own ObjectId and EM modes."""

    __tablename__ = "sample_radar_instance"
    object_id = Column(String(36), unique=True)
    em_modes = relationship("Mode", back_populates="radar_instance")


class Mode(Base):
    """Model an EM mode with radar references and dependent waveforms and histograms."""

    __tablename__ = "sample_mode"
    radar_class_id = Column(Integer, ForeignKey(ClassRow.id))
    radar_instance_id = Column(Integer, ForeignKey(Instance.id))
    radar_class = relationship(ClassRow, back_populates="em_modes")
    radar_instance = relationship(Instance, back_populates="em_modes")
    waveforms = relationship("Wave", back_populates="em_mode", cascade="all, delete-orphan")
    sp_histograms = relationship(
        "Histogram", back_populates="em_mode", cascade="all, delete-orphan"
    )


class Wave(Base):
    """Represent a waveform owned by an EM mode."""

    __tablename__ = "sample_wave"
    em_mode_id = Column(Integer, ForeignKey(Mode.id))
    em_mode = relationship(Mode, back_populates="waveforms")


class Histogram(Base):
    """Represent a histogram owned by an EM mode."""

    __tablename__ = "sample_histogram"
    em_mode_id = Column(Integer, ForeignKey(Mode.id))
    em_mode = relationship(Mode, back_populates="sp_histograms")


class Unit(Base):
    """Model a tactical unit whose radar reference can trigger a cascading delete."""

    __tablename__ = "sample_unit"
    radar = Column(Integer, ForeignKey(Instance.id, ondelete="CASCADE"))
    upload_id = Column(Integer, nullable=True)
    object_id = Column(String(36), unique=True)


class Entry(Base):
    """Represent an entry whose ObjectId is scoped to a dictionary type."""

    __tablename__ = "sample_entry"
    object_id = Column(String(36))
    dictionary_type_id = Column(Integer)


@pytest.fixture
def db(db_session, monkeypatch):
    """Yield a PostgreSQL session seeded with temporary NRD tables.

    Each session commit releases an inner savepoint. Rolling back the outer
    savepoint at teardown removes the temporary tables and their data.
    """
    conn = db_session.connection()
    assert conn.dialect.name == "postgresql", "These integration tests require PostgreSQL"
    monkeypatch.setattr(
        sync,
        "tech",
        SimpleNamespace(
            NrdTechRadarClassType=ClassRow,
            NrdTechRadarInstanceType=Instance,
            NrdTechEmModeType=Mode,
        ),
    )
    savepoint = conn.begin_nested()
    try:
        Base.metadata.create_all(conn, checkfirst=False)
        with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
            session.add_all(
                [
                    Log(id=1, upload_id=1),
                    Log(id=2, upload_id=2),
                    State(id=1, upload_id=1),
                    Attachment(id=1, upload_id=1),
                    ClassRow(id=9, object_id="B", upload_id=1),
                    Instance(id=97, object_id="A", upload_id=1),
                    Instance(id=98, object_id="B", upload_id=2),
                    Unit(id=4, object_id="B", upload_id=2),
                    Entry(id=1, object_id="A", dictionary_type_id=7, upload_id=1),
                    Entry(id=2, object_id="B", dictionary_type_id=7, upload_id=1),
                    Entry(id=3, object_id="B", dictionary_type_id=8, upload_id=1),
                ]
            )
            session.flush()
            session.add_all(
                [
                    Mode(id=1, radar_instance_id=97, upload_id=1),
                    Mode(id=66, radar_instance_id=98, upload_id=2),
                    Mode(id=67, radar_class_id=9, upload_id=1),
                ]
            )
            session.flush()
            for key in [1, 66, 67]:
                session.add_all(
                    [
                        Wave(id=key, em_mode_id=key, upload_id=2),
                        Histogram(id=key, em_mode_id=key, upload_id=2),
                    ]
                )
            session.commit()
            yield session
    finally:
        if savepoint.is_active:
            savepoint.rollback()


def ids(db, cls):
    """Return the model's primary keys in ascending order."""
    return sorted(db.scalars(select(cls.id)))


registry = SimpleNamespace(
    technical={"RadarInstance": Instance, "RadarClass": ClassRow, "TechnicalRelations": {}},
    tactical={"Unit": Unit, "TacticalRelations": {}},
)


def xml(section, content):
    """Wrap the supplied content in a namespaced NRD section and return XML bytes."""
    return (f"<Root xmlns='urn:demo'><{section}>{content}</{section}></Root>").encode()


def element(tag, key, marked=False):
    """Build an entity with a direct ObjectId and an optional removal flag."""
    flag = "<ToBeRemoved>TRUE</ToBeRemoved>" if marked else ""
    return f"<{tag}><ObjectId>{key}</ObjectId>{flag}</{tag}>"


def tech(values):
    """Build a technical snapshot with one radar class and the supplied instances."""
    return xml(
        "Technical",
        element("RadarClass", "B") + "".join(element("RadarInstance", x) for x in values),
    )


def tact(value, marked=False):
    """Build a tactical snapshot with a single optionally marked unit."""
    return xml("Tactical", element("Unit", value, marked))


def edb():
    """Return dictionary, technical and tactical XML members for a complete EDB."""
    return [
        xml("Dictionaries", "<Names>" + element("Entry", "new") + "</Names>"),
        tech(["X"]),
        tact("Y"),
    ]


def write_rows(db, changes, group, model, elements, upload_id, dictionary_id=None):
    """Upsert the entities allowed by the deletion policy and return the write count."""
    count = 0
    for el in changes.rows(group, model, elements, dictionary_id):
        key = sync._field(el, "ObjectId")
        query = select(model).where(model.object_id == key)
        if dictionary_id is not None:
            query = query.where(model.dictionary_type_id == dictionary_id)
        row = db.scalar(query)
        if row is None:
            row = model(object_id=key)
            if dictionary_id is not None:
                row.dictionary_type_id = dictionary_id
            db.add(row)
        row.upload_id = upload_id
        count += 1
    return count


def parse(data, log, db, changes):
    """Ingest sample entities and dictionary entries through the batch change tracker."""
    doc = sync.parse_root(data)
    result = {}
    for section in ("Technical", "Tactical"):
        group = doc.find("{*}" + section)
        if group is None:
            continue
        for tag, model in getattr(registry, section.lower()).items():
            if isinstance(model, dict):
                continue
            elements = group.findall("{*}" + tag)
            result[tag] = write_rows(db, changes, section, model, elements, log.id)
    for dictionary in doc.findall("{*}Dictionaries/*"):
        result["Names"] = write_rows(db, changes, "Dictionaries", Entry, dictionary, log.id, 7)
    return result


def upload(db, docs, mode=Policy.MISSING_RECORD, *, is_edb=False, ingest=parse, uid=3):
    """Run the selected ingestion policy and return counts by entity type.

    Acquire the upload lock and flush a new log before handing the XML members
    to the parser. The calling test controls the commit or rollback.
    """
    sync.lock_upload(db)
    log = Log(id=uid, upload_id=uid)
    db.add(log)
    db.flush()
    return sync.ingest_validated(
        db,
        log,
        [(str(i), doc) for i, doc in enumerate(docs)],
        mode,
        is_edb=is_edb,
        registry=registry,
        extra=(Entry, Attachment),
        ingest=ingest,
    )


def keys(db, cls):
    """Return sorted ObjectId values for the supplied model."""
    return sorted(db.scalars(select(cls.object_id)))


def test_technical_orm_cascade_with_same_id_in_different_tables(db):
    """Remove a missing radar and its children while preserving same-ID entities."""
    upload(db, [tech(["A", "C"])])
    db.commit()
    assert keys(db, Instance) == ["A", "C"] and db.get(Instance, 97).object_id == "A"
    assert ids(db, ClassRow) == [9] and ids(db, Unit) == [4]
    assert ids(db, Mode) == ids(db, Wave) == ids(db, Histogram) == [1, 67]
    assert ids(db, Entry) == [1, 2, 3] and ids(db, Attachment) == [1]


def test_empty_type_in_trusted_nonempty_section(db):
    """Remove all instances when a valid technical snapshot contains only a class."""
    upload(db, [tech([])])
    assert ids(db, Instance) == [] and ids(db, Mode) == [67]


def test_tactical_xml_only(db):
    """Replace imported units while preserving local units and technical data."""
    db.add(Unit(id=12, object_id="local", upload_id=None))
    upload(db, [tact("C")])
    assert keys(db, Unit) == ["C", "local"]
    assert ids(db, Instance) == [97, 98] and ids(db, Wave) == [1, 66, 67]


def test_edb_wipes_once_including_unlisted_children(db):
    """Clear old content once and retain data from every EDB member."""
    counts = upload(db, edb() + [tech(["Z"])], is_edb=True)
    db.commit()
    assert counts["RadarInstance"] == 2
    assert keys(db, Instance) == ["X", "Z"] and keys(db, Unit) == ["Y"]
    assert keys(db, Entry) == ["new"] and ids(db, Attachment) == []
    assert ids(db, State) == [1] and ids(db, Log) == [1, 2, 3]
    assert ids(db, Wave) == ids(db, Mode) == ids(db, Histogram) == []


def test_failure_after_truncate_rolls_back_all(db):
    """Restore the original data and upload history when a later EDB member fails."""

    def bad(data, *args, **kwargs):
        """Fail on the tactical member after earlier members have been processed."""
        if b"Tactical" in data:
            raise RuntimeError("later failure")
        return parse(data, *args, **kwargs)

    with pytest.raises(RuntimeError):
        upload(db, edb(), is_edb=True, ingest=bad)
    db.rollback()
    assert keys(db, Instance) == ["A", "B"] and ids(db, Wave) == [1, 66, 67]
    assert ids(db, Log) == [1, 2] and ids(db, Attachment) == [1] and ids(db, Unit) == [4]


def test_initial_true_markers_then_same_data_deletes(db):
    """Keep a marked unit on first import and remove it when the file is replayed."""
    sync.purge_nrd_data(db, sync.content_tables(registry, Log.__table__, Entry, Attachment))
    docs = [tact("X", True)]
    upload(db, docs, Policy.TO_BE_REMOVED)
    assert keys(db, Unit) == ["X"]
    db.commit()
    upload(db, docs, Policy.TO_BE_REMOVED, uid=4)
    assert keys(db, Unit) == []


def test_initial_applies_once_across_whole_edb(db):
    """Keep a marked unit in a later member of the first EDB upload."""
    sync.purge_nrd_data(db, sync.content_tables(registry, Log.__table__, Entry, Attachment))
    docs = edb()[:2] + [tact("X", True)]
    upload(db, docs, Policy.TO_BE_REMOVED, is_edb=True)
    assert keys(db, Unit) == ["X"] and keys(db, Instance) == ["X"]


def test_incremental_marked_only(db):
    """Delete marked instances, retain omitted ones and insert unmarked additions."""
    data = xml(
        "Technical",
        element("RadarInstance", "B", True)
        + element("RadarInstance", "X", True)
        + element("RadarInstance", "C"),
    )
    upload(db, [data], Policy.TO_BE_REMOVED)
    assert keys(db, Instance) == ["A", "C"] and ids(db, Wave) == [1, 67]
    assert keys(db, Unit) == ["B"] and ids(db, ClassRow) == [9]


def test_snapshot_ignores_true(db):
    """Keep a marked unit that is present in a missing-record snapshot."""
    upload(db, [tact("X", True)])
    assert keys(db, Unit) == ["X"]


def test_shared_mode_rejected(db):
    """Reject removal of a mode shared with a retained radar class."""
    db.get(Mode, 66).radar_class_id = 9
    with pytest.raises(InvalidNrdUploadError):
        upload(db, [tech(["A"])])
    db.rollback()
    assert ids(db, Mode) == [1, 66, 67] and ids(db, Instance) == [97, 98]


@pytest.mark.parametrize(
    "docs,archive",
    [
        ([tech(["A"])], True),
        (edb()[:2], True),
        ([xml("Technical", "")], False),
        ([xml("Tactical", "<Unit><Name>A</Name></Unit>")], False),
        ([tact("C"), tech(["A"])], False),
        ([b"<Root>"], False),
        ([xml("Tactical", "<Unit><History><ObjectId>X</ObjectId></History></Unit>")], False),
    ],
)
def test_invalid_or_incomplete_rejected(db, docs, archive):
    """Reject invalid snapshots and preserve the previously imported records."""
    with pytest.raises(InvalidNrdUploadError):
        upload(db, docs, is_edb=archive)
    db.rollback()
    assert ids(db, Instance) == [97, 98] and ids(db, Mode) == [1, 66, 67] and ids(db, Unit) == [4]


def test_external_reference_blocks_wipe(db):
    """Block full replacement when an external table references a content table."""
    db.execute(
        text(
            "CREATE TEMPORARY TABLE pg_temp.independent (unit_id INTEGER REFERENCES pg_temp.sample_unit(id))"
        )
    )
    db.commit()
    with pytest.raises(SQLAlchemyError):
        upload(db, edb(), is_edb=True)
    db.rollback()
    assert ids(db, Instance) == [97, 98] and ids(db, Unit) == [4]


def test_missing_objects_must_match_db(db):
    """Reject a snapshot if the parser reports an ObjectId it never stored."""

    def skip(data, log, db, changes):
        """Register an incoming unit without writing it to the database."""
        list(changes.rows("Tactical", Unit, sync.parse_root(data).findall("{*}Tactical/*")))
        return {}

    with pytest.raises(InvalidNrdUploadError):
        upload(db, [tact("invalid")], ingest=skip)
    db.rollback()
    assert keys(db, Unit) == ["B"]


def test_explicit_dictionary_scope(db):
    """Delete the marked entry only from the selected dictionary type."""
    data = xml("Dictionaries", "<Names>" + element("Entry", "B", True) + "</Names>")
    upload(db, [data], Policy.TO_BE_REMOVED)
    assert ids(db, Entry) == [1, 3]


def test_upload_log_is_protected(db):
    """Reject a content registry that includes the upload log."""
    with pytest.raises(InvalidNrdUploadError):
        sync.content_tables(registry, Log.__table__, Log)


def test_duplicate_policy():
    """Allow duplicate skipping only for unforced, unmarked incremental uploads."""
    assert sync.can_skip([("a", tact("X"))], Policy.TO_BE_REMOVED, False)
    assert not sync.can_skip([("a", tact("X", True))], Policy.TO_BE_REMOVED, False)
    assert not sync.can_skip([("a", tact("X"))], Policy.MISSING_RECORD, False)
    assert not sync.can_skip([("a", tact("X"))], Policy.TO_BE_REMOVED, True)


def test_existing_foreign_key_preserves_tactical(db):
    """Restore radar instances and waveforms when an external reference blocks deletion."""
    db.execute(
        text(
            "CREATE TEMPORARY TABLE pg_temp.independent (radar_id INTEGER REFERENCES pg_temp.sample_radar_instance(id))"
        )
    )
    db.execute(text("INSERT INTO pg_temp.independent VALUES (98)"))
    db.commit()
    with pytest.raises(SQLAlchemyError):
        upload(db, [tech(["A"])])
    db.rollback()
    assert ids(db, Instance) == [97, 98] and ids(db, Wave) == [1, 66, 67]


def test_failed_invalid_log_rejected(db):
    """Reject a full replacement when its upload log records failed validation."""
    log = db.get(Log, 2)
    log.is_valid = False
    with pytest.raises(InvalidNrdUploadError):
        sync.ingest_validated(
            db,
            log,
            [("a", x) for x in edb()],
            Policy.MISSING_RECORD,
            is_edb=True,
            registry=registry,
            extra=(Entry, Attachment),
            ingest=parse,
        )
    assert keys(db, Instance) == ["A", "B"]


def test_flag_only_deletes_within_its_model(db):
    """Delete a marked unit while preserving radar records with the same ObjectId."""
    upload(db, [tact("B", True)], Policy.TO_BE_REMOVED)
    assert ids(db, Unit) == [] and ids(db, Instance) == [97, 98] and ids(db, ClassRow) == [9]


def test_other_section_db_cascade_blocked(db):
    """Prevent a technical deletion from cascading into a tactical unit."""
    db.get(Unit, 4).radar = 98
    db.commit()
    with pytest.raises(InvalidNrdUploadError):
        upload(db, [tech(["A"])])
    db.rollback()
    assert ids(db, Unit) == [4] and ids(db, Instance) == [97, 98]


class Weapon(Base):
    """Represent a parent that may be referenced by multiple link types."""

    __tablename__ = "sample_weapon"
    object_id = Column(String(64), unique=True)


class Flag(Enum):
    """Represent the two removal values stored by enum-backed links."""

    TRUE = "TRUE"
    FALSE = "FALSE"


class EquipmentLink(Base):
    """Model an equipment link with an enum removal flag."""

    __tablename__ = "sample_equipment_link"
    object_id = Column(String(128), unique=True)
    source_id = Column(String)
    destination_id = Column(String)
    source_class = Column(String)
    destination_class = Column(String)
    to_be_removed = Column(SAEnum(Flag, native_enum=False))


class PlatformLink(Base):
    """Model a platform link with a nullable Boolean removal flag."""

    __tablename__ = "sample_platform_link"
    object_id = Column(String(128), unique=True)
    source_id = Column(String)
    destination_id = Column(String)
    source_class = Column(String)
    destination_class = Column(String)
    to_be_removed = Column(Boolean)


class AlternateLink(Base):
    """Represent a link whose endpoint fields need an explicit mapping."""

    __tablename__ = "sample_alternate_link"
    left_key = Column(String)
    right_key = Column(String)


@pytest.fixture
def linked(db, monkeypatch):
    """Register both technical link models and seed two weapon systems."""
    monkeypatch.setitem(registry.technical, "WeaponSystem", Weapon)
    monkeypatch.setitem(registry.technical["TechnicalRelations"], "LinkWSEquipment", EquipmentLink)
    monkeypatch.setitem(registry.technical["TechnicalRelations"], "LinkWSPlatform", PlatformLink)
    db.add_all([Weapon(object_id="W1", upload_id=1), Weapon(object_id="W2", upload_id=1)])
    db.commit()
    return db


def marked_weapons():
    """Build a batch that marks two existing parents and adds a third."""
    return xml(
        "Technical",
        element("WeaponSystem", "W1", True)
        + element("WeaponSystem", "W2", True)
        + element("WeaponSystem", "W3"),
    )


def link_xml(end="Source", flag="FALSE", kind="WeaponSystem", key="W1"):
    """Build an equipment link with the selected entity at either endpoint."""
    other = "Source" if end == "Destination" else "Destination"
    return xml(
        "Technical",
        f"""<TechnicalRelations><LinkWSEquipment>
        <ObjectId>L1</ObjectId><ToBeRemoved><![CDATA[{flag}]]></ToBeRemoved>
        <{end}Id>{key}</{end}Id><{end}Class>{kind}</{end}Class>
        <{other}Id>M1</{other}Id><{other}Class>Missile</{other}Class>
        </LinkWSEquipment></TechnicalRelations>""",
    )


def test_block_one_parent_keep_links_and_continue(linked, caplog):
    """Warn once for a linked parent and continue processing unrelated entities."""
    linked.add_all(
        [
            EquipmentLink(
                source_id="W1",
                source_class="WeaponSystem",
                upload_id=1,
                destination_class="Missile",
                destination_id="M1",
                to_be_removed=Flag.FALSE,
            ),
            PlatformLink(
                source_id="W1",
                source_class="WeaponSystem",
                upload_id=2,
                destination_class="GroundPlatformInstance",
                destination_id="P1",
                to_be_removed=False,
            ),
        ]
    )
    linked.commit()
    result = upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED)
    linked.commit()
    assert result["WeaponSystem"] == 1
    assert keys(linked, Weapon) == ["W1", "W3"]
    assert linked.scalar(select(Weapon.upload_id).where(Weapon.object_id == "W1")) == 1
    assert linked.scalar(select(EquipmentLink.source_id)) == "W1"
    assert linked.scalar(select(PlatformLink.source_id)) == "W1"
    assert caplog.text.count("Skipped NRD deletion") == 1
    assert "upload_id=3" in caplog.text and "W1" in caplog.text and "W2" not in caplog.text


@pytest.mark.parametrize("end", ["Source", "Destination"])
@pytest.mark.parametrize("order", [True, False])
def test_xml_link_in_another_edb_member(linked, caplog, end, order):
    """Protect either endpoint across EDB members regardless of file order."""
    docs = [marked_weapons(), link_xml(end=end)]
    upload(linked, docs if order else docs[::-1], Policy.TO_BE_REMOVED, is_edb=True)
    assert keys(linked, Weapon) == ["W1", "W3"]
    assert f"LinkWSEquipment.{end}Id" in caplog.text


def test_parent_and_active_link_in_same_member(linked, caplog):
    """Keep a marked parent when the same XML contains an active reference."""
    data = marked_weapons().replace(
        b"</Technical>", link_xml().split(b"<Technical>")[1].split(b"</Root>")[0]
    )
    upload(linked, [data], Policy.TO_BE_REMOVED)
    assert keys(linked, Weapon) == ["W1", "W3"] and "W1" in caplog.text


@pytest.mark.parametrize("flag", [None, False])
def test_retained_destination_in_database(linked, flag):
    """Protect a destination when its stored link has a false or null removal flag."""
    linked.add(
        PlatformLink(
            upload_id=1, to_be_removed=flag, destination_class="WeaponSystem", destination_id="W1"
        )
    )
    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED)
    assert keys(linked, Weapon) == ["W1", "W3"]


def test_different_class_same_id_does_not_block(linked, caplog):
    """Ignore references to a different entity class with the same ObjectId."""
    linked.add(PlatformLink(upload_id=2, source_class="Unit", source_id="W1", to_be_removed=False))
    upload(
        linked,
        [marked_weapons(), link_xml(kind="RadarInstance")],
        Policy.TO_BE_REMOVED,
        is_edb=True,
    )
    assert keys(linked, Weapon) == ["W3"] and "Skipped NRD deletion" not in caplog.text


def test_all_links_inactive(linked):
    """Remove a marked link and its parent when no active reference remains."""
    linked.add(
        EquipmentLink(
            object_id="L1",
            upload_id=2,
            source_class="WeaponSystem",
            source_id="W1",
            to_be_removed=Flag.TRUE,
        )
    )
    upload(linked, [marked_weapons(), link_xml(flag="TRUE")], Policy.TO_BE_REMOVED, is_edb=True)
    assert keys(linked, Weapon) == ["W3"]
    assert ids(linked, EquipmentLink) == []


def test_new_link_upsert_visible_after_flush(linked):
    """Protect a parent referenced by a link added during the current upload."""

    def insert_then_parse(data, log, db, changes):
        """Stage an active link after parsing to exercise the pre-deletion flush."""
        counts = parse(data, log, db, changes)
        db.add(
            EquipmentLink(
                upload_id=log.id,
                source_class="WeaponSystem",
                source_id="W1",
                to_be_removed=Flag.FALSE,
            )
        )
        return counts

    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED, ingest=insert_then_parse)
    assert keys(linked, Weapon) == ["W1", "W3"]


def test_link_cleared_before_parent_check(linked):
    """Allow parent deletion once the last stored link has been removed."""
    linked.add(
        PlatformLink(
            upload_id=1, destination_id="W1", destination_class="WeaponSystem", to_be_removed=False
        )
    )
    linked.commit()

    def remove_then_parse(data, log, db, changes):
        """Schedule removal of the stored platform link after parsing the parent."""
        counts = parse(data, log, db, changes)
        db.delete(db.scalar(select(PlatformLink)))
        return counts

    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED, ingest=remove_then_parse)
    assert keys(linked, Weapon) == ["W3"] and ids(linked, PlatformLink) == []


def test_cross_section_preserves_owned_children(linked, monkeypatch, caplog):
    """Keep a radar and its waveforms when a tactical link references it."""
    monkeypatch.setitem(registry.tactical["TacticalRelations"], "AdditionalLink", PlatformLink)
    monkeypatch.delitem(registry.technical["TechnicalRelations"], "LinkWSPlatform")
    linked.add(
        PlatformLink(upload_id=2, source_class="RadarInstance", source_id="B", to_be_removed=False)
    )
    upload(linked, [xml("Technical", element("RadarInstance", "B", True))], Policy.TO_BE_REMOVED)
    assert ids(linked, Instance) == [97, 98] and ids(linked, Wave) == [1, 66, 67]
    assert "AdditionalLink.SourceId" in caplog.text


def test_undocumented_layout_protects_until_configured(linked, monkeypatch, caplog):
    """Keep all parents until an explicit mapping identifies the referenced parent."""
    monkeypatch.setitem(registry.tactical["TacticalRelations"], "AltLink", AlternateLink)
    linked.add(AlternateLink(upload_id=1, left_key="W1", right_key="P1"))
    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED)
    assert keys(linked, Weapon) == ["W1", "W2", "W3"] and "unmapped link endpoints" in caplog.text
    monkeypatch.setitem(
        AlternateLink.__table__.info,
        "nrd_link_fields",
        {"source_id": "left_key", "destination_id": "right_key"},
    )
    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED, uid=4)
    assert keys(linked, Weapon) == ["W1", "W3"]


def test_other_active_link_protects_parent(linked, caplog):
    """Keep the parent when a different active link remains in the database."""
    linked.add(
        EquipmentLink(
            object_id="L2",
            upload_id=1,
            source_class="WeaponSystem",
            source_id="W1",
            to_be_removed=Flag.FALSE,
        )
    )
    upload(linked, [marked_weapons(), link_xml(flag="TRUE")], Policy.TO_BE_REMOVED, is_edb=True)
    assert keys(linked, Weapon) == ["W1", "W3"]
    assert caplog.text.count("Skipped NRD deletion") == 1


def test_true_marker_and_one_active_link_keeps_parent(linked, caplog):
    """Protect the parent when an active copy of the same link names it as destination."""
    docs = [link_xml(flag="TRUE"), marked_weapons(), link_xml(end="Destination")]
    upload(linked, docs, Policy.TO_BE_REMOVED, is_edb=True)
    assert keys(linked, Weapon) == ["W1", "W3"]
    assert caplog.text.count("Skipped NRD deletion") == 1


def test_numeric_fk_does_not_match_text_id(linked, monkeypatch, caplog):
    """Keep all candidates and warn when a numeric endpoint cannot resolve text IDs."""
    monkeypatch.setitem(PlatformLink.__table__.info, "nrd_link_fields", {"source_id": "id"})
    linked.add(PlatformLink(source_id="W1", upload_id=1, to_be_removed=False))
    upload(linked, [marked_weapons()], Policy.TO_BE_REMOVED)
    assert keys(linked, Weapon) == ["W1", "W2", "W3"]
    assert "unmapped link endpoints" in caplog.text


# Nested rows can have logical parent keys without an ORM ownership edge.
class SampleHistoricLocation(Base):
    """Model a nested location with a logical parent and no ORM ownership edge."""

    __tablename__ = "sample_historic_location"
    object_id = Column(String(80), unique=True)
    parent_id = Column(Integer)
    parent_type = Column(String(50))


def _edb_with_locations(*keys):
    """Add the supplied historic location IDs to the tactical member of an EDB."""
    docs = edb()
    children = "".join(
        f"<HistoricLocation><ObjectId>{key}</ObjectId></HistoricLocation>" for key in keys
    )
    docs[-1] = docs[-1].replace(b"</Unit>", children.encode() + b"</Unit>")
    return docs


def _parse_locations(data, log, db, changes):
    """Ingest the sample data and insert nested locations for a fixed parent."""
    result = parse(data, log, db, changes)
    for item in sync.parse_root(data).iter("{*}HistoricLocation"):
        db.add(
            SampleHistoricLocation(
                object_id=sync._field(item, "ObjectId"),
                parent_id=335,
                parent_type="unit",
                upload_id=log.id,
            )
        )
    db.flush()
    return result


def test_disconnected_child_registration(db, monkeypatch):
    """Show that registering a nested table prevents stale IDs on repeated imports."""
    db.add(SampleHistoricLocation(object_id="same", parent_id=5, upload_id=1, parent_type="unit"))
    db.commit()
    table = SampleHistoricLocation.__table__
    assert table not in sync.content_tables(registry, Log.__table__, Entry, Attachment)

    def verify_stale_child(data, log, db, changes):
        """Confirm the unregistered location survived the purge before reinsertion."""
        assert db.scalar(select(table.c.upload_id).where(table.c.object_id == "same")) == 1
        return _parse_locations(data, log, db, changes)

    docs = _edb_with_locations("same")
    with pytest.raises(IntegrityError) as err:
        upload(db, docs, is_edb=True, ingest=verify_stale_child)
    assert err.value.orig.diag.constraint_name == "sample_historic_location_object_id_key"
    db.rollback()
    monkeypatch.setitem(table.info, "nrd_content", True)
    assert table in sync.content_tables(registry, Log.__table__, Entry, Attachment)
    for uid in (3, 4):
        upload(db, docs, is_edb=True, ingest=_parse_locations, uid=uid)
        db.commit()
        assert db.execute(select(table.c.upload_id, table.c.parent_id)).all() == [(uid, 335)]
    assert db.scalars(select(Log.id).order_by(Log.id)).all() == [1, 2, 3, 4]


def test_location_rollback_after_parser_double_insert(db, monkeypatch):
    """Verify rollback restores the previous location after a duplicate insert."""
    table = SampleHistoricLocation.__table__
    monkeypatch.setitem(table.info, "nrd_content", True)
    db.add(SampleHistoricLocation(object_id="same", parent_id=5, upload_id=1, parent_type="unit"))
    db.commit()

    def twice(data, log, db, changes):
        """Process the location-bearing member twice to trigger a unique constraint."""
        result = _parse_locations(data, log, db, changes)
        if b"HistoricLocation" in data:
            _parse_locations(data, log, db, changes)
        return result

    with pytest.raises(IntegrityError) as err:
        upload(db, _edb_with_locations("same"), is_edb=True, ingest=twice)
    assert err.value.orig.diag.constraint_name == "sample_historic_location_object_id_key"
    db.rollback()
    assert db.execute(select(table.c.upload_id, table.c.parent_id)).all() == [(1, 5)]


# Simulate the existing XML handler upserting both active and marked relation rows.
def _read_with_relations(data, log, db, changes):
    """Simulate a parser that upserts every relation passed to it."""
    counts = parse(data, log, db, changes)
    root = sync.parse_root(data)
    for name, group in (
        ("TechnicalRelations", registry.technical),
        ("TacticalRelations", registry.tactical),
    ):
        for container in root.iter("{*}" + name):
            for item in container:
                tag = etree.QName(item).localname
                model = group[name][tag]
                oid = sync._field(item, "ObjectId")
                row = db.scalar(select(model).where(model.object_id == oid))
                if row is None:
                    row = model(object_id=oid)
                    db.add(row)
                row.upload_id = log.id
                row.source_class = sync._field(item, "SourceClass")
                row.source_id = sync._field(item, "SourceId")
                row.destination_class = sync._field(item, "DestinationClass")
                row.destination_id = sync._field(item, "DestinationId")
                marked = sync._field(item, "ToBeRemoved").upper() in {"TRUE", "1"}
                row.to_be_removed = (
                    (Flag.TRUE if marked else Flag.FALSE) if model is EquipmentLink else marked
                )
                counts[tag] = counts.get(tag, 0) + 1
    db.flush()
    return counts


def _relation(tag, oid, source, flag, kind="WeaponSystem"):
    """Build a link with its own ObjectId, source, destination and removal flag."""
    return (
        f"<{tag}><ObjectId><![CDATA[{oid}]]></ObjectId>"
        f"<ToBeRemoved><![CDATA[{flag}]]></ToBeRemoved>"
        f"<SourceId>{source}</SourceId><SourceClass>{kind}</SourceClass>"
        f"<DestinationId>D-{oid}</DestinationId><DestinationClass>Other</DestinationClass></{tag}>"
    )


def _weapon_doc(*links, include_parent=True):
    """Wrap technical links with an optional marked weapon system."""
    parent = element("WeaponSystem", "W1", True) if include_parent else ""
    return xml(
        "Technical", parent + "<TechnicalRelations>" + "".join(links) + "</TechnicalRelations>"
    )


def _explicit(db, *docs, uid=3, ingest=_read_with_relations):
    """Ingest one XML or several EDB members in explicit removal mode."""
    return upload(
        db, list(docs), Policy.TO_BE_REMOVED, is_edb=len(docs) > 1, ingest=ingest, uid=uid
    )


def _seed_links(db, marked=False):
    """Give each weapon an equipment link and a platform link for deletion tests."""
    db.add_all(
        [
            EquipmentLink(
                object_id="E1",
                upload_id=1,
                source_class="WeaponSystem",
                source_id="W1",
                to_be_removed=Flag.TRUE if marked else Flag.FALSE,
            ),
            PlatformLink(
                object_id="P1",
                upload_id=1,
                source_class="WeaponSystem",
                source_id="W1",
                to_be_removed=marked,
            ),
            EquipmentLink(
                object_id="E2",
                upload_id=1,
                source_class="WeaponSystem",
                source_id="W2",
                to_be_removed=Flag.FALSE,
            ),
            PlatformLink(
                object_id="P2",
                upload_id=1,
                source_class="WeaponSystem",
                source_id="W2",
                to_be_removed=False,
            ),
        ]
    )
    db.commit()


def _both_marked():
    """Mark the first weapon and both of its links for removal."""
    return _weapon_doc(
        _relation("LinkWSEquipment", "E1", "W1", "TRUE"),
        _relation("LinkWSPlatform", "P1", "W1", "TRUE"),
    )


def test_remove_two_marked_links_and_parent(linked):
    """Delete both marked links and their parent while preserving the other weapon."""
    _seed_links(linked)
    counts = _explicit(linked, _both_marked())
    linked.commit()
    assert keys(linked, Weapon) == ["W2"]
    assert keys(linked, EquipmentLink) == ["E2"]
    assert keys(linked, PlatformLink) == ["P2"]
    assert counts.get("LinkWSEquipment", 0) == counts.get("LinkWSPlatform", 0) == 0


def test_replay_deletes_already_flagged_orphans(linked):
    """Remove flagged orphan links and keep repeated cleanup safe."""
    _seed_links(linked, marked=True)
    linked.delete(linked.scalar(select(Weapon).where(Weapon.object_id == "W1")))
    linked.commit()
    for uid in (3, 4):
        _explicit(linked, _both_marked(), uid=uid)
        linked.commit()
        assert keys(linked, Weapon) == ["W2"]
        assert keys(linked, EquipmentLink) == ["E2"]
        assert keys(linked, PlatformLink) == ["P2"]


@pytest.mark.parametrize("include_live", [True, False])
def test_remove_one_link_keep_other_and_parent(linked, caplog, include_live):
    """Delete only the marked link and retain the parent while another link is live."""
    _seed_links(linked)
    parts = [_relation("LinkWSEquipment", "E1", "W1", "TRUE")]
    if include_live:
        parts.append(_relation("LinkWSPlatform", "P1", "W1", "FALSE"))
    _explicit(linked, _weapon_doc(*parts))
    linked.commit()
    assert keys(linked, Weapon) == ["W1", "W2"]
    assert keys(linked, EquipmentLink) == ["E2"]
    assert keys(linked, PlatformLink) == ["P1", "P2"]
    assert caplog.text.count("Skipped NRD deletion") == 1


def test_link_only_no_endpoint_wide_delete(linked):
    """Delete only the named link even when another marked link shares its source."""
    _seed_links(linked)
    linked.add(
        EquipmentLink(
            object_id="E3",
            upload_id=2,
            source_id="W1",
            source_class="WeaponSystem",
            to_be_removed=Flag.TRUE,
        )
    )
    linked.commit()
    _explicit(
        linked, _weapon_doc(_relation("LinkWSEquipment", "E1", "W1", "1"), include_parent=False)
    )
    assert keys(linked, EquipmentLink) == ["E2", "E3"]
    assert keys(linked, PlatformLink) == ["P1", "P2"]
    assert keys(linked, Weapon) == ["W1", "W2"]


def test_first_upload_preserves_link_then_replay_removes(linked):
    """Keep marked links and their parent on first import, then remove them on replay."""
    sync.purge_nrd_data(linked, sync.content_tables(registry, Log.__table__, Entry, Attachment))
    _explicit(linked, _both_marked())
    linked.commit()
    assert (
        keys(linked, Weapon) == ["W1"]
        and keys(linked, EquipmentLink) == ["E1"]
        and keys(linked, PlatformLink) == ["P1"]
    )
    _explicit(linked, _both_marked(), uid=4)
    assert keys(linked, Weapon) == keys(linked, EquipmentLink) == keys(linked, PlatformLink) == []


def test_link_and_parent_removals_roll_back_together(linked, monkeypatch):
    """Restore both links and their parent if the transaction fails after deletion."""
    _seed_links(linked)
    original = sync._remove_targets

    def fail_after_parent(db, targets, upload_id, protected):
        """Confirm the links and parent are gone before forcing a rollback."""
        original(db, targets, upload_id, protected)
        assert keys(db, EquipmentLink) == ["E2"] and keys(db, PlatformLink) == ["P2"]
        assert keys(db, Weapon) == ["W2"]
        raise RuntimeError("abort transaction")

    monkeypatch.setattr(sync, "_remove_targets", fail_after_parent)
    with pytest.raises(RuntimeError, match="abort"):
        _explicit(linked, _both_marked())
    linked.rollback()
    assert (
        keys(linked, Weapon) == ["W1", "W2"]
        and keys(linked, EquipmentLink) == ["E1", "E2"]
        and keys(linked, PlatformLink) == ["P1", "P2"]
    )


def test_two_sections_same_id_remove_only_requested_model(linked, monkeypatch):
    """Delete a tactical link while preserving a technical link with the same ID."""
    monkeypatch.setitem(registry.tactical["TacticalRelations"], "LinkUnit", PlatformLink)
    monkeypatch.delitem(registry.technical["TechnicalRelations"], "LinkWSPlatform")
    linked.add_all(
        [
            PlatformLink(
                upload_id=1,
                object_id="shared",
                source_id="B",
                source_class="Unit",
                to_be_removed=False,
            ),
            EquipmentLink(
                upload_id=1,
                object_id="shared",
                source_id="W2",
                source_class="WeaponSystem",
                to_be_removed=Flag.FALSE,
            ),
        ]
    )
    linked.commit()
    _explicit(
        linked,
        xml(
            "Tactical",
            element("Unit", "B", True)
            + "<TacticalRelations>"
            + _relation("LinkUnit", "shared", "B", "TRUE", "Unit")
            + "</TacticalRelations>",
        ),
    )
    assert keys(linked, Unit) == [] and keys(linked, PlatformLink) == []
    assert keys(linked, EquipmentLink) == ["shared"]


@pytest.mark.parametrize("order", [True, False])
def test_active_copy_of_same_link_in_another_member_wins(linked, order, caplog):
    """Prefer the active copy of a link across EDB members in either order."""
    _seed_links(linked)
    docs = [
        _both_marked(),
        _weapon_doc(_relation("LinkWSPlatform", "P1", "W1", "FALSE"), include_parent=False),
    ]
    _explicit(linked, *(docs if order else docs[::-1]))
    assert keys(linked, Weapon) == ["W1", "W2"]
    assert keys(linked, EquipmentLink) == ["E2"] and keys(linked, PlatformLink) == ["P1", "P2"]
    assert (
        linked.scalar(select(PlatformLink.to_be_removed).where(PlatformLink.object_id == "P1"))
        is False
    )
    assert caplog.text.count("Skipped NRD deletion") == 1


@pytest.mark.parametrize("tag,oid", [("Unknown", "E1"), ("LinkWSEquipment", "")])
def test_invalid_relation_marker_aborts(linked, tag, oid):
    """Reject a marked link with an unknown type or missing ObjectId."""
    _seed_links(linked)
    with pytest.raises(InvalidNrdUploadError):
        _explicit(linked, _weapon_doc(_relation(tag, oid, "W1", "TRUE")))
    linked.rollback()
    assert keys(linked, Weapon) == ["W1", "W2"]
    assert keys(linked, EquipmentLink) == ["E1", "E2"]


def test_missing_record_link_policy_unchanged(linked):
    """Keep a marked parent and link when both appear in a replacement snapshot."""
    doc = _weapon_doc(_relation("LinkWSEquipment", "E1", "W1", "TRUE"))
    upload(linked, [doc], Policy.MISSING_RECORD, ingest=_read_with_relations)
    assert keys(linked, Weapon) == ["W1"] and keys(linked, EquipmentLink) == ["E1"]


@pytest.mark.parametrize("order", [True, False])
def test_marked_links_in_separate_member(linked, order):
    """Remove a parent and its marked links from separate members in either order."""
    _seed_links(linked)
    parent = xml("Technical", element("WeaponSystem", "W1", True))
    links = _weapon_doc(
        _relation("LinkWSEquipment", "E1", "W1", "TRUE"),
        _relation("LinkWSPlatform", "P1", "W1", "TRUE"),
        include_parent=False,
    )
    _explicit(linked, *([parent, links] if order else [links, parent]))
    linked.commit()
    assert keys(linked, Weapon) == ["W2"]
    assert keys(linked, EquipmentLink) == ["E2"]
    assert keys(linked, PlatformLink) == ["P2"]


def test_unseen_marked_links_are_never_inserted(linked):
    """Skip unknown marked links without preventing removal of an unlinked parent."""
    _explicit(linked, _both_marked())
    linked.commit()
    assert keys(linked, Weapon) == ["W2"]
    assert keys(linked, EquipmentLink) == keys(linked, PlatformLink) == []


def test_registry_deduplicates_models_and_includes_owned_children(db):
    """Include owned child tables and exclude upload history and state."""
    tables = sync.content_tables(registry, Log.__table__, Instance, Instance)
    assert {Instance.__table__, Mode.__table__, Wave.__table__, Histogram.__table__} <= tables
    assert Log.__table__ not in tables
    assert State.__table__ not in tables


@pytest.mark.parametrize(
    "data",
    [
        b"<Root><Technical/><Technical/></Root>",
        b"<Root><Other/></Root>",
        b"<Root><Dictionaries><Names><Entry><ObjectId>X</ObjectId></Entry></Names></Dictionaries></Root>",
        b"<Root><Technical><RadarClass><ObjectId>X</ObjectId></RadarClass></Technical>"
        b"<Tactical><Unit><ObjectId>Y</ObjectId></Unit></Tactical></Root>",
    ],
)
def test_reject_invalid_standalone_scope(data):
    """Reject standalone XML that fails to identify one valid replacement section."""
    with pytest.raises(InvalidNrdUploadError) as error:
        sync.check_snapshot([("standalone.xml", data)], registry, False)
    assert error.value.status_code == 422


def test_snapshot_complete_across_members():
    """Recognize a complete EDB when the required sections span three files."""
    files = list(zip(("dict.xml", "tech.xml", "tact.xml"), edb(), strict=True))
    assert sync.check_snapshot(files, registry, True) == {"Dictionaries", "Technical", "Tactical"}


@pytest.mark.parametrize(
    "section,tag",
    [("Technical", "SeaSurfacePlatformClass"), ("Tactical", "Unit"), ("Tactical", "Network")],
)
def test_direct_object_id_required(section, tag):
    """Reject an entity whose only ObjectId belongs to a nested child."""
    el = sync.parse_root(
        f"<{tag}><Name>A</Name><Nested><ObjectId>X</ObjectId></Nested></{tag}>".encode()
    )
    changes = sync.Changes(Policy.TO_BE_REMOVED)
    with pytest.raises(InvalidNrdUploadError) as exc:
        list(changes.rows(section, Unit if section == "Tactical" else ClassRow, [el]))
    assert exc.value.status_code == 422
    assert "Missing ObjectId" in exc.value.detail


def test_reject_implicit_dictionary_scope():
    """Require a dictionary type ID before collecting dictionary entry IDs."""
    with pytest.raises(InvalidNrdUploadError):
        list(sync.Changes(Policy.TO_BE_REMOVED).rows("Dictionaries", Entry, []))


def test_cannot_delete_a_protected_row(db):
    """Reject a pending deletion from a protected table and restore the row."""
    db.delete(db.get(Unit, 4))
    with pytest.raises(InvalidNrdUploadError):
        sync._protect_references(db, {Unit.__table__})
    db.rollback()
    assert ids(db, Unit) == [4]


def test_reject_entity_updated_and_removed_in_one_upload(db):
    """Roll back an upload that both updates and removes the same unit."""
    data = xml("Tactical", element("Unit", "B") + element("Unit", "B", True))
    with pytest.raises(InvalidNrdUploadError):
        upload(db, [data], Policy.TO_BE_REMOVED)
    db.rollback()
    assert db.get(Unit, 4).upload_id == 2


def test_db_link_flag_and_destination_filter(linked):
    """Return the active destination and ignore the marked source in stored links."""
    linked.add_all(
        [
            EquipmentLink(
                upload_id=1,
                object_id="inactive",
                source_class="WeaponSystem",
                source_id="W1",
                to_be_removed=Flag.TRUE,
            ),
            EquipmentLink(
                upload_id=1,
                object_id="active",
                destination_class="WeaponSystem",
                destination_id="W2",
                to_be_removed=Flag.FALSE,
            ),
        ]
    )
    linked.flush()
    refs = list(sync._stored_references(linked, "LinkWSEquipment", EquipmentLink, ["W1", "W2"]))
    assert ("W2", "WeaponSystem", "LinkWSEquipment.DestinationId") in refs
    assert all(item[0] != "W1" for item in refs)


def test_xml_checks_both_endpoints_and_ignores_inactive():
    """Return both endpoints of the active XML link and skip the marked link."""
    files = [
        (
            "links.xml",
            _weapon_doc(
                _relation("LinkWSEquipment", "E1", "W1", "TRUE"),
                _relation("LinkWSPlatform", "P1", "W2", "FALSE"),
            ),
        )
    ]
    assert set(sync._xml_references(files)) == {
        ("W2", "WeaponSystem", "LinkWSPlatform.SourceId"),
        ("D-P1", "Other", "LinkWSPlatform.DestinationId"),
    }


def test_unusable_relation_mapping_is_rejected():
    """Reject a marked relation when its registry entry lacks a model mapping."""
    bad = SimpleNamespace(technical={"TechnicalRelations": None}, tactical={})
    with pytest.raises(InvalidNrdUploadError):
        sync._LinkRemovals().prepare(_both_marked(), bad)


def test_marked_link_in_protected_table_causes_rollback(linked):
    """Reject deletion of a marked link from a protected table and retain the links."""
    _seed_links(linked)
    removals = sync._LinkRemovals()
    removals.prepare(_weapon_doc(_relation("LinkWSEquipment", "E1", "W1", "TRUE")), registry)
    with pytest.raises(InvalidNrdUploadError):
        removals.apply(linked, 3, {EquipmentLink.__table__})
    linked.rollback()
    assert keys(linked, EquipmentLink) == ["E1", "E2"]


def test_parser_skips_required_section(db):
    """Reject a snapshot when the parser omits its required section."""

    def no_section(data, log, session, changes):
        """Simulate a parser that records no sections or ingestion counts."""
        return {}

    with pytest.raises(InvalidNrdUploadError):
        upload(db, [tact("B")], ingest=no_section)
    db.rollback()
    assert keys(db, Unit) == ["B"]


def test_malformed_xml_fails_before_object_id_validation():
    """Preserve the XML syntax error as the cause of a malformed upload."""
    with pytest.raises(InvalidNrdUploadError) as exc:
        sync.parse_root(b"<ROOT><Technical><Entity></Technical></ROOT>")
    assert exc.value.status_code == 422
    assert exc.value.detail == "Invalid NRD XML."
    assert isinstance(exc.value.__cause__, etree.XMLSyntaxError)

