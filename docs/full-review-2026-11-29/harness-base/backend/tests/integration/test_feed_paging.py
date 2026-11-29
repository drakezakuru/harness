"""C09 contract tests against PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck.db.roles import RETENTION
from swarmdeck.services import events, feed
from swarmdeck.testing.factories import make_task
from swarmdeck.wire.c08_outbox import EventType
from swarmdeck.wire.c09_feed import FeedFilter, filter_digest, sign_cursor, verify_cursor
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
KEY = bytes(range(32))


def make_event(
    *,
    event_type: str = "task.changed",
    entity_type: str = "task",
    task_id: uuid.UUID | None = None,
    revision: int = 1,
    occurred_at=None,
) -> events.DomainEvent:
    return events.DomainEvent(
        event_type=event_type,
        entity_type=entity_type,
        entity_id=task_id or uuid.uuid4(),
        entity_revision=revision,
        correlation_id=uuid.uuid4(),
        payload={"invalidate": True, "reason": "changed"},
        task_id=task_id,
        occurred_at=occurred_at,
    )


async def read_page(sessionmaker, *, principal_id: str, cursor=None, filters=None, **kwargs):
    async with sessionmaker() as session:
        async with session.begin():
            return await feed.read_page(
                session,
                principal_id=principal_id,
                signing_key=KEY,
                cursor=cursor,
                filters=filters,
                **kwargs,
            )


async def test_500_events_paginate_200_200_100_without_loss_or_duplicates(sessionmaker):
    event_ids = []
    async with sessionmaker() as session:
        async with session.begin():
            for _ in range(500):
                event_ids.append(await events.emit(session, make_event()))

    cursor = None
    principal_id = str(uuid.uuid4())
    pages = []
    actual_ids = []
    while True:
        page = await read_page(
            sessionmaker, principal_id=principal_id, cursor=cursor, limit=200
        )
        pages.append(len(page.items))
        actual_ids.extend(item.event_id for item in page.items)
        cursor = page.next_cursor
        if not page.has_more:
            break

    assert pages == [200, 200, 100]
    assert actual_ids == [str(event_id) for event_id in event_ids]
    assert len(set(actual_ids)) == 500


async def test_filtered_scans_advance_only_through_checked_sequences(sessionmaker):
    async with sessionmaker() as session:
        async with session.begin():
            for _index in range(1, 10):
                await events.emit(session, make_event())
            match_id = await events.emit(
                session,
                make_event(event_type="usage.changed", entity_type="attempt"),
            )
            await events.emit(session, make_event())

    principal_id = str(uuid.uuid4())
    selected = FeedFilter(event_types=[EventType.usage_changed])
    pages = []
    cursor = None
    for expected_seq in (3, 6, 9):
        page = await read_page(
            sessionmaker,
            principal_id=principal_id,
            cursor=cursor,
            filters=selected,
            limit=1,
            scan_limit=3,
        )
        assert page.items == []
        claims = verify_cursor(
            page.next_cursor,
            signing_key=KEY,
            feed_id="system",
            principal_id=principal_id,
            filter_hash=filter_digest(selected),
        )
        assert claims.seq == str(expected_seq)
        pages.append(page)
        cursor = page.next_cursor

    matching_page = await read_page(
        sessionmaker,
        principal_id=principal_id,
        cursor=cursor,
        filters=selected,
        limit=1,
        scan_limit=3,
    )
    assert [item.event_id for item in matching_page.items] == [str(match_id)]
    matching_claims = verify_cursor(
        matching_page.next_cursor,
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_digest(selected),
    )
    assert matching_claims.seq == "10"
    assert matching_page.has_more is True

    final_page = await read_page(
        sessionmaker,
        principal_id=principal_id,
        cursor=matching_page.next_cursor,
        filters=selected,
        limit=1,
        scan_limit=3,
    )
    assert final_page.items == []
    assert final_page.has_more is False
    final_claims = verify_cursor(
        final_page.next_cursor,
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_digest(selected),
    )
    assert final_claims.seq == "11"


async def test_foreign_and_tampered_cursors_return_wire_errors(sessionmaker):
    await feed_event_id(sessionmaker)
    principal_id = str(uuid.uuid4())
    first = await read_page(sessionmaker, principal_id=principal_id, limit=1)
    cursor = first.next_cursor

    with pytest.raises(SwarmError) as caught:
        await read_page(sessionmaker, principal_id=str(uuid.uuid4()), cursor=cursor)
    assert caught.value.code is ErrorCode.forbidden

    with pytest.raises(SwarmError) as caught:
        await read_page(
            sessionmaker,
            principal_id=principal_id,
            cursor=cursor,
            filters=FeedFilter(event_types=[EventType.usage_changed]),
        )
    assert caught.value.code is ErrorCode.forbidden

    replacement = "A" if cursor[0] != "A" else "B"
    with pytest.raises(SwarmError) as caught:
        await read_page(
            sessionmaker, principal_id=principal_id, cursor=replacement + cursor[1:]
        )
    assert caught.value.code is ErrorCode.validation_error


async def feed_event_id(
    sessionmaker, *, occurred_at: datetime | None = None
) -> uuid.UUID:
    async with sessionmaker() as session:
        async with session.begin():
            return await events.emit(session, make_event(occurred_at=occurred_at))


async def test_expired_cursor_returns_watermark_in_wire_error(
    sessionmaker, owner_engine, pg_db
):
    async with owner_engine.connect() as conn:
        old_at = await conn.scalar(text("SELECT clock_timestamp() - interval '31 days'"))
        expires_at = await conn.scalar(text("SELECT clock_timestamp() + interval '1 day'"))
    event_id = await feed_event_id(sessionmaker, occurred_at=old_at)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("UPDATE outbox_deliveries SET state = 'delivered' WHERE event_id = :id"),
            {"id": event_id},
        )

    retention_engine = pg_db.engine(role=RETENTION)
    try:
        retention_sessions = async_sessionmaker(retention_engine, expire_on_commit=False)
        async with retention_sessions() as session:
            async with session.begin():
                assert await feed.purge_old_feed(session) == 1
    finally:
        await retention_engine.dispose()

    principal_id = str(uuid.uuid4())
    stale_cursor = sign_cursor(
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_digest(),
        generation=1,
        seq=0,
        expires_at=expires_at,
    )
    with pytest.raises(SwarmError) as caught:
        await read_page(sessionmaker, principal_id=principal_id, cursor=stale_cursor)
    assert caught.value.code is ErrorCode.cursor_expired
    assert caught.value.watermark == "1"
    assert caught.value.current_revision == "1"


async def test_expired_time_cursor_is_never_silently_advanced(sessionmaker, owner_engine):
    principal_id = str(uuid.uuid4())
    async with owner_engine.connect() as conn:
        expires_at = await conn.scalar(text("SELECT clock_timestamp() - interval '1 second'"))
    cursor = sign_cursor(
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_digest(),
        generation=1,
        seq=0,
        expires_at=expires_at,
    )
    with pytest.raises(SwarmError) as caught:
        await read_page(sessionmaker, principal_id=principal_id, cursor=cursor)
    assert caught.value.code is ErrorCode.cursor_expired
    assert caught.value.watermark == "0"


async def test_runtime_cannot_update_or_delete_feed_events(sessionmaker, engine):
    await feed_event_id(sessionmaker)
    async with engine.begin() as conn:
        event_id = await conn.scalar(text("SELECT event_id FROM feed_events LIMIT 1"))
    for sql in (
        "UPDATE feed_events SET payload = payload WHERE event_id = :id",
        "DELETE FROM feed_events WHERE event_id = :id",
    ):
        with pytest.raises(DBAPIError) as caught:
            async with engine.begin() as conn:
                await conn.execute(text(sql), {"id": event_id})
        assert getattr(caught.value.orig, "sqlstate", None) == "42501"


async def test_feed_counter_holds_commit_order_under_reverse_writer_schedule(
    sessionmaker, owner_engine
):
    first_has_seq = asyncio.Event()
    release_first = asyncio.Event()
    second_has_pid = asyncio.Event()
    pids: dict[str, int] = {}
    ids: list[uuid.UUID] = []

    async def first_writer():
        async with sessionmaker() as session:
            async with session.begin():
                ids.append(await events.emit(session, make_event()))
                pids["first"] = await session.scalar(text("SELECT pg_backend_pid()"))
                first_has_seq.set()
                await release_first.wait()

    async def second_writer():
        await first_has_seq.wait()
        async with sessionmaker() as session:
            async with session.begin():
                pids["second"] = await session.scalar(text("SELECT pg_backend_pid()"))
                second_has_pid.set()
                ids.append(await events.emit(session, make_event()))

    first_task = asyncio.create_task(first_writer())
    second_task = None
    try:
        await asyncio.wait_for(first_has_seq.wait(), timeout=30)
        second_task = asyncio.create_task(second_writer())
        await asyncio.wait_for(second_has_pid.wait(), timeout=30)

        async def wait_until_blocked() -> None:
            for _ in range(500):
                async with owner_engine.connect() as conn:
                    wait_type = await conn.scalar(
                        text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                        {"pid": pids["second"]},
                    )
                if wait_type == "Lock":
                    return
                await asyncio.sleep(0.01)
            raise AssertionError("второй writer не дождался блокировки счётчика")

        await asyncio.wait_for(wait_until_blocked(), timeout=30)
        principal_id = str(uuid.uuid4())
        before_commit = await asyncio.wait_for(
            read_page(sessionmaker, principal_id=principal_id), timeout=30
        )
        assert before_commit.items == []
        assert before_commit.has_more is False

        release_first.set()
        await asyncio.wait_for(first_task, timeout=30)
        await asyncio.wait_for(second_task, timeout=30)
        after_commit = await asyncio.wait_for(
            read_page(
                sessionmaker, principal_id=principal_id, cursor=before_commit.next_cursor
            ),
            timeout=30,
        )
        assert [item.event_id for item in after_commit.items] == [str(value) for value in ids]
        assert after_commit.has_more is False
    finally:
        release_first.set()
        tasks = [first_task]
        if second_task is not None:
            tasks.append(second_task)
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=30)


async def test_snapshot_state_and_watermark_share_repeatable_read(
    sessionmaker, owner_engine, owner_sessionmaker
):
    async with owner_engine.begin() as conn:
        task_id = await make_task(conn)
    async with sessionmaker() as session:
        async with session.begin():
            await events.emit(session, make_event(task_id=task_id))

    reader_started = asyncio.Event()
    allow_reader = asyncio.Event()
    principal_id = str(uuid.uuid4())

    async def state_reader(session, scope, selected_task):
        assert scope.value == "task"
        assert selected_task == str(task_id)
        reader_started.set()
        await allow_reader.wait()
        row = (
            await session.execute(
                text("SELECT revision FROM tasks WHERE id = :id"),
                {"id": task_id},
            )
        ).one()
        return {"task": {"revision": row.revision}}

    async def make_snapshot():
        async with sessionmaker() as session:
            async with session.begin():
                await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                return await feed.snapshot(
                    session,
                    principal_id=principal_id,
                    signing_key=KEY,
                    state_reader=state_reader,
                    scope="task",
                    task_id=str(task_id),
                )

    snapshot_task = asyncio.create_task(make_snapshot())

    async def update_task_and_emit():
        async with owner_sessionmaker() as writer:
            async with writer.begin():
                await writer.execute(
                    text("UPDATE tasks SET revision = 2 WHERE id = :id"),
                    {"id": task_id},
                )
                await events.emit(
                    writer,
                    make_event(task_id=task_id, revision=2),
                )

    try:
        await asyncio.wait_for(reader_started.wait(), timeout=30)
        await asyncio.wait_for(update_task_and_emit(), timeout=30)
        allow_reader.set()
        snapshot = await asyncio.wait_for(snapshot_task, timeout=30)
    finally:
        allow_reader.set()
        if not snapshot_task.done():
            snapshot_task.cancel()
        await asyncio.wait_for(
            asyncio.gather(snapshot_task, return_exceptions=True), timeout=30
        )

    claims = verify_cursor(
        snapshot.cursor,
        signing_key=KEY,
        feed_id="system",
        principal_id=principal_id,
        filter_hash=filter_digest(FeedFilter(task_id=str(task_id))),
    )
    assert snapshot.entities["task"]["revision"] == 1
    assert claims.seq == "1"
    async with owner_engine.connect() as conn:
        current_revision = await conn.scalar(
            text("SELECT revision FROM tasks WHERE id = :id"), {"id": task_id}
        )
        watermark = await conn.scalar(
            text("SELECT last_seq FROM feed_counters WHERE feed_id = 'system'")
        )
    assert current_revision == 2
    assert watermark == 2
