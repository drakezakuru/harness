"""C08 contract tests against PostgreSQL."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck.db.roles import RETENTION
from swarmdeck.services import events, outbox
from swarmdeck.wire.c08_outbox import Consumer
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


def make_event(**overrides) -> events.DomainEvent:
    values = {
        "event_type": "task.changed",
        "entity_type": "task",
        "entity_id": uuid.uuid4(),
        "entity_revision": 1,
        "correlation_id": uuid.uuid4(),
        "payload": {"invalidate": True, "reason": "changed"},
    }
    values.update(overrides)
    return events.DomainEvent(**values)


async def emit_one(sessionmaker, event: events.DomainEvent | None = None) -> uuid.UUID:
    async with sessionmaker() as session:
        async with session.begin():
            return await events.emit(session, event or make_event())


async def row_for(owner_engine, event_id: uuid.UUID) -> dict:
    async with owner_engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT state, attempt_no, lease_id, lease_epoch, lease_expires_at, "
                    "last_error_code, available_at, remote_message_ref FROM outbox_deliveries "
                    "WHERE event_id = :id AND consumer = 'telegram'"
                ),
                {"id": event_id},
            )
        ).mappings().one()
    return dict(row)


async def test_emit_writes_event_deliveries_and_feed_in_one_transaction(sessionmaker, owner_engine):
    event = make_event()
    async with sessionmaker() as session:
        async with session.begin():
            event_id = await events.emit(session, event)

    async with owner_engine.connect() as conn:
        outbox_row = (
            await conn.execute(
                text("SELECT type, schema_version, entity_id FROM outbox_events WHERE event_id = :id"),
                {"id": event_id},
            )
        ).mappings().one()
        deliveries = (
            await conn.execute(
                text("SELECT consumer, state FROM outbox_deliveries WHERE event_id = :id ORDER BY consumer"),
                {"id": event_id},
            )
        ).all()
        feed_row = (
            await conn.execute(
                text("SELECT seq, event_type, payload FROM feed_events WHERE event_id = :id"),
                {"id": event_id},
            )
        ).mappings().one()
        counter = await conn.scalar(text("SELECT last_seq FROM feed_counters WHERE feed_id = 'system'"))

    assert outbox_row["type"] == "task.changed"
    assert outbox_row["schema_version"] == "0.2"
    assert outbox_row["entity_id"] == event.entity_id
    assert {row.consumer for row in deliveries} == {"telegram", "jsonl"}
    assert {row.state for row in deliveries} == {"pending"}
    assert feed_row["seq"] == counter == 1
    assert feed_row["event_type"] == "task.changed"
    assert feed_row["payload"] == event.payload


async def test_secret_payload_is_rejected_without_persisting_any_rows(sessionmaker, owner_engine):
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker() as session:
            async with session.begin():
                await events.emit(session, make_event(payload={"api_key": "synthetic"}))
    assert caught.value.code is ErrorCode.validation_error

    async with owner_engine.connect() as conn:
        counts = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM outbox_events), "
                    "(SELECT count(*) FROM outbox_deliveries), "
                    "(SELECT count(*) FROM feed_events), "
                    "(SELECT last_seq FROM feed_counters WHERE feed_id = 'system')"
                )
            )
        ).one()
    assert counts == (0, 0, 0, 0)


async def test_emit_rows_roll_back_with_the_callers_transaction(sessionmaker, owner_engine):
    event_id: uuid.UUID | None = None
    with pytest.raises(RuntimeError, match="cancel emit"):
        async with sessionmaker() as session:
            async with session.begin():
                event_id = await events.emit(session, make_event())
                raise RuntimeError("cancel emit")

    assert event_id is not None
    async with owner_engine.connect() as conn:
        counts = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM outbox_events WHERE event_id = :event_id), "
                    "(SELECT count(*) FROM outbox_deliveries WHERE event_id = :event_id), "
                    "(SELECT count(*) FROM feed_events WHERE event_id = :event_id), "
                    "(SELECT last_seq FROM feed_counters WHERE feed_id = 'system')"
                ),
                {"event_id": event_id},
            )
        ).one()
    assert counts == (0, 0, 0, 0)


async def test_emit_without_a_caller_transaction_is_rejected(sessionmaker):
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await events.emit(session, make_event())
    assert caught.value.code is ErrorCode.state_conflict


async def test_unknown_event_type_is_visible_as_dead_letter(sessionmaker, owner_engine):
    # `task.*` теперь отображается в реестр (task.changed), поэтому неизвестным служит имя вне известных доменов
    event_id = await emit_one(sessionmaker, make_event(event_type="vendor.unknown"))
    async with owner_engine.connect() as conn:
        state, error_code = (
            await conn.execute(
                text(
                    "SELECT state, last_error_code FROM outbox_deliveries "
                    "WHERE event_id = :id AND consumer = 'telegram'"
                ),
                {"id": event_id},
            )
        ).one()
        feed_count = await conn.scalar(
            text("SELECT count(*) FROM feed_events WHERE event_id = :id"), {"id": event_id}
        )
    assert state == "dead_letter"
    assert error_code == ErrorCode.unsupported_schema.value
    assert feed_count == 0


async def test_polling_claim_recovers_when_notification_is_not_consumed(sessionmaker):
    event_id = await emit_one(sessionmaker)
    async with sessionmaker() as session:
        async with session.begin():
            claims = await outbox.claim(session, Consumer.telegram)
    assert len(claims) == 1
    assert claims[0].event.event_id == str(event_id)


async def test_two_workers_skip_a_delivery_held_by_the_first(sessionmaker):
    await emit_one(sessionmaker)
    claimed = asyncio.Event()
    release = asyncio.Event()

    async def first_worker():
        async with sessionmaker() as session:
            async with session.begin():
                result = await outbox.claim(session, Consumer.telegram)
                assert len(result) == 1
                claimed.set()
                await release.wait()
                return result

    first_task = asyncio.create_task(first_worker())
    try:
        await asyncio.wait_for(claimed.wait(), timeout=30)

        async def second_worker():
            async with sessionmaker() as session:
                async with session.begin():
                    return await outbox.claim(session, Consumer.telegram)

        second = await asyncio.wait_for(second_worker(), timeout=30)
    finally:
        release.set()
        first = await asyncio.wait_for(first_task, timeout=30)
    assert second == []
    assert first[0].lease_epoch == "1"


async def test_crash_after_send_can_redeliver_and_old_lease_cannot_ack(
    sessionmaker, owner_engine
):
    event_id = await emit_one(sessionmaker)
    async with sessionmaker() as session:
        async with session.begin():
            first = (await outbox.claim(session, Consumer.telegram))[0]

    # Simulated successful send followed by process crash: no ack was committed.
    async with sessionmaker() as session:
        async with session.begin():
            assert await outbox.claim(session, Consumer.telegram) == []

    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE outbox_deliveries SET lease_expires_at = clock_timestamp() - interval '1 second' "
                "WHERE event_id = :id AND consumer = 'telegram'"
            ),
            {"id": event_id},
        )
    async with sessionmaker() as session:
        async with session.begin():
            second = (await outbox.claim(session, Consumer.telegram))[0]

    assert second.event.event_id == first.event.event_id
    assert second.lease_id != first.lease_id
    assert int(second.lease_epoch) > int(first.lease_epoch)
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker() as session:
            async with session.begin():
                await outbox.ack(session, first)
    assert caught.value.code is ErrorCode.state_conflict

    async with sessionmaker() as session:
        async with session.begin():
            await outbox.ack(session, second, remote_message_ref="msg-1")
    state = await row_for(owner_engine, event_id)
    assert state["state"] == "delivered"
    assert state["remote_message_ref"] == "msg-1"


async def test_eight_failures_dead_letter_and_manual_retry_keeps_event_id(
    sessionmaker, owner_engine
):
    event_id = await emit_one(sessionmaker)
    async with owner_engine.connect() as conn:
        at = await conn.scalar(text("SELECT clock_timestamp()"))

    for attempt in range(1, 9):
        async with sessionmaker() as session:
            async with session.begin():
                claim = (await outbox.claim(session, Consumer.telegram, at=at))[0]
                assert claim.attempt_no == attempt
                state = await outbox.fail(
                    session,
                    claim,
                    error_code=ErrorCode.rate_limited,
                    retry_after_seconds=1,
                    at=at,
                )
        at += timedelta(seconds=65)
        assert state == ("dead_letter" if attempt == 8 else "pending")

    before = await row_for(owner_engine, event_id)
    assert before["attempt_no"] == 8
    assert before["last_error_code"] == ErrorCode.rate_limited.value
    async with sessionmaker() as session:
        async with session.begin():
            await outbox.retry_dead_letter(session, event_id, Consumer.telegram)
    retried = await row_for(owner_engine, event_id)
    assert retried["state"] == "pending"
    assert retried["attempt_no"] == 0
    assert retried["lease_epoch"] == before["lease_epoch"]

    async with sessionmaker() as session:
        async with session.begin():
            claim = (await outbox.claim(session, Consumer.telegram))[0]
            assert claim.event.event_id == str(event_id)
    async with sessionmaker() as session:
        async with session.begin():
            await outbox.fail(
                session,
                claim,
                error_code=ErrorCode.rate_limited,
                retry_after_seconds=600,
            )
    async with owner_engine.connect() as conn:
        protects_retry_after = await conn.scalar(
            text(
                "SELECT available_at >= clock_timestamp() + interval '599 seconds' "
                "FROM outbox_deliveries WHERE event_id = :id AND consumer = 'telegram'"
            ),
            {"id": event_id},
        )
    assert protects_retry_after is True


async def test_unknown_schema_is_dead_lettered_instead_of_dropped(
    sessionmaker, owner_engine
):
    event_id = uuid.uuid4()
    async with owner_engine.connect() as conn:
        now = await conn.scalar(text("SELECT clock_timestamp()"))
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO outbox_events "
                "(event_id, type, schema_version, entity_type, entity_id, entity_revision, "
                "occurred_at, correlation_id) "
                "VALUES (:id, 'task.changed', '9.9', 'task', :entity, 1, :now, :corr)"
            ),
            {"id": event_id, "entity": uuid.uuid4(), "now": now, "corr": uuid.uuid4()},
        )
        await conn.execute(
            text(
                "INSERT INTO outbox_deliveries (event_id, consumer) "
                "VALUES (:id, 'telegram')"
            ),
            {"id": event_id},
        )

    async with sessionmaker() as session:
        async with session.begin():
            assert await outbox.claim(session, Consumer.telegram) == []
    row = await row_for(owner_engine, event_id)
    assert row["state"] == "dead_letter"
    assert row["last_error_code"] == ErrorCode.unsupported_schema.value


async def test_retention_deletes_only_old_delivered_events(
    sessionmaker, owner_engine, pg_db
):
    async with owner_engine.connect() as conn:
        old_at = await conn.scalar(text("SELECT clock_timestamp() - interval '31 days'"))
    event_id = await emit_one(sessionmaker, make_event(occurred_at=old_at))

    retention_engine = pg_db.engine(role=RETENTION)
    try:
        retention_sessions = async_sessionmaker(retention_engine, expire_on_commit=False)
        async with retention_engine.connect() as conn:
            role, can_delete = (
                await conn.execute(
                    text(
                        "SELECT current_user, has_table_privilege(current_user, 'outbox_events', 'DELETE')"
                    )
                )
            ).one()
        assert role == RETENTION and can_delete is True
        async with retention_sessions() as session:
            async with session.begin():
                assert await outbox.purge_delivered(session) == 0
        async with owner_engine.connect() as conn:
            assert await conn.scalar(
                text("SELECT count(*) FROM outbox_events WHERE event_id = :id"),
                {"id": event_id},
            ) == 1

        async with owner_engine.begin() as conn:
            await conn.execute(
                text(
                    "UPDATE outbox_deliveries SET state = 'delivered' "
                    "WHERE event_id = :id"
                ),
                {"id": event_id},
            )
        async with retention_sessions() as session:
            async with session.begin():
                assert await outbox.purge_delivered(session) == 1
        async with owner_engine.connect() as conn:
            assert await conn.scalar(
                text("SELECT count(*) FROM outbox_events WHERE event_id = :id"),
                {"id": event_id},
            ) == 0
    finally:
        await retention_engine.dispose()


async def _claim_one(sessionmaker):
    async with sessionmaker() as session:
        async with session.begin():
            return (await outbox.claim(session, Consumer.telegram))[0]


async def test_defer_returns_to_pending_without_counting_an_attempt(sessionmaker, owner_engine):
    event_id = await emit_one(sessionmaker)
    claim = await _claim_one(sessionmaker)
    async with sessionmaker() as session:
        async with session.begin():
            assert await outbox.deferred_reason(session, claim) is None
            await outbox.defer(
                session,
                claim,
                available_at=await session.scalar(
                    text("SELECT clock_timestamp() + interval '1 hour'")
                ),
                reason="quiet_hours",
            )
    state = await row_for(owner_engine, event_id)
    assert state["state"] == "pending"
    assert state["last_error_code"] == "quiet_hours"
    assert state["lease_id"] is None
    # Lease is gone: a second defer with the same claim is a conflict.
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker() as session:
            async with session.begin():
                await outbox.defer(
                    session,
                    claim,
                    available_at=await session.scalar(text("SELECT clock_timestamp()")),
                    reason="digest_wait",
                )
    assert caught.value.code is ErrorCode.state_conflict


async def test_defer_rejects_unknown_reason(sessionmaker):
    await emit_one(sessionmaker)
    claim = await _claim_one(sessionmaker)
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker() as session:
            async with session.begin():
                await outbox.defer(
                    session,
                    claim,
                    available_at=await session.scalar(text("SELECT clock_timestamp()")),
                    reason="whatever",
                )
    assert caught.value.code is ErrorCode.validation_error


async def test_ack_rejects_oversized_remote_ref_and_fail_rejects_bad_arguments(sessionmaker):
    await emit_one(sessionmaker)
    claim = await _claim_one(sessionmaker)
    cases = (
        (lambda s: outbox.ack(s, claim, remote_message_ref="x" * 513), ErrorCode.payload_too_large),
        (lambda s: outbox.fail(s, claim, error_code="not_a_code"), ErrorCode.validation_error),
        (lambda s: outbox.fail(s, claim, retry_after_seconds=-1), ErrorCode.validation_error),
        (lambda s: outbox.fail(s, claim, retry_after_seconds=True), ErrorCode.validation_error),
        (lambda s: outbox.fail(s, claim, retry_after_seconds=2_147_483_648), ErrorCode.validation_error),
    )
    for call, expected in cases:
        with pytest.raises(SwarmError) as caught:
            async with sessionmaker() as session:
                async with session.begin():
                    await call(session)
        assert caught.value.code is expected


async def test_fail_with_a_stale_lease_is_a_state_conflict(sessionmaker):
    await emit_one(sessionmaker)
    claim = await _claim_one(sessionmaker)
    async with sessionmaker() as session:
        async with session.begin():
            await outbox.fail(session, claim)
    with pytest.raises(SwarmError) as caught:
        async with sessionmaker() as session:
            async with session.begin():
                await outbox.fail(session, claim)
    assert caught.value.code is ErrorCode.state_conflict


async def test_claim_dead_letters_a_delivery_that_already_used_all_attempts(
    sessionmaker, owner_engine
):
    event_id = await emit_one(sessionmaker)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE outbox_deliveries SET attempt_no = :n "
                "WHERE event_id = :id AND consumer = 'telegram'"
            ),
            {"n": outbox.MAX_ATTEMPTS, "id": event_id},
        )
    async with sessionmaker() as session:
        async with session.begin():
            assert await outbox.claim(session, Consumer.telegram) == []
    state = await row_for(owner_engine, event_id)
    assert state["state"] == "dead_letter"
    assert state["last_error_code"] == ErrorCode.dependency_unavailable.value


async def test_retry_dead_letter_validates_input_and_requires_a_dead_letter(sessionmaker):
    event_id = await emit_one(sessionmaker)
    for bad_id, expected in (("not-a-uuid", ErrorCode.validation_error), (event_id, ErrorCode.state_conflict)):
        with pytest.raises(SwarmError) as caught:
            async with sessionmaker() as session:
                async with session.begin():
                    await outbox.retry_dead_letter(session, bad_id, Consumer.telegram)
        assert caught.value.code is expected


async def test_purge_delivered_validates_limit(sessionmaker):
    for bad in (0, 1001, True):
        with pytest.raises(SwarmError) as caught:
            async with sessionmaker() as session:
                async with session.begin():
                    await outbox.purge_delivered(session, limit=bad)
        assert caught.value.code is ErrorCode.validation_error
