"""C05 (→ B31/B41): согласия владельца на настоящем PostgreSQL, под ролью runtime."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.services import approvals as svc
from swarmdeck.services.approvals import ActionTarget
from swarmdeck.wire.c05_approval import TARGET_TYPES, ApprovalKind, ApprovalStatus, Decision
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=11)
OTHER = uuid.UUID(int=12)
FAR_FUTURE = datetime(2100, 1, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def target(kind=ApprovalKind.claim, *, revision=3, payload=None) -> ActionTarget:
    target_id = uuid.uuid4()
    return ActionTarget(kind, target_id, revision, svc.hash_action(kind, target_id, revision, payload or {"offer": "x"}))


async def create(sessionmaker, t=None, **kw):
    t = t or target()
    async with transaction(sessionmaker) as session:
        row = await svc.create_approval(session, owner_id=OWNER, target=t, **kw)
    return t, row


async def run(sessionmaker, fn, **kw):
    async with transaction(sessionmaker) as session:
        return await fn(session, **kw)


async def expect(code: ErrorCode, coro) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value
    return caught.value


def decide(sessionmaker, row, decision, *, owner=OWNER, revision=None, at=None):
    return run(
        sessionmaker, svc.decide, owner_id=owner, approval_id=row.approval_id,
        expected_revision=row.revision if revision is None else revision, decision=decision, at=at,
    )


def consume(sessionmaker, row, t, *, op=None, owner=OWNER, at=None):
    return run(
        sessionmaker, svc.consume, owner_id=owner, approval_id=row.approval_id, target=t,
        operation_id=op or uuid.uuid4(), at=at,
    )


async def read(sessionmaker, row, owner=OWNER):
    async with transaction(sessionmaker) as session:
        return await svc.get_approval(session, owner_id=owner, approval_id=row.approval_id)


async def test_new_approval_is_pending_for_fifteen_minutes_and_bound_to_the_exact_target(sessionmaker):
    t, row = await create(sessionmaker)
    view = await read(sessionmaker, row)
    assert (view.status, view.revision, view.action_kind) == (ApprovalStatus.pending, "1", ApprovalKind.claim)
    assert (view.target_ref.type, view.target_ref.id, view.target_revision) == ("offer_revision", str(t.target_id), "3")
    assert view.payload_hash == t.payload_hash and view.consumed_by_operation_id is None
    assert timedelta(minutes=14) < row.expires_at - row.created_at <= timedelta(minutes=15, seconds=1)


async def test_every_kind_maps_to_its_target_type_in_the_database_too(owner_sessionmaker):
    base = (
        "INSERT INTO owner_approvals (approval_id, owner_id, action_kind, target_type, target_id, target_revision, "
        "payload_hash, status, expires_at) VALUES (:a, :o, :k, :t, :i, 1, :h, 'pending', now() + interval '1 minute')"
    )
    for kind in ApprovalKind:
        params = {"a": uuid.uuid4(), "o": OWNER, "k": kind.value, "i": uuid.uuid4(), "h": "sha256:" + "a" * 64}
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text(base), {**params, "t": TARGET_TYPES[kind]})
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:
                await session.execute(text(base), {**params, "a": uuid.uuid4(), "t": "something_else"})


async def test_invalid_hash_and_negative_ttl_are_refused_before_any_row(sessionmaker):
    bad = ActionTarget(ApprovalKind.claim, uuid.uuid4(), 1, "not-a-digest")
    async with transaction(sessionmaker) as session:
        err = await expect(ErrorCode.validation_error, svc.create_approval(session, owner_id=OWNER, target=bad))
    assert err.field_errors
    async with transaction(sessionmaker) as session:
        await expect(
            ErrorCode.validation_error,
            svc.create_approval(session, owner_id=OWNER, target=target(), ttl=timedelta(seconds=-1)),
        )


async def test_approve_then_replay_is_idempotent_and_opposite_decision_conflicts(sessionmaker):
    _, row = await create(sessionmaker)
    approved = await decide(sessionmaker, row, Decision.approve)
    assert approved.status == "approved" and approved.revision == 2 and approved.decided_at is not None

    same = await decide(sessionmaker, row, Decision.approve)  # устаревшая revision, но то же решение
    assert same.revision == 2
    await expect(ErrorCode.state_conflict, decide(sessionmaker, row, Decision.reject))
    assert (await read(sessionmaker, row)).status is ApprovalStatus.approved


async def test_reject_is_final_and_cannot_be_overturned(sessionmaker):
    t, row = await create(sessionmaker)
    rejected = await decide(sessionmaker, row, Decision.reject)
    assert rejected.status == "rejected"
    await expect(ErrorCode.state_conflict, decide(sessionmaker, row, Decision.approve))
    await expect(ErrorCode.approval_required, consume(sessionmaker, row, t))


async def test_stale_revision_reports_the_current_one(sessionmaker):
    _, row = await create(sessionmaker)
    err = await expect(ErrorCode.stale_revision, decide(sessionmaker, row, Decision.approve, revision=7))
    assert err.current_revision == "1"


async def test_other_owner_sees_nothing(sessionmaker):
    t, row = await create(sessionmaker)
    for call in (
        decide(sessionmaker, row, Decision.approve, owner=OTHER),
        consume(sessionmaker, row, t, owner=OTHER),
        read(sessionmaker, row, owner=OTHER),
        run(sessionmaker, svc.revoke, owner_id=OTHER, approval_id=row.approval_id, expected_revision=1),
    ):
        await expect(ErrorCode.not_found, call)
    await expect(
        ErrorCode.not_found,
        run(sessionmaker, svc.get_approval, owner_id=OWNER, approval_id=uuid.uuid4()),
    )
    assert (await read(sessionmaker, row)).status is ApprovalStatus.pending


async def test_consume_binds_one_operation_and_replays_idempotently(sessionmaker):
    t, row = await create(sessionmaker, approved=True)
    op = uuid.uuid4()
    first = await consume(sessionmaker, row, t, op=op)
    assert (first.status, first.consumed_by_operation_id, first.revision) == ("consumed", op, 2)
    again = await consume(sessionmaker, row, t, op=op)
    assert again.revision == 2 and again.consumed_by_operation_id == op

    other_op = uuid.uuid4()
    err = await expect(ErrorCode.state_conflict, consume(sessionmaker, row, t, op=other_op))
    assert err.operation_id == str(op)  # куда уже ушло согласие
    assert (await read(sessionmaker, row)).consumed_by_operation_id == str(op)


async def test_two_concurrent_callbacks_for_one_approval_start_exactly_one_workflow(sessionmaker):
    t, row = await create(sessionmaker, approved=True)

    async def callback():
        try:
            await consume(sessionmaker, row, t)
            return "ok"
        except SwarmError as err:
            return err.code

    results = await asyncio.gather(*[callback() for _ in range(5)])
    assert results.count("ok") == 1 and results.count(ErrorCode.state_conflict) == 4
    assert (await read(sessionmaker, row)).status is ApprovalStatus.consumed

    t2, row2 = await create(sessionmaker, approved=True)
    op = uuid.uuid4()
    same = await asyncio.gather(*[consume(sessionmaker, row2, t2, op=op) for _ in range(5)])
    assert {r.consumed_by_operation_id for r in same} == {op} and {r.revision for r in same} == {2}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: ActionTarget(t.action_kind, uuid.uuid4(), t.target_revision, t.payload_hash),
        lambda t: ActionTarget(t.action_kind, t.target_id, t.target_revision + 1, t.payload_hash),
        lambda t: ActionTarget(t.action_kind, t.target_id, t.target_revision, "sha256:" + "0" * 64),
    ],
    ids=["другая цель", "изменилась версия цели", "изменилось содержимое"],
)
async def test_approval_for_one_thing_never_authorizes_another(sessionmaker, mutate):
    t, row = await create(sessionmaker, approved=True)
    await expect(ErrorCode.approval_required, consume(sessionmaker, row, mutate(t)))
    assert (await read(sessionmaker, row)).status is ApprovalStatus.approved


async def test_patch_acceptance_is_not_permission_to_deploy(sessionmaker):
    t, row = await create(sessionmaker, target(ApprovalKind.patch_accept), approved=True)
    deploy = ActionTarget(ApprovalKind.deploy, t.target_id, t.target_revision, t.payload_hash)
    err = await expect(ErrorCode.approval_required, consume(sessionmaker, row, deploy))
    assert err.message and (await read(sessionmaker, row)).status is ApprovalStatus.approved


@pytest.mark.parametrize("prepare", ["pending", "rejected", "revoked"])
async def test_only_an_approved_unexpired_approval_can_be_consumed(sessionmaker, prepare):
    t, row = await create(sessionmaker)
    if prepare == "rejected":
        await decide(sessionmaker, row, Decision.reject)
    if prepare == "revoked":
        await run(sessionmaker, svc.revoke, owner_id=OWNER, approval_id=row.approval_id, expected_revision=1)
    await expect(ErrorCode.approval_required, consume(sessionmaker, row, t))


async def test_expiry_is_checked_by_the_database_clock_without_any_cron(sessionmaker):
    t, row = await create(sessionmaker, ttl=timedelta(0))
    view = await read(sessionmaker, row)
    assert view.status is ApprovalStatus.expired  # в строке ещё pending, но по времени БД уже нет
    await expect(ErrorCode.state_conflict, decide(sessionmaker, row, Decision.approve))
    await expect(ErrorCode.approval_required, consume(sessionmaker, row, t))

    t2, fresh = await create(sessionmaker)
    approved = await decide(sessionmaker, fresh, Decision.approve)
    assert (await read(sessionmaker, fresh)).status is ApprovalStatus.approved
    await expect(ErrorCode.approval_required, consume(sessionmaker, approved, t2, at=FAR_FUTURE))
    await expect(ErrorCode.state_conflict, decide(sessionmaker, fresh, Decision.reject, at=FAR_FUTURE))


async def test_expire_due_persists_expiry_and_skips_live_approvals(sessionmaker, recorded_events):
    _, dead = await create(sessionmaker, ttl=timedelta(0))
    _, dead_approved = await create(sessionmaker, ttl=timedelta(0), approved=True)
    _, live = await create(sessionmaker)
    async with transaction(sessionmaker) as session:
        assert await svc.expire_due(session) == 2
    async with transaction(sessionmaker) as session:
        assert await svc.expire_due(session) == 0
    assert (await read(sessionmaker, dead)).status is ApprovalStatus.expired
    assert (await read(sessionmaker, dead_approved)).status is ApprovalStatus.expired
    assert (await read(sessionmaker, live)).status is ApprovalStatus.pending
    assert sum(e.event_type == "approval.expired" for e in recorded_events) == 2


async def test_revoke_blocks_later_use_and_never_undoes_a_consumed_approval(sessionmaker):
    t, row = await create(sessionmaker, approved=True)
    await expect(ErrorCode.stale_revision, run(sessionmaker, svc.revoke, owner_id=OWNER, approval_id=row.approval_id, expected_revision=9))
    revoked = await run(sessionmaker, svc.revoke, owner_id=OWNER, approval_id=row.approval_id, expected_revision=1)
    assert revoked.status == "revoked" and revoked.revision == 2
    assert (await run(sessionmaker, svc.revoke, owner_id=OWNER, approval_id=row.approval_id, expected_revision=1)).revision == 2
    await expect(ErrorCode.approval_required, consume(sessionmaker, row, t))

    t2, used = await create(sessionmaker, approved=True)
    await consume(sessionmaker, used, t2)
    await expect(ErrorCode.state_conflict, run(sessionmaker, svc.revoke, owner_id=OWNER, approval_id=used.approval_id, expected_revision=2))
    assert (await read(sessionmaker, used)).status is ApprovalStatus.consumed


async def test_owner_pressing_the_action_creates_and_consumes_in_one_transaction(sessionmaker):
    t, op = target(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        row = await svc.create_approval(session, owner_id=OWNER, target=t, approved=True)
        used = await svc.consume(session, owner_id=OWNER, approval_id=row.approval_id, target=t, operation_id=op)
    assert used.status == "consumed" and used.consumed_by_operation_id == op and used.revision == 2

    with pytest.raises(SwarmError):  # откат всей транзакции — согласия как не бывало
        async with transaction(sessionmaker) as session:
            row2 = await svc.create_approval(session, owner_id=OWNER, target=t, approved=True)
            await svc.consume(session, owner_id=OWNER, approval_id=row2.approval_id, target=target(), operation_id=op)
    async with transaction(sessionmaker) as session:
        count = (await session.execute(text("SELECT count(*) FROM owner_approvals"))).scalar_one()
    assert count == 1


async def test_events_trace_the_lifecycle_without_leaking_payload(sessionmaker, recorded_events):
    t, row = await create(sessionmaker)
    await decide(sessionmaker, row, Decision.approve)
    await consume(sessionmaker, row, t, at=None)
    kinds = [e.event_type for e in recorded_events]
    assert kinds == ["approval.requested", "approval.decided", "approval.consumed"]
    assert all(e.entity_type == "approval" and e.entity_id == row.approval_id for e in recorded_events)
    assert recorded_events[-1].entity_revision == 3
    assert all(set(e.payload) == {"action_kind", "status"} for e in recorded_events)


async def test_database_keeps_action_fields_immutable_and_statuses_forward_only(sessionmaker, owner_sessionmaker):
    t, row = await create(sessionmaker)
    pk = {"a": row.approval_id}
    forbidden_updates = [
        "UPDATE owner_approvals SET target_id = gen_random_uuid() WHERE approval_id = :a",
        "UPDATE owner_approvals SET target_revision = 99 WHERE approval_id = :a",
        "UPDATE owner_approvals SET payload_hash = 'sha256:' || repeat('b', 64) WHERE approval_id = :a",
        "UPDATE owner_approvals SET expires_at = expires_at + interval '1 day' WHERE approval_id = :a",
        "UPDATE owner_approvals SET owner_id = gen_random_uuid() WHERE approval_id = :a",
        "UPDATE owner_approvals SET status = 'consumed', consumed_by_operation_id = gen_random_uuid(), decided_at = now() WHERE approval_id = :a",
    ]
    for sql in forbidden_updates:
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:  # даже суперпользователь
                await session.execute(text(sql), pk)

    await decide(sessionmaker, row, Decision.reject)
    for sql in ("UPDATE owner_approvals SET status = 'approved' WHERE approval_id = :a",
                "UPDATE owner_approvals SET status = 'pending' WHERE approval_id = :a"):
        with pytest.raises(DBAPIError):
            async with transaction(owner_sessionmaker) as session:
                await session.execute(text(sql), pk)

    t2, used = await create(sessionmaker, approved=True)
    await consume(sessionmaker, used, t2)
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE owner_approvals SET consumed_by_operation_id = gen_random_uuid() WHERE approval_id = :a"),
                {"a": used.approval_id},
            )
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text("DELETE FROM owner_approvals"))


async def test_one_operation_cannot_consume_two_approvals(sessionmaker):
    op = uuid.uuid4()
    t1, a = await create(sessionmaker, approved=True)
    t2, b = await create(sessionmaker, approved=True)
    await consume(sessionmaker, a, t1, op=op)
    with pytest.raises(DBAPIError):  # индекс: consumed_by_operation_id уникален
        await consume(sessionmaker, b, t2, op=op)


async def test_the_followup_job_turns_due_approvals_into_expired_rows(sessionmaker):
    """`expire_due` не вызывался ниоткуда: статус считался истёкшим при чтении, а строка оставалась `pending`.

    Теперь его зовёт cron-работа `waits_followup` (каждые 5 минут). Проверяем ровно то, что она делает."""
    from swarmdeck.services import jobs

    # Поля согласия неизменны (триггер БД), поэтому «просроченность» задаётся при создании, а не UPDATE.
    t, row = await create(sessionmaker, ttl=timedelta(seconds=0))  # уже просрочено
    live = await create(sessionmaker)  # свежее, трогать нельзя

    async with transaction(sessionmaker) as session:
        assert await svc.expire_due(session) == 1  # только просроченная

    async with transaction(sessionmaker) as session:
        states = dict((await session.execute(text(
            "SELECT approval_id, status FROM owner_approvals WHERE approval_id IN (:a, :b)"
        ), {"a": row.approval_id, "b": live[1].approval_id})).all())
    assert states[row.approval_id] == "expired"
    assert states[live[1].approval_id] == "pending"  # живое одобрение не тронуто

    # И работа действительно зарегистрирована под тем же именем, что в расписании.
    assert "waits_followup" in jobs.build_registry(sessionmaker, OWNER, swarm=True)
