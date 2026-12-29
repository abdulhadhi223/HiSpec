from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

from app.core.enum import EntityDeletionMode
from app.services.nrd import nrd_ingestion_service as service


def test_duplicate_detection(db_session, monkeypatch):
    """Verify a processed duplicate skips XML ingestion."""

    data = (
        f"<Root><Tactical><Unit>"
        f"<ObjectId>{uuid4()}</ObjectId>"
        f"</Unit></Tactical></Root>"
    ).encode()

    existing = service.NrdUploadLog(
        filename="old.xml",
        file_hash=service.compute_sha256(data),
        technical_model_version="1.0.1",
        tactical_model_version=None,
        is_valid=True,
        processed_at=datetime.now(UTC),
    )

    db_session.add(existing)
    db_session.flush()

    validate = Mock(
        side_effect=AssertionError(
            "Duplicate reached XML validation"
        )
    )

    header = Mock(
        side_effect=AssertionError(
            "Duplicate reached header parsing"
        )
    )

    monkeypatch.setattr(
        service,
        "validate_xml_content",
        validate,
    )

    monkeypatch.setattr(
        service,
        "read_root_header",
        header,
    )

    response = service.NrdIngestionService._process_one_xml(
        db_session,
        "test.xml",
        data,
        force=False,
        deletion_mode=EntityDeletionMode.TO_BE_REMOVED,
    )

    assert response.duplicate is True
    assert response.is_valid is True
    assert response.upload_id == existing.id
    assert response.ingestion_counts == {}

    validate.assert_not_called()
    header.assert_not_called()



from uuid import uuid4


@pytest.mark.parametrize(
    ("section", "tag"),
    [
        ("Technical", "SeaSurfacePlatformClass"),
        ("Tactical", "Unit"),
        ("Tactical", "Network"),
    ],
)
def test_missing_ids(db_session, section, tag):
    """Ensure ingestion rejects entities without ObjectId."""

    bad_xml = (
        f"<ROOT>"
        f"<{section}>"
        f"<{tag}>"
        f"<Name>A</Name>"
        f"</{tag}>"
        f"</{section}>"
        f"</ROOT>"
    ).encode()

    upload = NrdUploadLog(
        filename="bad.xml",
        file_hash=uuid4().hex,
        is_valid=True,
    )

    db_session.add(upload)
    db_session.flush()

    with pytest.raises(InvalidNrdUploadError) as exc:
        ingest_xml(
            bad_xml,
            upload,
            db_session,
            deletion_mode=EntityDeletionMode.TO_BE_REMOVED,
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == (
        f"Missing ObjectId in {section}."
    )


