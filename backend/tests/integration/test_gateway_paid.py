"""Шлюз моделей на настоящем PostgreSQL (→ B32, B33): резерв до отправки, честный расчёт, известные и неизвестные
исходы, идемпотентность, отмена и СТОП. Источник — синтетический, сеть и реальные ключи не используются."""

import asyncio
import json
import uuid
from decimal import Decimal

import httpx
import pytest

from swarmdeck.core.db import transaction
from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.services import budget, leases, system
from swarmdeck.testing.gateway import (
    SOURCE_KEY,
    Upstream,
    auth_of,
    chat_body,
    completion,
    free_spec,
    paid_spec,
    snapshot,
    source_of,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

# 100 токенов входа и 20 выхода по тарифу 2 / 10 долларов за миллион
COST = Decimal("0.0004")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def make_gateway(sessionmaker):
    gateways: list[Gateway] = []

    def factory(upstream: Upstream, *specs, **kw) -> Gateway:
        gateway = Gateway(sessionmaker, StaticSources(source_of(*specs)), transport=upstream.transport(), **kw)
        gateways.append(gateway)
        return gateway

    yield factory
    for gateway in gateways:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid", "llm.free"))


async def call(gateway, run, body=None, *, key=None, caps=("llm.paid", "llm.free")):
    return await gateway.chat(
        auth=auth_of(run, *caps), run_token=run.run_token, raw_body=body or chat_body(),
        idempotency_key=key or uuid.uuid4(), correlation_id="corr-test",
    )


async def refused(gateway, run, code: ErrorCode, body=None, **kw) -> SwarmError:
    with pytest.raises(SwarmError) as caught:
        await call(gateway, run, body, **kw)
    assert caught.value.code is code, caught.value
    return caught.value


def only(rows):
    assert len(rows) == 1, rows
    return rows[0]


async def exposure(sessionmaker):
    async with transaction(sessionmaker) as session:
        from swarmdeck.wire.types import utc_now

        return await budget.get_budget_exposure(session, "paid_global", at=utc_now())


def nothing_was_recorded(state):
    assert not state["operations"] and not state["attempts"] and not state["reservations"] and not state["events"]


async def test_paid_call_reserves_before_the_request_leaves_and_settles_the_tariff_cost(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    seen_at_send = {}

    async def handler(request):
        state = await snapshot(owner_sessionmaker)  # что уже зафиксировано в базе к моменту отправки
        seen_at_send.update(
            operation=only(state["operations"]).state, attempt=only(state["attempts"]).state,
            reservation=only(state["reservations"]).state, bound=only(state["reservations"]).upper_bound_usd,
        )
        return httpx.Response(200, json=completion(100, 20))

    upstream = Upstream(handler)
    gateway = make_gateway(upstream, paid_spec())
    result = await call(gateway, run, chat_body(temperature=0.3))

    assert seen_at_send["operation"] == "dispatched" and seen_at_send["attempt"] == "dispatched"
    assert seen_at_send["reservation"] == "dispatched" and Decimal("0") < seen_at_send["bound"] < Decimal("0.01")
    assert isinstance(result, JsonResult) and result.status == 200
    assert json.loads(result.body)["choices"][0]["message"]["content"] == "ответ"
    assert {"X-Swarm-Operation-Id", "X-Swarm-Attempt-Id", "X-Correlation-Id"} <= set(result.headers)

    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation, event = (only(state[k]) for k in ("operations", "attempts", "reservations", "events"))
    assert (operation.state, attempt.state, attempt.outcome, attempt.sent) == ("succeeded", "final", "success", "yes")
    assert (reservation.state, reservation.actual_cost_usd) == ("settled", COST)
    assert (event.cost_usd, event.cost_basis, event.tokens_in, event.tokens_out, event.paid) == (COST, "tariff_calculated", 100, 20, True)
    assert event.meta["reported_model"] == "up-paid-m" and event.meta["reported_model_trust"] == "provider_reported"
    assert event.meta["transport_protocol"] == "openai_chat"
    assert (event.source_id, event.source_revision, event.price_revision) == (uuid.UUID(int=0x50), 3, 5)
    after = await exposure(sessionmaker)
    assert (after.known_cost_usd, after.unsettled_bounds_usd, after.held_bounds_usd) == (COST, 0, 0)
    assert gateway.registry.pending_refs() == []


async def test_only_the_source_key_leaves_and_the_body_is_rebuilt_for_the_source(make_gateway, run):
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec(upstream_model="vendor/real-model"))
    await call(gateway, run, chat_body(max_completion_tokens=77, temperature=0.1))

    request = only(upstream.requests)
    assert request.url == "https://models.invalid/v1/chat/completions" and request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {SOURCE_KEY}"
    everything = repr(dict(request.headers)) + request.content.decode()
    assert run.run_token not in everything and "corr-test" not in everything
    body = upstream.last_json()
    assert body["model"] == "vendor/real-model" and body["max_tokens"] == 77 and "max_completion_tokens" not in body
    assert body["temperature"] == 0.1 and body["stream"] is False
    assert request.headers["accept-encoding"] == "identity"


async def test_a_confirmed_free_model_is_not_reserved_and_costs_zero(make_gateway, run, owner_sessionmaker):
    upstream = Upstream(lambda request: httpx.Response(200, json=completion(10, 5, model="up-free-m")))
    gateway = make_gateway(upstream, free_spec())
    await call(gateway, run, chat_body("free-m"), caps=("llm.free",))

    state = await snapshot(owner_sessionmaker)
    assert not state["reservations"]
    assert only(state["operations"]).state == "succeeded"
    event = only(state["events"])
    assert (event.cost_usd, event.cost_basis, event.paid, event.tokens_in) == (0, "free_confirmed", False, 10)


async def test_capabilities_and_routes_are_checked_before_anything_is_recorded(make_gateway, run, owner_sessionmaker):
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec(), free_spec())
    await refused(gateway, run, ErrorCode.forbidden, chat_body("paid-m"), caps=("llm.free",))
    await refused(gateway, run, ErrorCode.forbidden, chat_body("free-m"), caps=())
    await refused(gateway, run, ErrorCode.forbidden, chat_body("paid-m"), caps=("task.control",))
    await refused(gateway, run, ErrorCode.not_found, chat_body("missing-model"))
    await refused(gateway, run, ErrorCode.unsupported_feature, chat_body("paid-m", functions=[]))
    await refused(gateway, run, ErrorCode.unsupported_feature, chat_body("paid-m", max_tokens=5000))
    await refused(gateway, run, ErrorCode.validation_error, b"{}")
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_free_models_are_available_with_the_paid_capability_too(make_gateway, run):
    gateway = make_gateway(Upstream(), free_spec())
    assert (await call(gateway, run, chat_body("free-m"), caps=("llm.paid",))).status == 200


@pytest.mark.parametrize(
    "spec",
    [paid_spec(input_usd_per_mtok=None), paid_spec(output_usd_per_mtok=None), paid_spec(enforces_max_tokens=False),
     free_spec(free_confirmed=False, input_usd_per_mtok=None, output_usd_per_mtok=None)],
    ids=["no-input-price", "no-output-price", "unbounded-output", "unconfirmed-free-without-price"],
)
async def test_no_provable_price_means_no_row_and_no_request(make_gateway, run, owner_sessionmaker, spec):
    upstream = Upstream()
    gateway = make_gateway(upstream, spec)
    await refused(gateway, run, ErrorCode.budget_unknown, chat_body(spec.alias))
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_a_call_over_the_limit_is_refused_before_it_is_sent(make_gateway, run, sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        await budget.edit_budget_policy(
            session, "paid_global", limit_usd="0.0001", window_seconds=86400, enabled=True, configured=True
        )
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec())
    await refused(gateway, run, ErrorCode.budget_exceeded, chat_body(max_tokens=4000))
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def pause(sessionmaker):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест")


async def test_the_pause_stops_new_calls_at_fencing_before_any_request(make_gateway, run, sessionmaker, owner_sessionmaker):
    await pause(sessionmaker)
    upstream = Upstream()
    await refused(make_gateway(upstream, paid_spec()), run, ErrorCode.stale_run)
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_the_pause_also_stops_admission_itself_when_fencing_lets_a_call_through(
    make_gateway, run, sessionmaker, owner_sessionmaker, monkeypatch
):
    async def pass_through(session, **kw):
        return None

    monkeypatch.setattr(leases, "authenticate_run", pass_through)
    await pause(sessionmaker)
    upstream = Upstream()
    await refused(make_gateway(upstream, paid_spec()), run, ErrorCode.system_paused)
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_the_same_key_after_success_never_sends_again_and_other_arguments_are_a_conflict(
    make_gateway, run, owner_sessionmaker
):
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec())
    key = uuid.uuid4()
    await call(gateway, run, key=key)
    error = await refused(gateway, run, ErrorCode.state_conflict, key=key)
    assert error.operation_id is not None
    await refused(gateway, run, ErrorCode.idempotency_conflict, chat_body(content="другой запрос"), key=key)
    assert upstream.sent == 1
    state = await snapshot(owner_sessionmaker)
    assert len(state["operations"]) == 1 and len(state["reservations"]) == 1


@pytest.mark.parametrize(
    ("status", "headers", "code", "retry_ms"),
    [
        (429, {"retry-after": "7"}, ErrorCode.rate_limited, 7000),
        (429, {}, ErrorCode.rate_limited, 1000),
        (429, {"retry-after": "999999"}, ErrorCode.rate_limited, 3_600_000),
        (429, {"retry-after": "not-a-number"}, ErrorCode.rate_limited, 1000),
        (400, {}, ErrorCode.validation_error, None),
        (422, {}, ErrorCode.validation_error, None),
        (401, {}, ErrorCode.dependency_unavailable, None),
        (403, {}, ErrorCode.dependency_unavailable, None),
        (500, {}, ErrorCode.dependency_unavailable, None),
        (503, {}, ErrorCode.dependency_unavailable, None),
        (302, {"location": "https://elsewhere.invalid/"}, ErrorCode.dependency_unavailable, None),
    ],
)
async def test_a_source_error_is_a_known_failure_that_keeps_the_money_uncertain_and_never_echoes_the_source(
    make_gateway, run, sessionmaker, owner_sessionmaker, status, headers, code, retry_ms
):
    marker = "PROVIDER-SECRET-DETAIL"
    upstream = Upstream(lambda request: httpx.Response(status, headers=headers, json={"error": {"message": marker}}))
    gateway = make_gateway(upstream, paid_spec())
    error = await refused(gateway, run, code)

    assert upstream.sent == 1  # перенаправление не выполняется
    assert error.retry_after_ms == retry_ms
    assert marker not in repr(error) and "models.invalid" not in repr(error) and error.operation_id
    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation, event = (only(state[k]) for k in ("operations", "attempts", "reservations", "events"))
    assert (operation.state, attempt.outcome, attempt.sent) == ("failed", "error", "yes")
    assert reservation.state == "uncertain"  # отказ не доказывает, что денег не взяли
    assert (event.cost_usd, event.cost_basis, event.outcome) == (None, "unknown", "error")
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd
    assert gateway.registry.pending_refs() == []


async def test_a_huge_error_body_from_the_source_does_not_break_the_accounting(make_gateway, run, owner_sessionmaker):
    upstream = Upstream(lambda request: httpx.Response(500, content=b"x" * 300_000))
    await refused(make_gateway(upstream, paid_spec()), run, ErrorCode.dependency_unavailable)
    assert only((await snapshot(owner_sessionmaker))["operations"]).state == "failed"


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("нет связи"), httpx.ReadTimeout("тишина"), httpx.RemoteProtocolError("обрыв")],
    ids=["connect", "read-timeout", "protocol"],
)
async def test_a_transport_failure_is_unknown_and_holds_the_full_bound_and_a_retry_is_not_sent(
    make_gateway, run, sessionmaker, owner_sessionmaker, failure
):
    def boom(request):
        raise failure

    upstream = Upstream(boom)
    gateway = make_gateway(upstream, paid_spec())
    key = uuid.uuid4()
    error = await refused(gateway, run, ErrorCode.dependency_unavailable, key=key)
    assert error.operation_id

    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation, event = (only(state[k]) for k in ("operations", "attempts", "reservations", "events"))
    assert (operation.state, attempt.sent) == ("unknown", "unknown") and reservation.state == "uncertain"
    assert (event.outcome, event.cost_usd, event.cost_basis) == ("unknown", None, "unknown")
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd > 0

    await refused(gateway, run, ErrorCode.operation_unknown, key=key)  # слепой повтор платного вызова запрещён
    assert upstream.sent == 1


async def test_an_oversized_or_non_json_success_body_is_unknown_not_success(make_gateway, run, owner_sessionmaker):
    big = Upstream(lambda request: httpx.Response(200, json={"pad": "x" * 5000, **completion(1, 1)}))
    await refused(make_gateway(big, paid_spec(), max_response_bytes=1000), run, ErrorCode.payload_too_large)
    html = Upstream(lambda request: httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>ok</html>"))
    await refused(make_gateway(html, paid_spec()), run, ErrorCode.dependency_unavailable)
    state = await snapshot(owner_sessionmaker)
    assert [o.state for o in state["operations"]] == ["unknown", "unknown"]
    assert [r.state for r in state["reservations"]] == ["uncertain", "uncertain"]


async def test_success_without_usage_has_unknown_cost_and_keeps_the_bound(make_gateway, run, sessionmaker, owner_sessionmaker):
    upstream = Upstream(lambda request: httpx.Response(200, json=completion(None, None)))
    result = await call(make_gateway(upstream, paid_spec()), run)
    assert result.status == 200
    state = await snapshot(owner_sessionmaker)
    event, reservation = only(state["events"]), only(state["reservations"])
    assert (event.cost_usd, event.cost_basis, event.tokens_in) == (None, "unknown", None)
    assert only(state["operations"]).state == "succeeded"
    assert reservation.state == "uncertain" and reservation.actual_cost_usd is None
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd


@pytest.mark.parametrize("absurd", [10**16, 10**9, 100_000_001])
async def test_an_absurd_token_counter_is_not_trusted_the_call_is_answered_and_the_bound_stays(
    make_gateway, run, sessionmaker, owner_sessionmaker, absurd
):
    """Источник прислал счётчик, невозможный для одного запроса: он не принимается за число (раньше ломал расчёт на границе контракта и
    оставлял операцию неоконченной); стоимость неизвестна, резерв остаётся границей, в учёте — пометка."""
    upstream = Upstream(lambda request: httpx.Response(200, json=completion(absurd, 20)))
    result = await call(make_gateway(upstream, paid_spec()), run)
    assert result.status == 200
    state = await snapshot(owner_sessionmaker)
    event, reservation = only(state["events"]), only(state["reservations"])
    assert (event.cost_usd, event.cost_basis, event.tokens_in) == (None, "unknown", None)
    assert only(state["operations"]).state == "succeeded"
    assert reservation.state == "uncertain" and reservation.actual_cost_usd is None
    assert "usage_out_of_range" in json.dumps(event.meta)


async def test_a_plausible_large_counter_is_still_accounted_in_full(make_gateway, run, owner_sessionmaker):
    upstream = Upstream(lambda request: httpx.Response(200, json=completion(100_000_000, 0)))
    await call(make_gateway(upstream, paid_spec()), run)
    event = only((await snapshot(owner_sessionmaker))["events"])
    assert event.tokens_in == 100_000_000 and event.cost_usd == Decimal("200")  # 100 млн * 2$/млн


async def test_usage_above_the_reserved_bound_is_accounted_in_full_not_clamped(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    upstream = Upstream(lambda request: httpx.Response(200, json=completion(10_000_000, 1_000_000)))
    await call(make_gateway(upstream, paid_spec()), run)
    state = await snapshot(owner_sessionmaker)
    reservation, event = only(state["reservations"]), only(state["events"])
    assert event.cost_usd == Decimal("30")  # 10 млн * 2$/млн + 1 млн * 10$/млн
    assert reservation.upper_bound_usd < Decimal("0.01")
    assert reservation.actual_cost_usd == Decimal("30")
    assert (await exposure(sessionmaker)).known_cost_usd == Decimal("30")


async def test_losing_the_run_between_admission_and_dispatch_releases_the_reservation_as_unsent(
    make_gateway, run, monkeypatch, owner_sessionmaker, sessionmaker
):
    real = leases.authenticate_run
    calls = {"n": 0}

    async def flaky(session, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # второй раз — перед dispatch
            raise SwarmError(ErrorCode.stale_run)
        return await real(session, **kw)

    monkeypatch.setattr(leases, "authenticate_run", flaky)
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec())
    await refused(gateway, run, ErrorCode.stale_run)

    assert upstream.sent == 0 and calls["n"] == 2
    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation = (only(state[k]) for k in ("operations", "attempts", "reservations"))
    assert (operation.state, attempt.outcome, attempt.sent, reservation.state) == ("failed", "error", "no", "released")
    assert (await exposure(sessionmaker)).total_usd == 0
    assert gateway.registry.pending_refs() == []


async def test_a_revoked_run_cannot_start_a_call(make_gateway, run, sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, run.run_id)
    upstream = Upstream()
    with pytest.raises(SwarmError) as caught:
        await call(make_gateway(upstream, paid_spec()), run)
    assert caught.value.code in (ErrorCode.stale_run, ErrorCode.unauthenticated)
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_a_token_of_another_run_cannot_spend_through_this_run(make_gateway, run, sessionmaker, owner_sessionmaker):
    other = await start_run(
        sessionmaker, capabilities=("llm.paid",), prepare_dispatch=False, holder_id=run.holder_id
    )
    upstream = Upstream()
    gateway = make_gateway(upstream, paid_spec())
    with pytest.raises(SwarmError) as caught:
        await gateway.chat(
            auth=auth_of(run, "llm.paid"), run_token=other.run_token, raw_body=chat_body(),
            idempotency_key=uuid.uuid4(), correlation_id="c",
        )
    assert caught.value.code in (ErrorCode.stale_run, ErrorCode.unauthenticated)
    assert upstream.sent == 0
    nothing_was_recorded(await snapshot(owner_sessionmaker))


async def test_the_loser_of_a_same_key_race_cannot_release_or_unregister_the_winners_call(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    gate = asyncio.Event()

    async def slow(request):
        await gate.wait()
        return httpx.Response(200, json=completion(100, 20))

    upstream = Upstream(slow)
    gateway = make_gateway(upstream, paid_spec())
    barrier = asyncio.Barrier(2)
    original = gateway._in_txn

    async def both_admitted_before_either_dispatches(work):
        if work.__name__ == "dispatch":
            await barrier.wait()
        return await original(work)

    gateway._in_txn = both_admitted_before_either_dispatches
    key = uuid.uuid4()
    first = asyncio.create_task(call(gateway, run, key=key))
    second = asyncio.create_task(call(gateway, run, key=key))
    done, waiting = await asyncio.wait({first, second}, return_when=asyncio.FIRST_COMPLETED)

    loser_error = only(list(done)).exception()  # победитель ждёт источник, быстро завершиться может только проигравший
    assert isinstance(loser_error, SwarmError) and loser_error.code in (ErrorCode.stale_revision, ErrorCode.state_conflict)
    state = await snapshot(owner_sessionmaker)
    assert (only(state["operations"]).state, only(state["reservations"]).state) == ("dispatched", "dispatched")
    assert len(gateway.registry.active) == 1 and len(gateway.registry.pending_refs()) == 1  # вызов победителя на месте

    gate.set()
    assert isinstance(await only(list(waiting)), JsonResult)
    assert upstream.sent == 1
    state = await snapshot(owner_sessionmaker)
    operation, reservation = only(state["operations"]), only(state["reservations"])
    assert (operation.state, reservation.state, reservation.actual_cost_usd) == ("succeeded", "settled", COST)
    assert gateway.registry.pending_refs() == []


async def test_cancelling_while_waiting_for_the_source_settles_the_call_as_unknown_cancelled(
    make_gateway, run, sessionmaker, owner_sessionmaker
):
    arrived = asyncio.Event()

    async def hang(request):
        arrived.set()
        await asyncio.sleep(3600)

    upstream = Upstream(hang)
    gateway = make_gateway(upstream, paid_spec())
    task = asyncio.create_task(call(gateway, run))
    await asyncio.wait_for(arrived.wait(), 10)
    assert len(gateway.registry.pending_refs()) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await gateway.registry.wait_idle(10)

    state = await snapshot(owner_sessionmaker)
    operation, reservation, event = (only(state[k]) for k in ("operations", "reservations", "events"))
    assert operation.state == "unknown" and reservation.state == "uncertain"
    assert (event.outcome, event.cost_usd) == ("cancelled", None)
    assert gateway.registry.pending_refs() == []
    assert (await exposure(sessionmaker)).unsettled_bounds_usd == reservation.upper_bound_usd


async def test_stop_closes_a_call_waiting_for_the_source_and_reports_nothing_pending(
    make_gateway, run, owner_sessionmaker
):
    arrived = asyncio.Event()

    async def hang(request):
        arrived.set()
        await asyncio.sleep(3600)

    gateway = make_gateway(Upstream(hang), paid_spec())
    task = asyncio.create_task(call(gateway, run))
    await asyncio.wait_for(arrived.wait(), 10)

    pending = await gateway.stop_calls()
    assert pending == []
    with pytest.raises(SwarmError) as caught:
        await task
    assert caught.value.code is ErrorCode.system_paused and caught.value.operation_id
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "unknown" and only(state["reservations"]).state == "uncertain"
    assert only(state["events"]).outcome == "cancelled"


async def test_a_failed_settlement_stays_visible_as_pending_for_the_stop_barrier(make_gateway, run, monkeypatch):
    from swarmdeck.services import paid_calls

    async def broken(*args, **kw):
        raise SwarmError(ErrorCode.dependency_unavailable)

    monkeypatch.setattr(paid_calls, "settle_success", broken)
    gateway = make_gateway(Upstream(), paid_spec())
    with pytest.raises(SwarmError):
        await call(gateway, run)
    refs = await gateway.stop_calls()
    assert len(refs) == 1  # деньги потрачены, а расчёта нет: СТОП обязан об этом знать
