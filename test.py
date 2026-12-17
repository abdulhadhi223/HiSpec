# Merge these imports in tests_nec/test_nec_sync_engine.py.
# Append the tests below. They use your existing sync_engine fixture.
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID as PythonUUID
from uuid import uuid4

import pytest
from sqlalchemy import Table, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enum import EnvironmentEnum
from app.models.nec.nec_models import (
    CachedMission,
    CachedMissionPlatform,
    CachedMissionSensor,
)


def _assignment_snapshot() -> dict[str, Any]:
    mid = str(uuid4())
    stamp = "2026-01-01T00:00:00+00:00"
    return {
        "id": mid,
        "name": "Test mission",
        "created_at": stamp,
        "updated_at": stamp,
        "platform_instances": [
            {
                "id": str(uuid4()),
                "mission_id": mid,
                "platform_type": next(iter(EnvironmentEnum)).value,
                "platform_instance_id": "P1",
                "created_at": stamp,
            }
        ],
        "sensors": [
            {"id": str(uuid4()), "mission_id": mid, "sensor_id": str(uuid4())} for _ in range(2)
        ],
    }


@pytest.mark.asyncio
async def test_nec_assignment_replace_two_missions(sync_engine):
    db = AsyncMock(spec=AsyncSession)
    first, second = _assignment_snapshot(), _assignment_snapshot()
    # Both keys must be present, but their values may be null.
    second["platform_instances"][0].update(platform_type=None, platform_instance_id=None)
    chunk = [first, second]
    ids = [PythonUUID(m["id"]) for m in chunk]

    await sync_engine._replace_mission_assignments(db, chunk)

    clear_p, add_p, clear_s, add_s = db.execute.await_args_list
    for clear, add, model in (
        (clear_p, add_p, CachedMissionPlatform),
        (clear_s, add_s, CachedMissionSensor),
    ):
        table = model.__table__
        assert isinstance(table, Table)
        assert clear.args[0].compare(delete(table).where(table.c.mission_id.in_(ids)))
        assert add.args[0].is_insert and add.args[0].table is table

    platforms = add_p.args[1]
    assert [(r["mission_id"], r["position"]) for r in platforms] == [(mid, 0) for mid in ids]
    assert platforms[0]["platform_instance_id"] == "P1"
    assert platforms[0]["created_at"] == datetime.fromisoformat(first["created_at"])
    assert platforms[1]["platform_type"] is None
    assert platforms[1]["platform_instance_id"] is None

    sensors = add_s.args[1]
    assert [(r["mission_id"], r["position"], r["id"], r["sensor_id"]) for r in sensors] == [
        (PythonUUID(m["id"]), pos, PythonUUID(s["id"]), PythonUUID(s["sensor_id"]))
        for m in chunk
        for pos, s in enumerate(m["sensors"])
    ]
    db.commit.assert_not_awaited()
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_nec_assignment_empty_arrays_clear_both(sync_engine):
    db = AsyncMock(spec=AsyncSession)
    mid = uuid4()
    chunk = [{"id": str(mid), "platform_instances": [], "sensors": []}]

    await sync_engine._replace_mission_assignments(db, chunk)

    calls = db.execute.await_args_list
    assert len(calls) == 2
    for call, model in zip(calls, (CachedMissionPlatform, CachedMissionSensor), strict=True):
        table = model.__table__
        assert isinstance(table, Table)
        assert call.args[0].compare(delete(table).where(table.c.mission_id.in_([mid])))
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_nec_assignment_duplicate_mission(sync_engine):
    db = AsyncMock(spec=AsyncSession)
    row = _assignment_snapshot()
    with pytest.raises(ValueError, match="Duplicate mission in sync chunk"):
        await sync_engine._replace_mission_assignments(db, [row, dict(row)])
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["platform_instances", "sensors"])
@pytest.mark.parametrize(
    "case", ["missing", "null", "not_list", "not_object", "wrong_parent", "normalization_failed"]
)
async def test_nec_assignment_rejects_malformed_input(sync_engine, monkeypatch, key, case):
    db = AsyncMock(spec=AsyncSession)
    row = _assignment_snapshot()
    expected = f"Invalid {key} assignment"
    if case == "missing":
        del row[key]
    elif case == "null":
        row[key] = None
    elif case == "not_list":
        row[key] = {}
    elif case == "not_object":
        row[key] = [None]
    elif case == "wrong_parent":
        row[key][0]["mission_id"] = str(uuid4())
    else:
        # Force the normalizer's None path for the chosen collection only.
        if key == "sensors":
            row["platform_instances"] = []
        monkeypatch.setattr(sync_engine, "_fix_datetime", AsyncMock(return_value=None))

    if case in {"missing", "null", "not_list"}:
        expected = f"Expected a complete {key} array"
    with pytest.raises(ValueError, match=expected):
        await sync_engine._replace_mission_assignments(db, [row])

    # A sensor error can follow valid platform writes. Only the caller commits.
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["platform_type", "platform_instance_id"])
async def test_nec_assignment_missing_platform_field(sync_engine, field):
    db = AsyncMock(spec=AsyncSession)
    row = _assignment_snapshot()
    del row["platform_instances"][0][field]
    with pytest.raises(ValueError, match="Incomplete platform assignment"):
        await sync_engine._replace_mission_assignments(db, [row])
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False], ids=["commit", "rollback"])
async def test_nec_assignment_parent_transaction(sync_engine, monkeypatch, valid):
    db = AsyncMock(spec=AsyncSession)
    row = _assignment_snapshot()
    if not valid:
        del row["sensors"]
    log = AsyncMock()
    monkeypatch.setattr(sync_engine, "_update_partial_sync_log", log)

    ok = await sync_engine._upsert_nec_rows(db, CachedMission, [row], "updated_at", 1, "mission")
    assert ok is valid
    # Even the failure occurs after the platform write, before the sync log.
    assert any(
        call.args[0].is_insert and call.args[0].table is CachedMissionPlatform.__table__
        for call in db.execute.await_args_list
    )
    if valid:
        db.commit.assert_awaited_once()
        db.rollback.assert_not_awaited()
        log.assert_awaited_once()
    else:
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()
        log.assert_not_awaited()


# Merge these imports in tests_nec/test_nec_router.py.
# Append the helpers and tests below. The routes call both NEC service methods.
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.auth import get_current_user
from app.api.nec.nec_sync import router as nec_router
from app.core.enum import EnvironmentEnum
from app.core.nec_db import get_nec_session


def _assignment_session(mission_id, rows=(), *, total=0, error=None):
    db = AsyncMock(spec=AsyncSession)
    # get_nec_mission executes first. Its buffered result methods are synchronous.
    lookup = MagicMock()
    lookup.scalar_one_or_none.return_value = (
        SimpleNamespace(id=mission_id) if mission_id is not None else None
    )
    page = MagicMock()
    page.all.return_value = list(rows)
    db.execute.side_effect = [lookup, error if error is not None else page]
    db.scalar.return_value = total
    return db


async def _get_assignment_page(db, mission_id, suffix, **params):
    app = FastAPI()
    app.include_router(nec_router)
    app.dependency_overrides[get_current_user] = lambda: "test-user"
    app.dependency_overrides[get_nec_session] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(f"/NEC/missions/{mission_id}/{suffix}", params=params)


@pytest.mark.asyncio
async def test_nec_assignment_platform_filters_incomplete_rows():
    mid, kind = uuid4(), next(iter(EnvironmentEnum))
    rows = [
        SimpleNamespace(mission_id=mid, platform_type=t, platform_instance_id=pid)
        for t, pid in [(kind, "P1"), (None, "P2"), (kind, None)]
    ]
    db = _assignment_session(mid, rows)
    response = await _get_assignment_page(db, mid, "platform-instance")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 1
    (item,) = data["items"]
    assert item["mission_id"] == str(mid)
    assert item["platform_type"] == kind.value
    assert item["platform_instance_id"] == "P1"
    assert mid in db.execute.await_args.args[0].compile().params.values()


@pytest.mark.asyncio
async def test_nec_assignment_sensor_page():
    mid, kind = uuid4(), next(iter(EnvironmentEnum))
    first = SimpleNamespace(
        id=uuid4(),
        mission_id=mid,
        sensor_id=uuid4(),
        platform_type=kind,
        platform_instance_id="P1",
    )
    second = SimpleNamespace(
        id=uuid4(),
        mission_id=mid,
        sensor_id=uuid4(),
        platform_type=None,
        platform_instance_id=None,
    )
    # SELECT returns (assignment, catalog.name). A soft-deleted sensor has no name.
    db = _assignment_session(mid, [(first, "Sensor A"), (second, None)], total=8)
    response = await _get_assignment_page(db, mid, "sensors", skip=3, limit=2)
    assert response.status_code == 200, response.text
    data = response.json()
    assert (data["total"], data["skip"], data["limit"]) == (8, 3, 2)
    a, b = data["items"]
    assert (a["id"], a["mission_id"], a["sensor_id"]) == (
        str(first.id),
        str(mid),
        str(first.sensor_id),
    )
    assert (a["platform_type"], a["platform_instance_id"], a["sensor_name"]) == (
        kind.name,
        "P1",
        "Sensor A",
    )
    assert b["sensor_id"] == str(second.sensor_id)
    assert b["platform_type"] is None and b["platform_instance_id"] is None
    assert b["sensor_name"] is None

    # Verify the SQL uses the requested mission, join and page boundaries.
    db.scalar.assert_awaited_once()
    assert mid in db.scalar.await_args.args[0].compile().params.values()
    stmt = db.execute.await_args.args[0]
    assert mid in stmt.compile().params.values()
    sql = " ".join(str(stmt.compile(compile_kwargs={"literal_binds": True})).split())
    assert "LEFT OUTER JOIN" in sql and "deleted_at IS NULL" in sql
    assert "LIMIT 2 OFFSET 3" in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["platform-instance", "sensors"])
@pytest.mark.parametrize(
    "case, status",
    [
        ("empty", 200),
        ("missing", 404),
        ("query_error", 500),
        ("invalid_id", 422),
    ],
)
async def test_nec_assignment_route_outcomes(path, case, status):
    mid = uuid4()
    error = SQLAlchemyError("assignment query failed") if case == "query_error" else None
    db = _assignment_session(None if case == "missing" else mid, error=error)

    response = await _get_assignment_page(db, "bad-id" if case == "invalid_id" else mid, path)
    assert response.status_code == status, response.text
    if case == "empty":
        body = response.json()
        assert body["total"] == 0 and body["items"] == []
        if path == "sensors":
            assert (body["skip"], body["limit"]) == (0, 10)
    elif case == "missing":
        db.execute.assert_awaited_once()
        db.scalar.assert_not_awaited()
    elif case == "query_error":
        assert db.execute.await_count == 2
        assert "detail" in response.json()
    else:
        db.execute.assert_not_awaited()
        db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_nec_assignment_sensor_empty_page_preserves_total():
    mid = uuid4()
    db = _assignment_session(mid, total=4)
    response = await _get_assignment_page(db, mid, "sensors", skip=5, limit=2)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 4 and body["items"] == []
    assert (body["skip"], body["limit"]) == (5, 2)


@pytest.mark.asyncio
async def test_nec_assignment_sensor_count_error_stops_page_query():
    mid = uuid4()
    db = _assignment_session(mid)
    db.scalar.side_effect = SQLAlchemyError("count failed")
    response = await _get_assignment_page(db, mid, "sensors")
    assert response.status_code == 500, response.text
    db.scalar.assert_awaited_once()
    db.execute.assert_awaited_once()

