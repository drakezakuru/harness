"""Бюджет для владельца: обзор, лимиты, сверка неопределённых вызовов и снятие блокировки (сервис и HTTP)."""

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text
from test_gateway_paid import call, make_gateway, only, refused, run  # noqa: F401
from test_worker import Models, build

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import budget_admin, paid_calls
from swarmdeck.testing.gateway import Upstream, completion, paid_spec, snapshot
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=93)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def no_usage(request):
    return httpx.Response(200, json=completion(None, None))


def timeout(request):
    raise httpx.ReadTimeout("тишина")


async def overview(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await budget_admin.overview(session)


def scope(view, name="paid_global"):
    return next(s for s in view.scopes if s.policy.scope.value == name)


async def settle(sessionmaker, operation_id, cost):
    async with transaction(sessionmaker) as session:
        return await budget_admin.settle_uncertain(session, uuid.UUID(operation_id), actual_cost_usd=cost)


async def one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker, handler=no_usage):  # noqa: F811
    gateway = make_gateway(Upstream(handler), paid_spec())
    try:
        await call(gateway, run)
    except SwarmError:
        pass
    state = await snapshot(owner_sessionmaker)
    return str(only(state["operations"]).operation_id), only(state["reservations"])


async def test_a_success_without_usage_stays_uncertain_until_the_owner_states_the_cost(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    operation_id, reservation = await one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker)
    before = await overview(sessionmaker)
    (item,) = before.uncertain
    assert item.operation_id == operation_id and item.reservation_state == "uncertain" and Decimal(item.upper_bound_usd) > 0
    assert scope(before).unsettled_bounds_usd == reservation.upper_bound_usd

    event = await settle(sessionmaker, operation_id, "0.0123")
    assert event.cost_usd == "0.0123" and "owner_reconciled" in event.meta.limitations and event.cost_basis.value == "provider_reported"
    after = await overview(sessionmaker)
    assert after.uncertain == [] and scope(after).unsettled_bounds_usd == 0 and scope(after).known_cost_usd == Decimal("0.0123")

    again = await settle(sessionmaker, operation_id, "0.0123")  # повтор того же заявления — то же событие
    assert again.event_id == event.event_id
    with pytest.raises(SwarmError) as conflict:
        await settle(sessionmaker, operation_id, "9")
    assert conflict.value.code in (ErrorCode.idempotency_conflict, ErrorCode.state_conflict)


async def test_an_unknown_outcome_takes_its_final_state_from_the_owners_statement(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    operation_id, _ = await one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker, handler=timeout)
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "unknown"
    await settle(sessionmaker, operation_id, "0")  # провайдер ничего не списал
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "failed" and only(state["reservations"]).state == "settled"
    view = await overview(sessionmaker)
    assert view.uncertain == [] and scope(view).unsettled_bounds_usd == 0 and scope(view).known_cost_usd == 0


def provider_error(request):
    return httpx.Response(500, json={"error": {"message": "сбой источника"}})


async def failed_call_with_uncertain_money(make_gateway, run, owner_sessionmaker):  # noqa: F811
    gateway = make_gateway(Upstream(provider_error), paid_spec())
    await refused(gateway, run, ErrorCode.dependency_unavailable)
    state = await snapshot(owner_sessionmaker)
    operation, reservation = only(state["operations"]), only(state["reservations"])
    assert operation.state == "failed" and reservation.state == "uncertain"  # отказ не доказывает, что денег не взяли
    return str(operation.operation_id)


async def test_a_provider_error_after_sending_can_be_settled_and_stays_failed(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    operation_id = await failed_call_with_uncertain_money(make_gateway, run, owner_sessionmaker)
    (item,) = (await overview(sessionmaker)).uncertain
    assert item.operation_id == operation_id and item.operation_state == "failed"

    event = await settle(sessionmaker, operation_id, "0")  # провайдер за неудачный запрос ничего не взял
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "failed" and only(state["reservations"]).state == "settled"
    view = await overview(sessionmaker)
    assert view.uncertain == [] and scope(view).unsettled_bounds_usd == 0 and scope(view).known_cost_usd == 0
    assert (await settle(sessionmaker, operation_id, "0")).event_id == event.event_id  # повтор — то же событие
    with pytest.raises(SwarmError) as other:
        await settle(sessionmaker, operation_id, "1")
    assert other.value.code is ErrorCode.idempotency_conflict


async def test_a_failed_call_the_provider_still_billed_is_settled_at_the_reported_cost(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    operation_id = await failed_call_with_uncertain_money(make_gateway, run, owner_sessionmaker)
    await settle(sessionmaker, operation_id, "0.0007")
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "failed" and only(state["reservations"]).state == "settled"
    view = await overview(sessionmaker)
    assert view.uncertain == [] and scope(view).known_cost_usd == Decimal("0.0007")


async def test_settling_something_that_is_not_uncertain_or_with_a_bad_amount_is_refused(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    gateway = make_gateway(Upstream(), paid_spec())
    await call(gateway, run)  # обычный успех: неопределённости нет
    state = await snapshot(owner_sessionmaker)
    with pytest.raises(SwarmError) as plain:
        await settle(sessionmaker, str(only(state["operations"]).operation_id), "1")
    assert plain.value.code is ErrorCode.state_conflict
    with pytest.raises(SwarmError) as missing:
        await settle(sessionmaker, str(uuid.uuid4()), "1")
    assert missing.value.code is ErrorCode.not_found
    for bad in ("-1", "abc", "1e400", ""):
        with pytest.raises(SwarmError) as invalid:
            await settle(sessionmaker, str(only(state["operations"]).operation_id), bad)
        assert invalid.value.code is ErrorCode.validation_error


async def test_a_blocked_scope_is_lifted_only_after_the_uncertain_calls_are_settled(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    # расход выше оценки блокирует платные вызовы
    big = Upstream(lambda request: httpx.Response(200, json=completion(10_000_000, 1_000_000)))
    gateway = make_gateway(big, paid_spec())
    await call(gateway, run)
    assert scope(await overview(sessionmaker)).blocked is True
    await refused(gateway, run, ErrorCode.budget_exceeded)

    # пока есть неопределённый вызов, снять блокировку нельзя
    other = make_gateway(Upstream(no_usage), paid_spec())
    async with transaction(sessionmaker) as session:
        await session.execute(__import__("sqlalchemy").text("UPDATE budget_locks SET blocked = false"))
    await call(other, run)
    async with transaction(sessionmaker) as session:
        await session.execute(__import__("sqlalchemy").text("UPDATE budget_locks SET blocked = true"))
    with pytest.raises(SwarmError) as early:
        async with transaction(sessionmaker) as session:
            await budget_admin.unblock(session, ["paid_global"])
    assert early.value.code is ErrorCode.state_conflict

    (item,) = (await overview(sessionmaker)).uncertain
    await settle(sessionmaker, item.operation_id, "0.001")
    async with transaction(sessionmaker) as session:
        await budget_admin.unblock(session, ["paid_global"])
    assert scope(await overview(sessionmaker)).blocked is False
    await call(make_gateway(Upstream(), paid_spec()), run)  # платные вызовы снова идут


async def test_the_limit_can_be_changed_disabled_and_is_checked_against_the_revision(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    view = await overview(sessionmaker)
    policy = scope(view).policy
    assert policy.limit == "50" and policy.enabled and int(policy.window_seconds) == 86400

    async with transaction(sessionmaker) as session:
        tight = await budget_admin.set_policy(session, "paid_global", expected_revision=int(policy.revision), limit_usd="0.000001", enabled=True)
    assert tight.limit == "0.000001" and int(tight.revision) == int(policy.revision) + 1
    gateway = make_gateway(Upstream(), paid_spec())
    await refused(gateway, run, ErrorCode.budget_exceeded)  # граница вызова не влезает в новый лимит

    with pytest.raises(SwarmError) as stale:
        async with transaction(sessionmaker) as session:
            await budget_admin.set_policy(session, "paid_global", expected_revision=int(policy.revision), limit_usd="50", enabled=True)
    assert stale.value.code is ErrorCode.stale_revision and stale.value.current_revision == tight.revision

    async with transaction(sessionmaker) as session:
        off = await budget_admin.set_policy(session, "paid_global", expected_revision=int(tight.revision), limit_usd="0.000001", enabled=False)
    assert off.enabled is False
    await call(gateway, run)  # автостоп выключен владельцем: лимит не проверяется

    for bad in ("-5", "x", "1e400"):
        with pytest.raises(SwarmError) as invalid:
            async with transaction(sessionmaker) as session:
                await budget_admin.set_policy(session, "paid_global", expected_revision=int(off.revision), limit_usd=bad, enabled=True)
        assert invalid.value.code is ErrorCode.validation_error
    async with transaction(sessionmaker) as session:
        cleared = await budget_admin.set_policy(session, "consumables", expected_revision=1, limit_usd=None, enabled=True)
    assert cleared.limit is None and cleared.configured is False


async def test_the_http_surface_shows_the_overview_and_takes_owner_commands(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    operation_id, _ = await one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))

    def command(payload, revision=None):
        return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        shown = (await client.get("/api/budget")).json()
        assert [s["policy"]["scope"] for s in shown["scopes"]] == ["paid_global", "consumables"]
        assert shown["uncertain"][0]["operation_id"] == operation_id and shown["scopes"][0]["remaining_usd"] is not None
        paid = shown["scopes"][0]["policy"]

        edited = await client.patch("/api/budget/paid_global", json=command({"limit_usd": "20", "enabled": True}, paid["revision"]))
        assert edited.status_code == 200 and edited.json()["result"]["limit"] == "20"
        stale = await client.patch("/api/budget/paid_global", json=command({"limit_usd": "30", "enabled": True}, paid["revision"]))
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
        assert (await client.patch("/api/budget/nowhere", json=command({"limit_usd": "1", "enabled": True}, "1"))).status_code == 404
        assert (await client.patch("/api/budget/paid_global", json=command({"limit_usd": "1", "enabled": True}))).status_code == 422  # без ревизии

        refused_unblock = await client.post("/api/budget/unblock", json=command({"scopes": ["paid_global"]}))
        assert refused_unblock.status_code in (200, 409)  # блокировки нет: снятие безвредно либо отказ по неопределённому вызову

        done = await client.post("/api/budget/settle", json=command({"operation_id": operation_id, "actual_cost_usd": "0.002"}))
        assert done.status_code == 200, done.text
        assert (await client.get("/api/budget")).json()["uncertain"] == []
        bad = await client.post("/api/budget/settle", json=command({"operation_id": operation_id, "actual_cost_usd": "-1"}))
        assert bad.status_code == 422


async def in_flight_call(make_gateway, run, owner_sessionmaker):  # noqa: F811
    """Платный вызов «в полёте»: запрос ушёл источнику, ответа нет — для базы это резерв `dispatched` без итога."""
    arrived, gate = asyncio.Event(), asyncio.Event()

    async def hang(request):
        arrived.set()
        await gate.wait()
        return httpx.Response(200, json=completion())

    gateway = make_gateway(Upstream(hang), paid_spec())
    task = asyncio.create_task(call(gateway, run))
    await asyncio.wait_for(arrived.wait(), 5)
    state = await snapshot(owner_sessionmaker)
    assert only(state["operations"]).state == "dispatched" and only(state["reservations"]).state == "dispatched"
    return gateway, task, gate


async def finish_the_hanging_call(gateway, task, gate):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    gate.set()
    await gateway.registry.wait_idle(10)


async def test_a_call_left_in_flight_by_a_dead_process_becomes_a_reconcilable_unknown(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    gateway, task, gate = await in_flight_call(make_gateway, run, owner_sessionmaker)
    assert await paid_calls.recover_orphaned_dispatches(sessionmaker) == []  # свежий вызов (моложе 30 минут) не трогается
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "dispatched"

    recovered = await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0))
    assert len(recovered) == 1
    state = await snapshot(owner_sessionmaker)
    operation, reservation, event = only(state["operations"]), only(state["reservations"]), only(state["events"])
    assert (operation.state, reservation.state) == ("unknown", "uncertain")
    assert (event.outcome, event.cost_usd, event.cost_basis) == ("unknown", None, "unknown")
    assert await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0)) == []  # повторный разбор ничего не делает

    view = await overview(sessionmaker)
    (item,) = view.uncertain
    assert item.operation_state == "unknown" and scope(view).unsettled_bounds_usd == reservation.upper_bound_usd

    await finish_the_hanging_call(gateway, task, gate)  # поздний итог «живого» вызова не перезаписывает разбор
    state = await snapshot(owner_sessionmaker)
    assert (only(state["operations"]).state, only(state["reservations"]).state, len(state["events"])) == ("unknown", "uncertain", 1)

    await settle(sessionmaker, item.operation_id, "0.0003")  # и владелец сверяет его обычным путём
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "settled"
    assert (await overview(sessionmaker)).uncertain == []


async def test_orphan_sweeper_uses_a_separate_long_stop_for_non_llm_work(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    gateway, task, gate = await in_flight_call(make_gateway, run, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE external_operations SET kind = 'browser_action' WHERE state = 'dispatched'"))
    assert await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0)) == []
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "dispatched"
    assert len(await paid_calls.recover_orphaned_dispatches(
        sessionmaker, older_than=timedelta(0), non_llm_after=timedelta(0))) == 1
    event = only((await snapshot(owner_sessionmaker))["events"])
    assert (event.kind, event.service) == ("other", "browser_action")
    await finish_the_hanging_call(gateway, task, gate)


async def test_the_shape_a_restore_leaves_behind_is_recovered_the_same_way(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    gateway, task, gate = await in_flight_call(make_gateway, run, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:  # как после восстановления из копии: попытка и операция уже `unknown`, резерв и итог — нет
        await session.execute(text("UPDATE operation_attempts SET state = 'final', outcome = 'unknown', sent = 'unknown', finished_at = now() WHERE state = 'dispatched'"))
        await session.execute(text("UPDATE external_operations SET state = 'unknown', unknown_reason = 'восстановление из копии', reconciliation_due_at = now() WHERE state = 'dispatched'"))
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "dispatched"

    assert len(await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0))) == 1
    state = await snapshot(owner_sessionmaker)
    assert (only(state["operations"]).state, only(state["reservations"]).state) == ("unknown", "uncertain")
    (item,) = (await overview(sessionmaker)).uncertain
    await settle(sessionmaker, item.operation_id, "0")
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "settled"
    await finish_the_hanging_call(gateway, task, gate)


async def test_the_worker_recovers_an_orphaned_call_on_its_own_and_not_more_often_than_once_a_minute(make_gateway, run, sessionmaker, owner_sessionmaker, tmp_path):  # noqa: F811
    gateway, task, gate = await in_flight_call(make_gateway, run, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE operation_attempts SET started_at = now() - interval '1 hour' WHERE state = 'dispatched'"))
        await session.execute(text("UPDATE leader_leases SET expires_at = now() - interval '1 second'"))  # прежнего лидера нет: рабочий цикл возьмёт лидерство
    worker, _ = build(sessionmaker, tmp_path, Models())
    report = await worker.tick()
    assert report.leader and "orphaned paid calls: 1" in report.notes
    assert only((await snapshot(owner_sessionmaker))["reservations"]).state == "uncertain"
    again = await worker.tick()
    assert not any(note.startswith("orphaned") for note in again.notes)  # в пределах минуты повторного разбора нет
    await finish_the_hanging_call(gateway, task, gate)


async def test_a_call_that_finishes_after_it_was_recovered_answers_state_conflict_and_changes_nothing(make_gateway, run, sessionmaker, owner_sessionmaker):  # noqa: F811
    gateway, task, gate = await in_flight_call(make_gateway, run, owner_sessionmaker)
    assert len(await paid_calls.recover_orphaned_dispatches(sessionmaker, older_than=timedelta(0))) == 1
    gate.set()  # источник всё-таки ответил, но исход уже записан как неизвестный: молча «улучшать» его нельзя
    (outcome,) = await asyncio.gather(task, return_exceptions=True)
    await gateway.registry.wait_idle(10)
    assert isinstance(outcome, SwarmError) and outcome.code is ErrorCode.state_conflict
    state = await snapshot(owner_sessionmaker)
    assert (only(state["operations"]).state, only(state["reservations"]).state, len(state["events"])) == ("unknown", "uncertain", 1)


async def test_the_owners_statement_is_kept_as_a_secret_free_file_that_proves_the_outcome(make_gateway, run, sessionmaker, owner_sessionmaker, tmp_path):  # noqa: F811
    from swarmdeck.services.artifacts import ArtifactStorage, get_artifact_meta, open_artifact

    operation_id, _ = await one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker, handler=timeout)
    storage = ArtifactStorage(tmp_path / "blobs")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), artifact_storage=storage)
    leaked = "sk-" + "a1B2c3D4e5F6g7H8i9J0" * 2
    body = {
        "schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None,
        "payload": {"operation_id": operation_id, "actual_cost_usd": "0.004", "note": f"счёт №17, строка 3 {leaked}"},
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.post("/api/budget/settle", json=body)).status_code == 200
        too_long = {**body, "command_id": str(uuid.uuid4()), "payload": {**body["payload"], "note": "x" * 501}}
        assert (await client.post("/api/budget/settle", json=too_long)).status_code == 422

    async with transaction(owner_sessionmaker) as session:
        row = (await session.execute(text(
            "SELECT e.producer, e.artifact_id, o.state, o.outcome_evidence_id = e.evidence_id AS linked "
            "FROM evidence e JOIN external_operations o ON o.operation_id = e.operation_id WHERE o.operation_id = :o"
        ), {"o": operation_id})).one()
        meta = await get_artifact_meta(session, owner_id=OWNER, artifact_id=row.artifact_id)
    assert (row.producer, row.state, row.linked) == ("owner", "succeeded", True)
    with open_artifact(storage, meta) as handle:
        content = handle.read().decode("utf-8")
    assert "actual_cost_usd: 0.004" in content and "счёт №17" in content and leaked not in content


async def test_a_rejected_settlement_leaves_no_orphan_statement_file(make_gateway, run, sessionmaker, owner_sessionmaker, tmp_path):  # noqa: F811
    from swarmdeck.services.artifacts import ArtifactStorage

    operation_id, _ = await one_uncertain_call(make_gateway, run, sessionmaker, owner_sessionmaker, handler=timeout)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), artifact_storage=ArtifactStorage(tmp_path / "blobs"))

    def body(cost):
        return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None,
                "payload": {"operation_id": operation_id, "actual_cost_usd": cost, "note": "n"}}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.post("/api/budget/settle", json=body("0.004"))).status_code == 200
        before = await artifact_count(owner_sessionmaker)
        again = await client.post("/api/budget/settle", json=body("0.009"))  # уже закрыто: другая сумма — отказ
        assert again.status_code in (409, 422)
    assert await artifact_count(owner_sessionmaker) == before


async def artifact_count(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text("SELECT count(*) FROM artifacts"))).scalar_one()
