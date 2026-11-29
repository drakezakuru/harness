"""Платный вызов от допуска до расчёта на настоящем PostgreSQL (→ B32, B33): допуск, dispatch, расчёт,
неизвестный исход, неотправка, гонки и порядок блокировок. События — настоящие (outbox/лента), не заглушка."""

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.services import budget, operations, paid_calls, system, usage
from swarmdeck.testing.factories import digest, make_task
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import utc_now

pytestmark = pytest.mark.pg

LLM = OperationKind.llm


@pytest.fixture
async def task_id(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await make_task(await session.connection())


async def admit(sessionmaker, task_id, *, bound="0.75", key=None, safety=OperationSafety.read_only, **kw):
    async with transaction(sessionmaker) as session:
        return await paid_calls.admit(
            session, kind=LLM, logical_action_key=key or f"llm:{uuid.uuid4()}", arguments_hash=digest("a"),
            upper_bound_usd=bound, source_revision=1, price_revision=2, task_id=task_id, safety=safety, **kw,
        )


async def dispatch(sessionmaker, adm, **kw):
    async with transaction(sessionmaker) as session:
        return await paid_calls.dispatch(session, adm.attempt.attempt_id, expected_revision=adm.operation.revision, **kw)


def draft(adm, outcome, sent, cost=None, **kw):
    return paid_calls.usage_draft(
        operation_id=adm.operation.operation_id, service="synthetic-provider", model="m", outcome=outcome,
        sent=sent, cost_usd=cost, tokens_in=10 if cost else None, tokens_out=5 if cost else None, **kw,
    )


async def exposure(sessionmaker, *, hours=0):
    async with transaction(sessionmaker) as session:
        at = utc_now() + timedelta(hours=hours)
        return await budget.get_budget_exposure(session, "paid_global", at=at)


async def reservation_state(owner_sessionmaker, adm):
    async with transaction(owner_sessionmaker) as session:
        row = (await session.execute(select(BudgetReservation).where(BudgetReservation.attempt_id == adm.attempt.attempt_id))).scalar_one()
        return row.state, row.actual_cost_usd


async def count(owner_sessionmaker, model) -> int:
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def expect(code: ErrorCode, coro) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await coro
    assert caught.value.code is code, caught.value
    return caught.value


async def settle_ok(sessionmaker, adm, cost="0.60", key=None, usage_draft=None):
    async with transaction(sessionmaker) as session:
        return await paid_calls.settle_success(
            session, adm.attempt.attempt_id, usage=usage_draft or draft(adm, "success", "yes", cost),
            event_key=key or f"final:{adm.attempt.attempt_id}", evidence_id=uuid.uuid4(),
        )


async def test_happy_path_reserves_before_sending_and_settles_the_actual_cost(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    assert adm.created and adm.reservation.state.value == "held" and adm.reservation.upper_bound_usd == "0.75"
    assert adm.attempt.reservation_id is not None and (adm.attempt.source_revision, adm.attempt.price_revision) == (1, 2)
    held = await exposure(sessionmaker)
    assert (held.known_cost_usd, held.unsettled_bounds_usd, held.held_bounds_usd) == (0, 0, Decimal("0.75"))

    sent = await dispatch(sessionmaker, adm)
    assert sent.operation.state == "dispatched" and sent.attempt.sent == "unknown"
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "dispatched"
    during = await exposure(sessionmaker)
    assert (during.unsettled_bounds_usd, during.held_bounds_usd) == (Decimal("0.75"), 0)

    settled = await settle_ok(sessionmaker, adm)
    assert settled.changed and settled.operation.state == "succeeded"
    assert settled.event.cost_usd == "0.6" and settled.event.sent.value == "yes"
    assert await reservation_state(owner_sessionmaker, adm) == ("settled", Decimal("0.6"))
    after = await exposure(sessionmaker)
    assert (after.known_cost_usd, after.unsettled_bounds_usd, after.held_bounds_usd) == (Decimal("0.6"), 0, 0)

    async with transaction(owner_sessionmaker) as session:
        kinds = {t for (t,) in (await session.execute(text("SELECT type FROM outbox_events"))).all()}
    # наружу идёт реестр C08: операция — operation.changed, платная попытка (резерв, расчёт) — usage.changed
    assert {"operation.changed", "usage.changed"} <= kinds and not {k for k in kinds if k.startswith("budget.")}


async def test_unknown_price_or_missing_bound_leaves_no_rows_at_all(sessionmaker, owner_sessionmaker, task_id):
    for kw in ({"bound": None}, {"bound": "0.5", "price_known": False}):
        await expect(ErrorCode.budget_unknown, admit(sessionmaker, task_id, **kw))
    for model in (ExternalOperation, OperationAttempt, BudgetReservation):
        assert await count(owner_sessionmaker, model) == 0


async def test_exceeding_the_limit_is_refused_and_concurrent_admissions_get_one_grant(sessionmaker, owner_sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        await budget.edit_budget_policy(session, "paid_global", limit_usd="1", window_seconds=86400, enabled=True, configured=True)
    results = await asyncio.gather(*[admit(sessionmaker, task_id, bound="0.75") for _ in range(4)], return_exceptions=True)
    granted = [r for r in results if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, SwarmError)]
    assert len(granted) == 1 and len(refused) == 3 and all(e.code is ErrorCode.budget_exceeded for e in refused)
    assert await count(owner_sessionmaker, BudgetReservation) == 1 and await count(owner_sessionmaker, ExternalOperation) == 1


async def test_pause_blocks_new_admission_and_dispatch_but_never_releases_the_reservation(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест")
    await expect(ErrorCode.system_paused, dispatch(sessionmaker, adm))
    await expect(ErrorCode.system_paused, admit(sessionmaker, task_id))
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "held"
    assert (await exposure(sessionmaker)).held_bounds_usd == Decimal("0.75")
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.resume_system(session, expected_revision=control.revision)
    assert (await dispatch(sessionmaker, adm)).operation.state == "dispatched"


async def test_repeating_the_same_logical_call_does_not_reserve_twice(sessionmaker, owner_sessionmaker, task_id):
    first = await admit(sessionmaker, task_id, key="llm:same")
    again = await admit(sessionmaker, task_id, key="llm:same")
    assert first.created and not again.created
    assert again.operation.operation_id == first.operation.operation_id
    assert await count(owner_sessionmaker, BudgetReservation) == 1
    await dispatch(sessionmaker, first)
    past = await admit(sessionmaker, task_id, key="llm:same")  # уже отправлено: нового допуска нет
    assert not past.created and past.reservation is None
    assert await count(owner_sessionmaker, BudgetReservation) == 1


async def test_crash_after_dispatch_holds_the_full_bound_until_reconciled(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    await dispatch(sessionmaker, adm)
    async with transaction(sessionmaker) as session:
        unknown = await paid_calls.settle_unknown(
            session, adm.attempt.attempt_id, reason="обрыв соединения после отправки",
            usage=draft(adm, "unknown", "unknown"), event_key=f"final:{adm.attempt.attempt_id}",
        )
    assert unknown.operation.state == "unknown" and unknown.event.cost_usd is None
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "uncertain"
    for hours in (0, 25, 24 * 30):  # время границу не снимает
        assert (await exposure(sessionmaker, hours=hours)).unsettled_bounds_usd == Decimal("0.75")

    async def abandon():
        async with transaction(sessionmaker) as session:
            await paid_calls.abandon_unsent(
                session, adm.attempt.attempt_id, evidence_id=uuid.uuid4(),
                usage=draft(adm, "error", "no"), event_key="abandon",
            )

    await expect(ErrorCode.state_conflict, abandon())
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "uncertain"

    async with transaction(sessionmaker) as session:
        reconciled = await paid_calls.reconcile_unknown(
            session, adm.operation.operation_id, outcome=OperationState.succeeded, evidence_id=uuid.uuid4(),
            usage=draft(adm, "success", "yes", "0.30"), event_key=f"adjust:{adm.attempt.attempt_id}",
        )
    assert reconciled.operation.state == "succeeded" and reconciled.event.cost_usd == "0.3"
    assert await reservation_state(owner_sessionmaker, adm) == ("settled", Decimal("0.3"))
    now = await exposure(sessionmaker)
    assert (now.known_cost_usd, now.unsettled_bounds_usd) == (Decimal("0.3"), 0)
    assert (await exposure(sessionmaker, hours=25)).total_usd == 0  # урегулированный расход честно уходит из окна


async def test_nonrepeatable_unknown_cannot_be_retried_but_readonly_gets_a_fresh_reservation(sessionmaker, owner_sessionmaker, task_id):
    async def crash(safety):
        adm = await admit(sessionmaker, task_id, safety=safety)
        await dispatch(sessionmaker, adm)
        async with transaction(sessionmaker) as session:
            await paid_calls.settle_unknown(
                session, adm.attempt.attempt_id, reason="таймаут", usage=draft(adm, "unknown", "unknown"),
                event_key=f"final:{adm.attempt.attempt_id}",
            )
        async with transaction(sessionmaker) as session:
            return await operations.get_operation(session, adm.operation.operation_id)

    async def retry(view, **kw):
        async with transaction(sessionmaker) as session:
            return await paid_calls.admit_retry(
                session, uuid.UUID(view.operation_id), expected_revision=int(view.revision),
                upper_bound_usd="0.5", source_revision=1, price_revision=2, **kw,
            )

    await expect(ErrorCode.operation_unknown, retry(await crash(OperationSafety.nonrepeatable)))
    retried = await retry(await crash(OperationSafety.read_only))
    assert retried.attempt.attempt_no == 2 and retried.reservation.state.value == "held"
    assert retried.reservation.attempt_id == str(retried.attempt.attempt_id)
    total = await exposure(sessionmaker)  # две неизвестные границы по 0.75 + новая 0.5
    assert total.unsettled_bounds_usd == Decimal("1.5") and total.held_bounds_usd == Decimal("0.5")


async def test_a_reservation_is_released_only_with_proof_that_nothing_was_sent(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)

    async def by_ledger():  # учёт «sent=no» без закрытой операции с доказательством
        async with transaction(sessionmaker) as session:
            await usage.record_attempt_final(
                session, adm.attempt.attempt_id, event_key="unproven", usage=draft(adm, "error", "no"),
            )

    await expect(ErrorCode.state_conflict, by_ledger())
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "held"

    async with transaction(sessionmaker) as session:
        gone = await paid_calls.abandon_unsent(
            session, adm.attempt.attempt_id, evidence_id=uuid.uuid4(), usage=draft(adm, "error", "no"),
            event_key=f"final:{adm.attempt.attempt_id}",
        )
    assert gone.operation.state == "failed" and gone.event.sent.value == "no"
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "released"
    assert (await exposure(sessionmaker)).total_usd == 0
    async with transaction(sessionmaker) as session:
        report = await usage.get_usage_report(session, range="all", bucket="day")
    assert report.totals.not_sent_count == 1 and report.totals.llm_requests == 0


async def test_dispatched_attempts_can_never_be_declared_unsent(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    await dispatch(sessionmaker, adm)

    async def claim_unsent():
        async with transaction(sessionmaker) as session:
            await usage.record_attempt_final(
                session, adm.attempt.attempt_id, event_key="liar", usage=draft(adm, "error", "no"),
            )

    await expect(ErrorCode.state_conflict, claim_unsent())
    assert (await reservation_state(owner_sessionmaker, adm))[0] == "dispatched"


async def test_usage_must_agree_with_the_outcome_of_the_operation(sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    await dispatch(sessionmaker, adm)
    async with transaction(sessionmaker) as session:
        await expect(
            ErrorCode.validation_error,
            paid_calls.settle_success(session, adm.attempt.attempt_id, usage=draft(adm, "unknown", "unknown"), event_key="k"),
        )
    async with transaction(sessionmaker) as session:
        await expect(
            ErrorCode.validation_error,
            paid_calls.abandon_unsent(session, adm.attempt.attempt_id, evidence_id=uuid.uuid4(), usage=draft(adm, "success", "yes", "0.1"), event_key="k"),
        )


async def test_two_finalizers_leave_one_ledger_entry_and_no_deadlock(sessionmaker, owner_sessionmaker, task_id):
    adm = await admit(sessionmaker, task_id)
    await dispatch(sessionmaker, adm)
    same = draft(adm, "success", "yes", "0.60")  # повтор финализатора несёт те же данные провайдера
    results = await asyncio.gather(
        *[settle_ok(sessionmaker, adm, key="final:same", usage_draft=same) for _ in range(4)], return_exceptions=True
    )
    assert not [r for r in results if isinstance(r, Exception)], results

    different = draft(adm, "success", "yes", "0.99")  # а другое содержимое под тем же ключом — конфликт, не молчаливая замена
    await expect(ErrorCode.idempotency_conflict, settle_ok(sessionmaker, adm, key="final:same", usage_draft=different))
    assert sum(r.changed for r in results) == 1 and len({r.event.event_id for r in results}) == 1
    async with transaction(owner_sessionmaker) as session:
        events = (await session.execute(text("SELECT count(*) FROM usage_events WHERE entry_kind = 'attempt_final'"))).scalar_one()
    assert events == 1 and (await reservation_state(owner_sessionmaker, adm)) == ("settled", Decimal("0.6"))


async def test_a_reaper_and_a_finalizer_racing_produce_exactly_one_outcome(sessionmaker, owner_sessionmaker, task_id):
    adms = []
    for _ in range(6):
        adm = await admit(sessionmaker, task_id)
        await dispatch(sessionmaker, adm)
        adms.append(adm)

    async def unknown(adm):
        async with transaction(sessionmaker) as session:
            return await paid_calls.settle_unknown(
                session, adm.attempt.attempt_id, reason="reaper", usage=draft(adm, "unknown", "unknown"),
                event_key=f"u:{adm.attempt.attempt_id}",
            )

    calls = [settle_ok(sessionmaker, a, key=f"s:{a.attempt.attempt_id}") for a in adms] + [unknown(a) for a in adms]
    results = await asyncio.gather(*calls, return_exceptions=True)
    deadlocks = [r for r in results if isinstance(r, DBAPIError)]
    assert not deadlocks, "взаимоблокировка: порядок блокировок нарушен"
    for e in results:
        assert not isinstance(e, Exception) or (isinstance(e, SwarmError) and e.code is ErrorCode.state_conflict), e
    async with transaction(owner_sessionmaker) as session:
        per_attempt = (await session.execute(text("SELECT attempt_id, count(*) FROM usage_events WHERE entry_kind = 'attempt_final' GROUP BY 1"))).all()
    assert len(per_attempt) == 6 and all(n == 1 for _, n in per_attempt)


async def test_full_lifecycles_in_parallel_keep_the_ledger_consistent(sessionmaker, owner_sessionmaker):
    async def lifecycle(i):
        async with transaction(sessionmaker) as session:
            tid = await make_task(await session.connection())
        adm = await admit(sessionmaker, tid, bound="1")
        await dispatch(sessionmaker, adm)
        return await settle_ok(sessionmaker, adm, cost=f"0.{i + 1}")

    results = await asyncio.gather(*[lifecycle(i) for i in range(6)], return_exceptions=True)
    assert not [r for r in results if isinstance(r, Exception)], results
    now = await exposure(sessionmaker)
    assert (now.known_cost_usd, now.unsettled_bounds_usd, now.held_bounds_usd) == (Decimal("2.1"), 0, 0)
    assert await count(owner_sessionmaker, BudgetReservation) == 6
