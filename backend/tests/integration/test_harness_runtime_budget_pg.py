"""B1 деньги на настоящем PostgreSQL: серверный runtime платит только через шлюз (резерв → dispatch → usage/reconcile).

Источник модели — детерминированный СИНТЕТИЧЕСКИЙ endpoint (httpx.MockTransport): это не прогон настоящей модели и не JEV.
Тарифы (2/10 USD за млн токенов), лимиты и счётчики — тестовая политика, не данные владельца.
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.usage import UsageEventRow
from swarmdeck.services import budget, harness_runtime
from swarmdeck.testing.gateway import paid_spec
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import utc_now
from tests.integration.test_harness_runtime_pg import (  # noqa: F401 — фикстуры и помощники того же стенда
    SCRIPT,
    Model,
    _recorded,
    act,
    done,
    new_task,
    owner_sessions,
    runs_of,
    settle,
    start_one,
    store,
    task_row,
)
from tests.integration.test_harness_runtime_pg import (
    app_client as app_client,
)
from tests.integration.test_harness_runtime_pg import (
    chat_id as chat_id,
)
from tests.integration.test_harness_runtime_pg import (
    make_stack as make_stack,
)
from tests.integration.test_harness_runtime_pg import (
    node_id as node_id,
)
from tests.integration.test_harness_runtime_pg import (
    ready as ready,
)

pytestmark = pytest.mark.pg
COST = Decimal("0.0004")  # 100 токенов входа и 20 выхода по тарифу 2 / 10 USD за миллион


async def policy(sessionmaker, limit="5"):
    async with transaction(sessionmaker) as session:
        await budget.edit_budget_policy(session, "paid_global", limit_usd=limit, window_seconds=86400, enabled=True, configured=True)


async def exposure(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await budget.get_budget_exposure(session, "paid_global", at=utc_now())


async def rows(sessionmaker, model, order):
    async with transaction(sessionmaker) as session:
        return list((await session.scalars(select(model).order_by(order))).all())


async def set_owner_limit(owner_sessionmaker, value):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE roy_settings SET budget_limit_usd = :v WHERE singleton_id = 1"), {"v": value})


async def test_paid_run_reserves_before_send_settles_the_tariff_and_attributes_to_the_run(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker)
    stack = await make_stack(SCRIPT, paid_spec())
    seen = []
    original = stack.model.__call__

    async def watching(request):
        async with transaction(owner_sessionmaker) as session:
            held = (await session.scalars(select(BudgetReservation.state).order_by(BudgetReservation.created_at))).all()
            seen.append(list(held))
        return await original(request)

    stack.upstream.handler = watching
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    await settle(stack.worker, done(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    assert task.state == "done" and "llm.paid" in (await runs_of(sessionmaker, task_id))[0].capabilities
    assert [s[-1] for s in seen] == ["dispatched"] * 3 and [len(s) for s in seen] == [1, 2, 3]  # резерв закоммичен ДО отправки
    (run,) = await runs_of(sessionmaker, task_id)
    events = await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at)
    assert len(events) == 3 == stack.upstream.sent  # ровно один учёт на вызов, без дубля
    for event in events:
        assert (event.task_id, event.run_id, event.cost_usd, event.cost_basis) == (task_id, run.run_id, COST, "tariff_calculated")
        assert (event.tokens_in, event.tokens_out, event.paid, event.model) == (100, 20, True, "paid-m")
    after = await exposure(sessionmaker)
    assert (after.known_cost_usd, after.unsettled_bounds_usd, after.held_bounds_usd) == (COST * 3, 0, 0)
    reservations = await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at)
    assert [r.state for r in reservations] == ["settled"] * 3
    # локальный float харнесса в учёте не участвует: он не пишет ни стоимость, ни usage сам
    assert not hasattr(harness_runtime, "cost_usd")


async def test_unknown_price_route_makes_zero_model_calls_and_never_becomes_free(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker)
    stack = await make_stack(SCRIPT, paid_spec(input_usd_per_mtok=None))
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    await settle(stack.worker, done(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    assert task.state == "failed" and task.result_outcome == "failed"
    assert stack.upstream.sent == 0 and stack.model.entered == 0  # неизвестная цена: ни одного вызова
    assert await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at) == []
    assert await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at) == []
    assert (await exposure(sessionmaker)).known_cost_usd == 0
    # ни одного результата и ни одного файла результата: «пустой успех» не изображается
    (run,) = await runs_of(sessionmaker, task_id)
    assert run.status == "failed"


async def test_free_model_for_an_unimportant_task_is_recorded_as_confirmed_free_not_assumed_zero(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await settle(stack.worker, done(sessionmaker, task_id))
    events = await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at)
    assert len(events) == 3 and all(e.paid is False and e.cost_basis == "free_confirmed" and e.run_id for e in events)
    assert await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at) == []


async def test_missing_usage_is_unknown_cost_with_the_full_bound_held_not_zero(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker)
    stack = await make_stack(SCRIPT[:1] + [act("finish", summary="готово", partial=True)], paid_spec(), usage=None)
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    await settle(stack.worker, done(sessionmaker, task_id))
    events = await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at)
    assert events and all(e.cost_usd is None and e.cost_basis == "unknown" and e.tokens_in is None for e in events)
    after = await exposure(sessionmaker)
    assert after.known_cost_usd == 0 and after.unsettled_bounds_usd > 0  # неизвестная стоимость держит ПОЛНУЮ границу
    async with transaction(owner_sessionmaker) as session:
        evidence = (await session.execute(text("SELECT evidence FROM harness_results"))).scalar_one()
    assert evidence["unknown_usage_calls"] == evidence["model_calls"] >= 1


async def test_owner_limit_comes_from_roy_settings_and_stops_the_next_call(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, owner_sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker, "1000")  # общая квота шире лимита владельца: останавливает именно roy_settings
    await set_owner_limit(owner_sessionmaker, Decimal("5"))  # тестовая политика; колонка NUMERIC(12,2)
    stack = await make_stack(SCRIPT, paid_spec(), usage=(5_000_000, 0))  # один вызов стоит 10 USD по тарифу 2 USD/млн
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    await settle(stack.worker, done(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    assert task.state == "failed" and task.result_outcome == "failed"
    assert stack.upstream.sent == 1  # первый вызов был допущен, второй остановил общий лимит владельца
    events = await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at)
    assert len(events) == 1 and events[0].cost_usd == Decimal("10")
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:
            await harness_runtime.owner_budget_gate(session, uuid.uuid4())
        assert caught.value.code is ErrorCode.budget_exceeded
    await set_owner_limit(owner_sessionmaker, Decimal("100"))
    async with transaction(sessionmaker) as session:
        await harness_runtime.owner_budget_gate(session, uuid.uuid4())  # значение читается из настроек, а не вшито


async def test_concurrent_runs_cannot_both_reserve_past_the_shared_paid_limit(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    # The fixed component alone makes two reservations exceed the cap. Do not infer this boundary from
    # provider output defaults: removing the harness max_tokens field changes the independently priced part.
    limit = Decimal("0.12")
    await policy(sessionmaker, limit)
    stack = await make_stack(SCRIPT * 2, paid_spec(fixed_fee_usd=Decimal("0.061")))
    stack.model.gate = asyncio.Event()
    denials = []
    original_chat = stack.gateway.chat

    async def record_denials(**kwargs):
        try:
            return await original_chat(**kwargs)
        except SwarmError as exc:
            denials.append((kwargs["auth"].task_id, exc.code))
            raise

    stack.gateway.chat = record_denials
    first = await new_task(app_client, headers, node_id, chat_id, ref, important=True, goal="первая")
    second = await new_task(app_client, headers, node_id, chat_id, ref, important=True, goal="вторая")
    await stack.worker.tick()
    for _ in range(100):
        reservations = await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at)
        if stack.model.entered >= 1 and any(row.state == "dispatched" for row in reservations):
            break
        await asyncio.sleep(0.05)
    # Check the boundary actually used by this run before blaming reservation concurrency for an assertion failure.
    assert len(reservations) >= 1
    bound = reservations[0].upper_bound_usd
    assert bound < limit < bound * 2
    for _ in range(40):
        if any(t.state == "failed" for t in [await task_row(sessionmaker, first), await task_row(sessionmaker, second)]):
            break
        await stack.worker.tick()
        await asyncio.sleep(0.1)
    tasks = [await task_row(sessionmaker, first), await task_row(sessionmaker, second)]
    attempts = await rows(sessionmaker, OperationAttempt, OperationAttempt.started_at)
    operations = await rows(sessionmaker, ExternalOperation, ExternalOperation.prepared_at)
    reservations = await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at)
    evidence = {
        "tasks": [(task.id, task.state, task.result_outcome) for task in tasks],
        "denials": denials,
        "attempts": [(attempt.attempt_id, attempt.state) for attempt in attempts],
        "reservations": [(row.attempt_id, row.state, row.upper_bound_usd) for row in reservations],
        "entered": stack.model.entered,
    }
    try:
        failed = [task for task in tasks if task.state == "failed"]
        running = [task for task in tasks if task.state == "running"]
        assert len(failed) == len(running) == 1, evidence
        assert failed[0].result_outcome == "failed" and running[0].result_outcome is None
        assert denials == [(failed[0].id, ErrorCode.budget_exceeded)], evidence
        # The denied gateway transaction rolls back its new operation and attempt. The one genuine attempt belongs
        # to the admitted task, is dispatched, and is the only model entry; no second reservation can exist.
        assert len(operations) == len(attempts) == len(reservations) == 1, evidence
        assert operations[0].task_id == running[0].id
        assert attempts[0].state == "dispatched" and reservations[0].state == "dispatched"
        assert attempts[0].attempt_id == reservations[0].attempt_id
        assert stack.model.entered == stack.upstream.sent == 1, evidence
    finally:
        stack.model.gate.set()


async def test_the_original_limit_allows_a_healthy_non_concurrent_paid_call(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker, "0.06")
    stack = await make_stack([act("finish", summary="готово")], paid_spec())
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    await settle(stack.worker, done(sessionmaker, task_id))
    task = await task_row(sessionmaker, task_id)
    attempts = await rows(sessionmaker, OperationAttempt, OperationAttempt.started_at)
    reservations = await rows(sessionmaker, BudgetReservation, BudgetReservation.created_at)
    assert (task.state, task.result_outcome) == ("done", "completed")
    assert len(attempts) == len(reservations) == 1
    assert attempts[0].state == "final" and reservations[0].state == "settled"
    assert stack.model.entered == stack.upstream.sent == 1


async def test_the_same_logical_model_call_is_never_sent_twice(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    await policy(sessionmaker)
    stack = await make_stack(SCRIPT, paid_spec())
    task_id = await new_task(app_client, headers, node_id, chat_id, ref, important=True)
    started, candidate = await start_one(stack, task_id)
    async with transaction(sessionmaker) as session:
        prepared = await harness_runtime.prepare(session, uuid.UUID(started.run_id))
    from swarmdeck.api.auth import AuthContext
    from swarmdeck.services.commands import PrincipalKind

    run_id = uuid.UUID(started.run_id)
    auth = AuthContext(principal_id=run_id, principal_kind=PrincipalKind.run, task_id=task_id, run_id=run_id,
                       run_epoch=prepared.binding.run_epoch, capability_refs=tuple(prepared.bootstrap.capabilities))
    stack.model.replies = [act("finish", summary="x")]
    # одна попытка до первого heartbeat невозможна: поднимаем run штатно
    from swarmdeck.services import leases

    async with transaction(sessionmaker) as session:
        await leases.heartbeat(session, started.run_token)
    reply = await stack.harness._call_model(prepared, started.run_token, auth, [{"role": "user", "content": "привет"}], 1)
    assert reply.input_tokens == 100 and stack.upstream.sent == 1
    with pytest.raises(SwarmError) as caught:  # повтор того же logical key (рестарт, дубль потока) — не вторая отправка
        await stack.harness._call_model(prepared, started.run_token, auth, [{"role": "user", "content": "привет"}], 1)
    assert caught.value.code in (ErrorCode.operation_unknown, ErrorCode.state_conflict, ErrorCode.idempotency_conflict)
    assert stack.upstream.sent == 1
    assert len(await rows(sessionmaker, ExternalOperation, ExternalOperation.prepared_at)) == 1
    assert len(await rows(sessionmaker, OperationAttempt, OperationAttempt.started_at)) == 1
    assert len(await rows(sessionmaker, UsageEventRow, UsageEventRow.observed_at)) == 1
