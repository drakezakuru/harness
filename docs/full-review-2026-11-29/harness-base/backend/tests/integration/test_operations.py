"""C04: внешние операции на настоящем PostgreSQL (под ролью runtime)."""

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.services import budget
from swarmdeck.services import operations as ops
from swarmdeck.testing.factories import digest, make_task
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState, Sent
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

READ, IDEMP, NONREP = OperationSafety.read_only, OperationSafety.remote_idempotent, OperationSafety.nonrepeatable


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    """До слияния DB-04 события пишет заглушка-регистратор; настоящий emit — в test_operations_events."""
    return recorded_events


@pytest.fixture
async def task_id(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await make_task(await session.connection())


async def prep(sessionmaker, task_id, *, key=None, safety=READ, kind=OperationKind.fetch, args="a"):
    async with transaction(sessionmaker) as session:
        return await ops.prepare(
            session, kind=kind, safety=safety, logical_action_key=key or f"k:{uuid.uuid4()}",
            arguments_hash=digest(args), task_id=task_id,
        )


async def dispatch_it(sessionmaker, p, **kw):
    async with transaction(sessionmaker) as session:
        return await ops.dispatch(session, p.attempt.attempt_id, expected_revision=p.operation.revision, **kw)


async def count(sessionmaker, model, *where) -> int:
    async with transaction(sessionmaker) as session:
        return (await session.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


async def dto_of(sessionmaker, operation_id):
    async with transaction(sessionmaker) as session:
        return await ops.get_operation(session, operation_id)


async def expect(code: ErrorCode, coro) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value
    return caught.value


async def test_prepare_is_idempotent_by_logical_key_and_refuses_other_arguments(sessionmaker, task_id):
    first = await prep(sessionmaker, task_id, key="fetch:page-1")
    again = await prep(sessionmaker, task_id, key="fetch:page-1")
    assert first.created and not again.created
    assert again.operation.operation_id == first.operation.operation_id
    assert again.attempt.attempt_id == first.attempt.attempt_id
    assert (first.attempt.attempt_no, first.attempt.state, first.attempt.sent) == (1, "prepared", "no")
    assert first.operation.state == "prepared" and first.operation.revision == 1

    async def other_args():
        await prep(sessionmaker, task_id, key="fetch:page-1", args="другие аргументы")

    await expect(ErrorCode.idempotency_conflict, other_args())
    await prep(sessionmaker, task_id, key="fetch:page-2")
    assert await count(sessionmaker, ExternalOperation) == 2


async def test_workflow_scope_without_task_is_unique_per_scope(sessionmaker):
    async def make(scope):
        async with transaction(sessionmaker) as session:
            return await ops.prepare(
                session, kind=OperationKind.restore, safety=NONREP, logical_action_key="restore:1",
                arguments_hash=digest("x"), workflow_scope=scope,
            )

    a, a2, b = await make("restore-A"), await make("restore-A"), await make("restore-B")
    assert a2.operation.operation_id == a.operation.operation_id and not a2.created
    assert b.operation.operation_id != a.operation.operation_id

    async def neither():
        async with transaction(sessionmaker) as session:
            await ops.prepare(session, kind=OperationKind.fetch, safety=READ, logical_action_key="k", arguments_hash=digest())

    await expect(ErrorCode.validation_error, neither())


async def test_concurrent_prepare_of_the_same_action_creates_one_operation(sessionmaker, task_id):
    async def one():
        return await prep(sessionmaker, task_id, key="same")

    results = await asyncio.gather(*[one() for _ in range(6)])
    assert sum(r.created for r in results) == 1
    assert len({r.operation.operation_id for r in results}) == 1
    assert await count(sessionmaker, ExternalOperation) == 1 and await count(sessionmaker, OperationAttempt) == 1


async def test_happy_path_records_attempt_evidence_and_events(sessionmaker, task_id, recorded_events):
    p = await prep(sessionmaker, task_id)
    d = await dispatch_it(sessionmaker, p)
    assert (d.operation.state, d.operation.revision, d.attempt.state, d.attempt.sent) == ("dispatched", 2, "dispatched", "unknown")
    assert d.operation.dispatched_at is not None

    evidence, artifact = uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        f = await ops.finalize_success(
            session, p.attempt.attempt_id, evidence_id=evidence, result_artifact_id=artifact,
            provider_request_ref="req-1", remote_ref="remote-1",
        )
    assert f.changed and f.operation.state == "succeeded" and f.operation.revision == 3
    assert (f.attempt.state, f.attempt.outcome, f.attempt.sent) == ("final", "success", "yes")
    assert f.attempt.finished_at is not None and f.operation.settled_at is not None

    view = await dto_of(sessionmaker, p.operation.operation_id)
    assert view.state is OperationState.succeeded and view.attempt_ids == [str(p.attempt.attempt_id)]
    assert view.outcome_evidence_id == str(evidence) and view.result_artifact_id == str(artifact)
    assert not {"remote_ref", "remote_idempotency_key"} & set(view.model_dump())
    assert [e.event_type for e in recorded_events] == ["operation.dispatched", "operation.succeeded"]
    assert recorded_events[0].task_id == task_id and recorded_events[1].entity_revision == 3


async def _dispatch_with(sessionmaker, p, revision):
    async with transaction(sessionmaker) as session:
        return await ops.dispatch(session, p.attempt.attempt_id, expected_revision=revision)


async def test_dispatch_checks_revision_state_pause_and_authority(sessionmaker, owner_sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)
    err = await expect(ErrorCode.stale_revision, _dispatch_with(sessionmaker, p, 99))
    assert err.current_revision == "1"

    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE system_control SET paused = true"))
    await expect(ErrorCode.system_paused, dispatch_it(sessionmaker, p))
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE system_control SET paused = false"))

    async def revoked(_session):
        raise SwarmError(ErrorCode.stale_run)

    await expect(ErrorCode.stale_run, dispatch_it(sessionmaker, p, authority_check=revoked))
    assert (await dto_of(sessionmaker, p.operation.operation_id)).state is OperationState.prepared

    await dispatch_it(sessionmaker, p)
    await expect(ErrorCode.state_conflict, _dispatch_with(sessionmaker, p, 2))


async def test_paid_dispatch_requires_a_real_held_reservation(sessionmaker, owner_sessionmaker, task_id):
    p = await prep(sessionmaker, task_id, kind=OperationKind.llm)
    await expect(ErrorCode.budget_unknown, dispatch_it(sessionmaker, p, paid=True))
    assert (await dto_of(sessionmaker, p.operation.operation_id)).state is OperationState.prepared

    with pytest.raises(DBAPIError):  # выдуманный резерв: FK не даёт сослаться на несуществующий
        async with transaction(sessionmaker) as session:
            await session.execute(
                text("UPDATE operation_attempts SET reservation_id = :r WHERE attempt_id = :a"),
                {"r": uuid.uuid4(), "a": p.attempt.attempt_id},
            )

    async with transaction(sessionmaker) as session:
        reservation = await budget.reserve_budget(
            session, p.attempt.attempt_id, upper_bound_usd="0.5", source_revision=1, price_revision=3
        )
    d = await dispatch_it(sessionmaker, p, paid=True)
    assert d.attempt.reservation_id == uuid.UUID(reservation.reservation_id) and d.attempt.price_revision == 3
    assert d.attempt.state == "dispatched" and d.operation.state == "dispatched"
    async with transaction(sessionmaker) as session:
        state = (await session.execute(text("SELECT state FROM budget_reservations"))).scalar_one()
    assert state == "dispatched"


async def test_failure_needs_evidence_and_matching_proof_of_sending(sessionmaker, task_id):
    async def fail(attempt_id, *, evidence, sent):
        async with transaction(sessionmaker) as session:
            return await ops.finalize_failure(session, attempt_id, evidence_id=evidence, sent=sent)

    p = await prep(sessionmaker, task_id)
    await expect(ErrorCode.validation_error, fail(p.attempt.attempt_id, evidence=None, sent=Sent.no))
    await expect(ErrorCode.validation_error, fail(p.attempt.attempt_id, evidence=uuid.uuid4(), sent=Sent.unknown))
    await expect(ErrorCode.state_conflict, fail(p.attempt.attempt_id, evidence=uuid.uuid4(), sent=Sent.yes))
    done = await fail(p.attempt.attempt_id, evidence=uuid.uuid4(), sent=Sent.no)
    assert done.operation.state == "failed" and done.attempt.outcome == "error" and done.attempt.sent == "no"

    q = await prep(sessionmaker, task_id)
    await dispatch_it(sessionmaker, q)
    await expect(ErrorCode.state_conflict, fail(q.attempt.attempt_id, evidence=uuid.uuid4(), sent=Sent.no))
    sent_failure = await fail(q.attempt.attempt_id, evidence=uuid.uuid4(), sent=Sent.yes)
    assert sent_failure.operation.state == "failed" and sent_failure.attempt.sent == "yes"


async def test_timeout_after_dispatch_is_unknown_not_failed(sessionmaker, task_id, recorded_events):
    p = await prep(sessionmaker, task_id, safety=NONREP, kind=OperationKind.registration)
    await dispatch_it(sessionmaker, p)
    async with transaction(sessionmaker) as session:
        u = await ops.mark_unknown(session, p.attempt.attempt_id, reason="таймаут ответа")
    assert u.changed and u.operation.state == "unknown" and u.operation.unknown_reason == "таймаут ответа"
    assert (u.attempt.state, u.attempt.outcome, u.attempt.sent) == ("final", "unknown", "unknown")
    assert u.operation.reconciliation_due_at is not None

    async with transaction(sessionmaker) as session:
        again = await ops.mark_unknown(session, p.attempt.attempt_id, reason="ещё раз")
    assert not again.changed and again.operation.unknown_reason == "таймаут ответа"
    assert [e.event_type for e in recorded_events].count("operation.unknown") == 1

    fresh = await prep(sessionmaker, task_id)
    async def not_dispatched():
        async with transaction(sessionmaker) as session:
            await ops.mark_unknown(session, fresh.attempt.attempt_id, reason="x")
    await expect(ErrorCode.state_conflict, not_dispatched())


async def _unknown_operation(sessionmaker, task_id, safety):
    p = await prep(sessionmaker, task_id, safety=safety)
    await dispatch_it(sessionmaker, p)
    async with transaction(sessionmaker) as session:
        u = await ops.mark_unknown(session, p.attempt.attempt_id, reason="обрыв")
    return p, u.operation


async def _retry(sessionmaker, op, **kw):
    async with transaction(sessionmaker) as session:
        return await ops.retry(session, op.operation_id, expected_revision=op.revision, **kw)


async def test_nonrepeatable_unknown_is_never_blindly_retried(sessionmaker, task_id):
    _, op = await _unknown_operation(sessionmaker, task_id, NONREP)
    await expect(ErrorCode.operation_unknown, _retry(sessionmaker, op))
    assert await count(sessionmaker, OperationAttempt, OperationAttempt.operation_id == op.operation_id) == 1


async def test_read_only_retry_adds_an_attempt_to_the_same_operation(sessionmaker, task_id):
    p, op = await _unknown_operation(sessionmaker, task_id, READ)
    await expect(ErrorCode.stale_revision, _retry(sessionmaker, SimpleNamespace(operation_id=op.operation_id, revision=1)))
    again = await _retry(sessionmaker, op)
    assert again.created and again.operation.operation_id == p.operation.operation_id
    assert again.attempt.attempt_no == 2 and again.attempt.state == "prepared" and again.attempt.sent == "no"
    assert again.operation.state == "prepared"
    view = await dto_of(sessionmaker, op.operation_id)
    assert len(view.attempt_ids) == 2 and view.attempt_ids[0] == str(p.attempt.attempt_id)


async def test_remote_idempotent_retry_only_inside_a_proven_provider_window(sessionmaker, task_id):
    _, op = await _unknown_operation(sessionmaker, task_id, IDEMP)
    await expect(ErrorCode.operation_unknown, _retry(sessionmaker, op))
    assert (await _retry(sessionmaker, op, provider_window_ok=True)).attempt.attempt_no == 2


async def test_known_failure_may_be_retried_even_for_nonrepeatable(sessionmaker, task_id):
    p = await prep(sessionmaker, task_id, safety=NONREP)
    await dispatch_it(sessionmaker, p)
    async with transaction(sessionmaker) as session:
        failed = await ops.finalize_failure(session, p.attempt.attempt_id, evidence_id=uuid.uuid4(), sent=Sent.yes)
    assert (await _retry(sessionmaker, failed.operation)).attempt.attempt_no == 2


async def test_succeeded_operation_is_not_retried(sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)
    await dispatch_it(sessionmaker, p)
    async with transaction(sessionmaker) as session:
        done = await ops.finalize_success(session, p.attempt.attempt_id)
    await expect(ErrorCode.state_conflict, _retry(sessionmaker, done.operation))


async def test_reconcile_requires_evidence_and_only_applies_to_unknown(sessionmaker, task_id):
    _, op = await _unknown_operation(sessionmaker, task_id, NONREP)

    async def rec(operation_id, outcome, evidence):
        async with transaction(sessionmaker) as session:
            return await ops.reconcile(session, operation_id, outcome=outcome, evidence_id=evidence)

    await expect(ErrorCode.validation_error, rec(op.operation_id, OperationState.succeeded, None))
    await expect(ErrorCode.validation_error, rec(op.operation_id, OperationState.unknown, uuid.uuid4()))
    evidence = uuid.uuid4()
    ok = await rec(op.operation_id, OperationState.succeeded, evidence)
    assert ok.changed and ok.operation.state == "succeeded" and ok.operation.outcome_evidence_id == evidence
    assert not (await rec(op.operation_id, OperationState.succeeded, evidence)).changed
    await expect(ErrorCode.state_conflict, rec(op.operation_id, OperationState.failed, uuid.uuid4()))
    await expect(ErrorCode.not_found, rec(uuid.uuid4(), OperationState.failed, uuid.uuid4()))

    prepared = await prep(sessionmaker, task_id)
    await expect(ErrorCode.state_conflict, rec(prepared.operation.operation_id, OperationState.failed, uuid.uuid4()))


async def test_two_finalizers_produce_one_final_attempt(sessionmaker, task_id, recorded_events):
    p = await prep(sessionmaker, task_id)
    await dispatch_it(sessionmaker, p)

    async def finalize():
        async with transaction(sessionmaker) as session:
            return await ops.finalize_success(session, p.attempt.attempt_id, evidence_id=uuid.uuid4())

    a, b = await asyncio.gather(finalize(), finalize())
    assert sorted([a.changed, b.changed]) == [False, True]
    view = await dto_of(sessionmaker, p.operation.operation_id)
    assert view.state is OperationState.succeeded and view.revision == "3" and len(view.attempt_ids) == 1
    assert [e.event_type for e in recorded_events].count("operation.succeeded") == 1


async def test_failing_hook_rolls_back_the_whole_transition(sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)

    async def boom(_session, _op, _attempt):
        raise RuntimeError("расчёт не удался")

    with pytest.raises(RuntimeError):
        await dispatch_it(sessionmaker, p, on_dispatch=boom)
    assert (await dto_of(sessionmaker, p.operation.operation_id)).state is OperationState.prepared

    await dispatch_it(sessionmaker, p)
    with pytest.raises(RuntimeError):
        async with transaction(sessionmaker) as session:
            await ops.finalize_success(session, p.attempt.attempt_id, after_finalize=boom)
    assert (await dto_of(sessionmaker, p.operation.operation_id)).state is OperationState.dispatched


async def test_hooks_see_the_new_state_inside_the_same_transaction(sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)
    seen = []

    async def watch(_session, op, attempt):
        seen.append((op.state, attempt.state, op.revision))

    await dispatch_it(sessionmaker, p, on_dispatch=watch)
    async with transaction(sessionmaker) as session:
        await ops.finalize_success(session, p.attempt.attempt_id, after_finalize=watch)
    assert seen == [("dispatched", "dispatched", 2), ("succeeded", "final", 3)]


async def test_secret_in_free_text_is_refused(sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)
    await dispatch_it(sessionmaker, p)
    leaked = "sk-" + "a1B2" * 8

    async def leak():
        async with transaction(sessionmaker) as session:
            await ops.mark_unknown(session, p.attempt.attempt_id, reason=f"ответ: {leaked}")

    err = await expect(ErrorCode.validation_error, leak())
    assert leaked not in str(err)
    assert (await dto_of(sessionmaker, p.operation.operation_id)).state is OperationState.dispatched


async def test_runtime_cannot_delete_operations_and_final_attempt_check_holds(sessionmaker, owner_sessionmaker, task_id):
    p = await prep(sessionmaker, task_id)
    with pytest.raises(DBAPIError):
        async with transaction(sessionmaker) as session:
            await session.execute(text("DELETE FROM external_operations"))
    with pytest.raises(DBAPIError):
        async with transaction(owner_sessionmaker) as session:  # финальная попытка без итога нарушает CHECK
            await session.execute(
                text("UPDATE operation_attempts SET state = 'final' WHERE attempt_id = :a"),
                {"a": p.attempt.attempt_id},
            )
