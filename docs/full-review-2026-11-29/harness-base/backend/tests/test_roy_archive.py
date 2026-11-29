# SPDX-License-Identifier: AGPL-3.0-or-later
"""Волна 6: архив событий роя — горячее окно, месячный tar.gz, идемпотентность, защита от потери.

DDL ниже — тот же, что предложен сборщику в REPORT.md; тесты создают его идемпотентно,
потому что миграции волны 1 в этой копии ещё нет.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import roy_archive

pytestmark = [pytest.mark.pg]

DDL = """
CREATE TABLE IF NOT EXISTS roy_agent_events (
    event_id  bigserial PRIMARY KEY,
    job_id    uuid,
    node_id   uuid,
    kind      text NOT NULL,
    payload   jsonb NOT NULL DEFAULT '{}'::jsonb,
    at        timestamptz NOT NULL
)
"""

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


JOB_ID = uuid.UUID(int=601)
NODE_ID = uuid.UUID(int=602)
OWNER = uuid.UUID(int=603)


async def _parents(conn) -> None:
    """Родительские строки для FK волны 1: событие всегда принадлежит задаче и узлу."""
    await conn.execute(
        text(
            "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
            "VALUES (:id, :id, 'coder', 'owner', 'archive-test', :owner, 'queued') "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"id": JOB_ID, "owner": OWNER},
    )
    await conn.execute(
        text(
            "INSERT INTO roy_nodes (node_id, name, host, token_hash) "
            "VALUES (:id, 'archive-node', '', '') ON CONFLICT (node_id) DO NOTHING"
        ),
        {"id": NODE_ID},
    )


async def _insert(engine, at: datetime, kind: str = "log", payload: str = "{}") -> int:
    async with engine.begin() as conn:
        await conn.execute(text(DDL))
        await _parents(conn)
        row = await conn.execute(
            text(
                "INSERT INTO roy_agent_events (job_id, node_id, kind, payload, at) "
                "VALUES (:job, :node, :kind, CAST(:payload AS jsonb), :at) RETURNING event_id"
            ),
            {"job": JOB_ID, "node": NODE_ID, "kind": kind, "payload": payload, "at": at},
        )
    return int(row.scalar_one())


def test_month_math_and_validation():
    assert roy_archive.month_of(datetime(2026, 9, 30, 23, 0, tzinfo=UTC)) == "2026-09"
    assert roy_archive.month_bounds("2026-12") == (
        datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)
    )
    assert roy_archive.archive_name("2026-02") == "roy-events-2026-02.tar.gz"
    for bad in ("2026-13", "2026-00", "2026-1", "../2026-01"):
        with pytest.raises(ValueError):
            roy_archive.validate_month(bad)


def test_merge_is_deduplicated_and_ordered():
    existing = [{"event_id": 2, "kind": "log", "payload": {}, "at": "2026-09-02T00:00:00.000000Z"}]
    fresh = [
        {"event_id": 1, "kind": "log", "payload": {}, "at": "2026-09-01T00:00:00.000000Z"},
        {"event_id": 2, "kind": "log", "payload": {"v": 2}, "at": "2026-09-02T00:00:00.000000Z"},
    ]
    merged = roy_archive.merge_records(existing, fresh)
    assert [item["event_id"] for item in merged] == [1, 2]
    assert merged[1]["payload"] == {"v": 2}


def test_archive_roundtrip_and_tamper_detection(tmp_path):
    records = [
        {"event_id": 1, "job_id": None, "node_id": None, "kind": "log", "payload": {"x": "привет"},
         "at": "2026-09-01T00:00:00.000000Z"},
        {"event_id": 2, "job_id": None, "node_id": None, "kind": "error", "payload": {},
         "at": "2026-09-02T00:00:00.000000Z"},
    ]
    data, manifest = roy_archive.build_archive(records, "2026-09")
    path = tmp_path / roy_archive.archive_name("2026-09")
    roy_archive.write_archive(path, data)
    checked = roy_archive.verify_archive(path, "2026-09")
    assert checked["count"] == 2 and checked["month"] == "2026-09"
    assert [item["event_id"] for item in roy_archive.read_archive(path, "2026-09")] == [1, 2]

    path.write_bytes(data[:-10] + b"tampered")
    with pytest.raises(roy_archive.ArchiveError):
        roy_archive.verify_archive(path, "2026-09")


async def test_archive_month_moves_only_old_events(owner_engine, owner_sessionmaker, tmp_path):
    old = await _insert(owner_engine, datetime(2026, 9, 1, tzinfo=UTC))
    fresh = await _insert(owner_engine, datetime(2026, 10, 18, tzinfo=UTC))
    other_month = await _insert(owner_engine, datetime(2026, 8, 20, tzinfo=UTC))

    async with transaction(owner_sessionmaker) as session:
        report = await roy_archive.archive_month(session, "2026-09", now=NOW, directory=tmp_path)

    assert report["archived"] == 1 and report["deleted"] == 1
    assert report["count"] == 1
    path = tmp_path / roy_archive.archive_name("2026-09")
    assert [item["event_id"] for item in roy_archive.read_archive(path, "2026-09")] == [old]
    async with owner_engine.begin() as conn:
        left = (await conn.execute(text("SELECT event_id FROM roy_agent_events ORDER BY event_id"))).scalars().all()
    assert fresh in left and other_month in left and old not in left

    async with transaction(owner_sessionmaker) as session:
        again = await roy_archive.archive_month(session, "2026-09", now=NOW, directory=tmp_path)
    assert again["archived"] == 0 and again["deleted"] == 0


async def test_corrupt_archive_stops_before_delete(owner_engine, owner_sessionmaker, tmp_path):
    old = await _insert(owner_engine, datetime(2026, 9, 1, tzinfo=UTC))
    path = tmp_path / roy_archive.archive_name("2026-09")
    path.write_bytes(b"not a tar.gz")
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(roy_archive.ArchiveError):
            await roy_archive.archive_month(session, "2026-09", now=NOW, directory=tmp_path)
    async with owner_engine.begin() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM roy_agent_events"))).scalar_one() == 1
        assert (await conn.execute(text("SELECT event_id FROM roy_agent_events"))).scalar_one() == old


async def test_dry_run_does_not_write_or_delete(owner_engine, owner_sessionmaker, tmp_path):
    await _insert(owner_engine, datetime(2026, 9, 1, tzinfo=UTC))
    async with transaction(owner_sessionmaker) as session:
        report = await roy_archive.archive_month(session, "2026-09", now=NOW, directory=tmp_path, dry_run=True)
    assert report["skipped"] is True and report["archived"] == 1
    assert not (tmp_path / roy_archive.archive_name("2026-09")).exists()
    async with owner_engine.begin() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM roy_agent_events"))).scalar_one() == 1


async def test_run_daily_covers_all_old_months(owner_engine, owner_sessionmaker, tmp_path):
    await _insert(owner_engine, datetime(2026, 8, 20, tzinfo=UTC))
    await _insert(owner_engine, datetime(2026, 9, 1, tzinfo=UTC))
    await _insert(owner_engine, datetime(2026, 10, 18, tzinfo=UTC))
    async with transaction(owner_sessionmaker) as session:
        report = await roy_archive.run_daily(session, now=NOW, directory=tmp_path)
    assert report["months"] == ["2026-08", "2026-09"]
    assert report["archived"] == 2 and report["deleted"] == 2
    assert {item["month"] for item in roy_archive.list_archives(tmp_path)} == {"2026-08", "2026-09"}