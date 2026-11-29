"""ORCH-08: сверка после перезапуска — контейнеры против БД; неоднозначные операции не повторяются вслепую."""

import uuid

import pytest
from sqlalchemy import text
from test_orchestrator import FakeActuator, FakePlanner, boot, enqueue, leader, task_state

from swarmdeck.core.db import transaction
from swarmdeck.services import operations, orchestrator, recovery, resources, tasks
from swarmdeck.services.orchestrator import LaunchOutcome
from swarmdeck.services.recovery import ContainerInfo
from swarmdeck.testing.factories import digest
from swarmdeck.wire.enums import OperationKind, OperationSafety

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class FakeInventory:
    def __init__(self, containers=(), *, fail=False, unkillable=()):
        self.containers, self.fail, self.unkillable, self.killed = list(containers), fail, set(unkillable), []

    async def list_containers(self):
        if self.fail:
            raise ConnectionError("docker недоступен")
        return self.containers

    async def kill(self, physical_ref):
        if physical_ref in self.unkillable:
            return False
        self.killed.append(physical_ref)
        self.containers = [c for c in self.containers if c.physical_ref != physical_ref]
        return True


async def two_running(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    a, b = await enqueue(sessionmaker, owner_sessionmaker, (1, 30), (1, 20))
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    runs = {run.task_id: run for run in report.started}
    return lead, a, b, runs


def box(run, **kw):
    return ContainerInfo(physical_ref=f"c-{run.run_id[:8]}", run_id=run.run_id, **kw)


async def run_row(owner_sessionmaker, run_id):
    async with transaction(owner_sessionmaker) as session:
        row = (await session.execute(text("SELECT status, lease_state, finished_at FROM agent_runs WHERE run_id = :r"), {"r": uuid.UUID(run_id)})).one()
    return row.status, row.lease_state, row.finished_at


async def lease_states(sessionmaker, run_id):
    async with transaction(sessionmaker) as session:
        return [lease.state.value for lease in await resources.list_leases(session, run_id=run_id, include_released=True)]


async def test_a_lost_container_returns_the_task_to_the_queue_and_frees_its_slot_while_live_ones_stay(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    orphan = ContainerInfo("c-orphan", "00000000-0000-0000-0000-000000000009")
    unlabeled = ContainerInfo("c-nolabel", None)
    inventory = FakeInventory([box(runs[a]), orphan, unlabeled])

    report = await recovery.recover_after_boot(sessionmaker, lead, inventory)
    assert report.kept == [runs[a].run_id] and report.requeued == [b]
    assert sorted(report.orphans_killed) == ["c-nolabel", "c-orphan"] and inventory.killed == report.orphans_killed
    assert await task_state(sessionmaker, a) == "running" and await task_state(sessionmaker, b) == "queued"
    status, lease_state, finished = await run_row(owner_sessionmaker, runs[b].run_id)
    assert (status, lease_state) == ("lost", "revoked") and finished is not None
    assert await lease_states(sessionmaker, runs[b].run_id) == ["released"]  # место освобождено, отсутствие доказано списком

    again = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory([box(runs[a])]))
    assert again.requeued == [] and again.orphans_killed == [] and again.kept == [runs[a].run_id]  # повтор ничего не меняет

    # Перевыдача после потери аренды идёт с паузой backoff; тест про сверку после перезапуска, а не про паузу.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET retry_after = now() - interval '1 second' WHERE id = :t"), {"t": b})
    started = FakeActuator(sessionmaker)
    cycle = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), started)
    assert started.launched == [b] and len(cycle.started) == 1  # потерянная задача запускается заново


async def test_an_unsettled_external_action_sends_the_task_to_reconciliation_instead_of_a_blind_retry(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        prepared = await operations.prepare(
            session, kind=OperationKind.registration, safety=OperationSafety.nonrepeatable,
            logical_action_key=f"act:{uuid.uuid4()}", arguments_hash=digest("x"), task_id=uuid.UUID(b),
        )
    async with transaction(sessionmaker) as session:
        await operations.dispatch(session, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision)
    report = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory([box(runs[a])]))
    assert report.waiting_reconcile == [b] and report.requeued == []
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, b)
    assert snap.state.value == "waiting" and snap.wait.reason.value == "reconciliation"
    assert snap.wait.operation_id == str(prepared.operation.operation_id)
    cycle = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert cycle.started == []  # пока не сверено, не запускается


async def test_when_the_container_list_is_unavailable_or_a_kill_fails_nothing_is_changed(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    down = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory(fail=True))
    assert down.skipped_reason == "inventory_unavailable" and down.requeued == []
    assert await task_state(sessionmaker, a) == "running" and await task_state(sessionmaker, b) == "running"

    async with transaction(sessionmaker) as session:  # a отозван (пауза), но его контейнер не убивается
        snap = await tasks.get_task_snapshot(session, a)
        await tasks.pause_task(session, a, expected_revision=snap.revision, reason="пауза владельца")
    stuck = await recovery.recover_after_boot(
        sessionmaker, lead, FakeInventory([box(runs[a]), box(runs[b])], unkillable={f"c-{runs[a].run_id[:8]}"})
    )
    assert stuck.skipped == 1 and stuck.orphans_failed == [f"c-{runs[a].run_id[:8]}"]
    assert (await run_row(owner_sessionmaker, runs[a].run_id))[0] == "stopping"
    assert await lease_states(sessionmaker, runs[a].run_id) == ["releasing"]


async def test_a_revoked_run_without_a_container_finishes_stopping_and_its_slot_is_confirmed_free(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, a)
        await tasks.pause_task(session, a, expected_revision=snap.revision, reason="пауза владельца")
    report = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory([box(runs[b])]))
    assert report.stopped == [runs[a].run_id]
    assert (await run_row(owner_sessionmaker, runs[a].run_id))[0] == "cancelled"
    assert await lease_states(sessionmaker, runs[a].run_id) == ["released"]
    assert await task_state(sessionmaker, a) == "paused"  # пауза владельца не снята


async def test_only_the_current_leader_may_recover(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    stale = orchestrator.Leadership(lead.holder_id, lead.leader_epoch + 5, lead.expires_at)
    report = await recovery.recover_after_boot(sessionmaker, stale, FakeInventory())
    assert report.skipped_reason == "no_authority" and await task_state(sessionmaker, b) == "running"


async def test_a_launch_with_an_unknown_outcome_waits_for_reconciliation(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    (task,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    async with transaction(sessionmaker) as session:
        prepared = await operations.prepare(
            session, kind=OperationKind.host_control, safety=OperationSafety.read_only,
            logical_action_key=f"start:{uuid.uuid4()}", arguments_hash=digest("start"), task_id=uuid.UUID(task),
        )
    actuator = FakeActuator(sessionmaker, outcomes={task: LaunchOutcome("unknown", "ответ actuator'а потерян", prepared.operation.operation_id)})
    await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), actuator)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, task)
    assert snap.state.value == "waiting" and snap.wait.reason.value == "reconciliation"


async def test_a_container_of_a_previous_leader_epoch_is_stopped_not_kept(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:  # новая эпоха лидера: токен старых запусков больше не проходит проверку
        await session.execute(text("UPDATE leader_leases SET leader_epoch = leader_epoch + 1"))
    new_lead = orchestrator.Leadership(lead.holder_id, lead.leader_epoch + 1, lead.expires_at)
    inventory = FakeInventory([box(runs[a]), box(runs[b])])
    report = await recovery.recover_after_boot(sessionmaker, new_lead, inventory)
    assert report.kept == [] and sorted(report.requeued) == sorted([a, b]) and len(inventory.killed) == 2
    assert await task_state(sessionmaker, a) == "queued" and await task_state(sessionmaker, b) == "queued"


async def test_recovery_does_nothing_if_leadership_is_lost_while_the_container_list_is_being_read(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)

    class SlowInventory(FakeInventory):
        async def list_containers(self):
            async with transaction(owner_sessionmaker) as session:  # пока читали список, лидерство перешло к другому процессу
                await session.execute(text("UPDATE leader_leases SET holder_id = gen_random_uuid(), leader_epoch = leader_epoch + 1"))
            return self.containers

    report = await recovery.recover_after_boot(sessionmaker, lead, SlowInventory([box(runs[a])]))
    assert report.requeued == [] and report.stopped == []
    assert await task_state(sessionmaker, a) == "running" and await task_state(sessionmaker, b) == "running"


async def test_an_interrupted_model_or_search_call_does_not_hold_the_task_in_reconciliation(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        prepared = await operations.prepare(
            session, kind=OperationKind.search, safety=OperationSafety.read_only,
            logical_action_key=f"act:{uuid.uuid4()}", arguments_hash=digest("q"), task_id=uuid.UUID(b),
        )
    async with transaction(sessionmaker) as session:
        await operations.dispatch(session, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision)
    report = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory([box(runs[a])]))
    assert report.requeued == [b] and report.waiting_reconcile == []  # чтение повторяется свободно
    assert await task_state(sessionmaker, b) == "queued"


async def test_a_paid_model_call_with_a_reservation_still_waits_for_the_owners_reconciliation(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        prepared = await operations.prepare(
            session, kind=OperationKind.llm, safety=OperationSafety.read_only,
            logical_action_key=f"act:{uuid.uuid4()}", arguments_hash=digest("paid"), task_id=uuid.UUID(b),
        )
    async with transaction(sessionmaker) as session:
        await operations.dispatch(session, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision)
    async with transaction(owner_sessionmaker) as session:  # платный вызов: у попытки есть резерв бюджета
        await session.execute(text(
            "INSERT INTO budget_reservations (reservation_id, attempt_id, upper_bound_usd, source_revision, price_revision, state, dispatched_at) "
            "VALUES (gen_random_uuid(), :a, 1, 1, 1, 'dispatched', now())"), {"a": prepared.attempt.attempt_id})
    report = await recovery.recover_after_boot(sessionmaker, lead, FakeInventory([box(runs[a])]))
    assert report.waiting_reconcile == [b] and report.requeued == []  # платное: повтор вслепую запрещён (→ п. B33)


async def test_a_run_with_an_expired_lease_and_no_executor_is_requeued_at_runtime_but_fresh_or_live_ones_are_not(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    fresh = await recovery.recover_expired(sessionmaker, lead, FakeInventory())
    assert fresh.requeued == [] and await task_state(sessionmaker, b) == "running"  # lease ещё жив: без исполнителя не трогаем

    async with transaction(owner_sessionmaker) as session:  # lease обоих запусков истёк; у `a` исполнитель жив
        await session.execute(text("UPDATE agent_runs SET expires_at = now() - interval '5 minutes' WHERE run_id IN (:a, :b)"),
                              {"a": uuid.UUID(runs[a].run_id), "b": uuid.UUID(runs[b].run_id)})
    inventory = FakeInventory([box(runs[a]), ContainerInfo("c-orphan", "00000000-0000-0000-0000-000000000009")])
    report = await recovery.recover_expired(sessionmaker, lead, inventory)
    assert report.requeued == [b] and inventory.killed == [] and report.orphans_killed == []  # сирот в рабочем режиме не убиваем
    assert await task_state(sessionmaker, a) == "running" and await task_state(sessionmaker, b) == "queued"
    status, _, finished = await run_row(owner_sessionmaker, runs[b].run_id)
    assert status == "lost" and finished is not None


async def test_runtime_recovery_stops_the_container_of_an_expired_run_from_a_previous_leader_epoch(sessionmaker, owner_sessionmaker):
    lead, a, b, runs = await two_running(sessionmaker, owner_sessionmaker)
    async with transaction(owner_sessionmaker) as session:  # новый лидер: эпоха выросла, запуски прежней эпохи просрочены
        await session.execute(text("UPDATE leader_leases SET leader_epoch = leader_epoch + 1"))
        await session.execute(text("UPDATE agent_runs SET expires_at = now() - interval '5 minutes'"))
    newer = orchestrator.Leadership(lead.holder_id, lead.leader_epoch + 1, lead.expires_at)
    inventory = FakeInventory([box(runs[b])])
    report = await recovery.recover_expired(sessionmaker, newer, inventory)
    assert inventory.killed == [f"c-{runs[b].run_id[:8]}"] and runs[b].task_id in report.requeued
