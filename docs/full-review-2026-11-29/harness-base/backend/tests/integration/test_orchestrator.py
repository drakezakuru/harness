"""Оркестратор на PostgreSQL (ORCH-02…04): лидерство с эпохами, очередь с приоритетами и старением, диспетчер.

Участники — подставные: планировщик запуска и actuator. Реальных контейнеров, сети и ключей нет."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import leases, orchestrator, resources, system, tasks
from swarmdeck.services.orchestrator import Candidate, LaunchOutcome, LaunchSpec
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import CAPS, EXECUTOR, prepare_host
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

TWO_EXECUTORS = {**CAPS, "ram_bytes": 2 * EXECUTOR["ram_bytes"]}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class FakePlanner:
    def __init__(self, *, skip: set[str] | None = None):
        self.skip, self.seen = skip or set(), []

    async def plan(self, candidate: Candidate):
        self.seen.append(candidate.task_id)
        if candidate.task_id in self.skip:
            return None
        return LaunchSpec(uuid.uuid4(), digest("fake-adapter"), ("task.control",))


class FakeActuator:
    """Подставной actuator: по умолчанию «запускает» процесс — активирует lease и делает первый heartbeat."""

    def __init__(self, sessionmaker, *, outcomes: dict[str, LaunchOutcome] | None = None):
        self.sessionmaker, self.outcomes, self.launched = sessionmaker, outcomes or {}, []

    async def launch(self, started, candidate):
        self.launched.append(candidate.task_id)
        outcome = self.outcomes.get(candidate.task_id, LaunchOutcome("started"))
        if outcome.kind == "started":
            async with transaction(self.sessionmaker) as session:
                (lease,) = await resources.list_leases(session, run_id=started.run_id)
                await resources.activate(
                    session, lease.resource_lease_id, expected_revision=lease.revision, physical_ref=f"c-{started.run_id[:8]}"
                )
                await leases.heartbeat(session, started.run_token)
        return outcome


async def boot(sessionmaker, **host):
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
        await prepare_host(session, **host)


async def leader(sessionmaker, holder=None, **kw):
    holder = holder or uuid.uuid4()
    async with transaction(sessionmaker) as session:
        return holder, await orchestrator.acquire_leadership(session, holder, **kw)


async def enqueue(sessionmaker, owner_sessionmaker, *specs):
    """Задачи в очереди; (приоритет, возраст в минутах) для каждой. Возвращает id по порядку создания."""
    ids = []
    for priority, age_minutes in specs:
        async with transaction(sessionmaker) as session:
            created = await tasks.create_task(session, goal="Синтетическая задача", created_by=uuid.uuid4())
        async with transaction(owner_sessionmaker) as session:
            await session.execute(
                text("UPDATE tasks SET priority = :p, queued_at = now() - make_interval(mins => :a) WHERE id = :id"),
                {"p": priority, "a": age_minutes, "id": uuid.UUID(created.task_id)},
            )
        ids.append(created.task_id)
    return ids


async def candidates(sessionmaker, **kw):
    async with transaction(sessionmaker) as session:
        return await orchestrator.list_candidates(session, **kw)


async def task_state(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return (await tasks.get_task_snapshot(session, task_id)).state.value


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value


# ---- лидерство -------------------------------------------------------------------------------------


async def test_leadership_epochs_only_grow_and_a_live_leader_is_never_displaced(sessionmaker):
    a, first = await leader(sessionmaker)
    assert first.leader_epoch == 1

    async with transaction(sessionmaker) as session:
        again = await orchestrator.acquire_leadership(session, a)
        assert (again.leader_epoch, again.expires_at) == (1, first.expires_at)  # повтор не продлевает и не меняет эпоху
        await refused(ErrorCode.authority_unavailable, orchestrator.acquire_leadership(session, uuid.uuid4()))
        renewed = await orchestrator.renew_leadership(session, a, 1)
        assert renewed.expires_at > first.expires_at and renewed.leader_epoch == 1
        await refused(ErrorCode.authority_unavailable, orchestrator.renew_leadership(session, a, 2))  # чужая эпоха
        await refused(ErrorCode.authority_unavailable, orchestrator.renew_leadership(session, uuid.uuid4(), 1))

    async with transaction(sessionmaker) as session:
        assert await orchestrator.release_leadership(session, uuid.uuid4(), 1) is False  # чужое не отдать
        assert await orchestrator.release_leadership(session, a, 1) is True
    b, second = await leader(sessionmaker)
    assert second.leader_epoch == 2  # эпоха не откатывается и не переиспользуется
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.authority_unavailable, orchestrator.renew_leadership(session, a, 1))  # старый молча не вернётся
    assert b != a


async def test_an_expired_leader_is_replaced_with_a_new_epoch_and_cannot_start_anything(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    old, old_lead = await leader(sessionmaker, ttl=timedelta(seconds=1))
    (task_id,) = await enqueue(sessionmaker, owner_sessionmaker, (5, 0))
    await asyncio.sleep(1.2)
    new, new_lead = await leader(sessionmaker)
    replaced = new_lead
    assert replaced.leader_epoch == 2

    report = await orchestrator.dispatch_cycle(sessionmaker, old_lead, FakePlanner(), FakeActuator(sessionmaker))
    assert report.stopped == "no_authority" and report.started == []  # потерявший срок ничего не запускает
    assert await task_state(sessionmaker, task_id) == "queued"

    report = await orchestrator.dispatch_cycle(sessionmaker, new_lead, FakePlanner(), FakeActuator(sessionmaker))
    assert len(report.started) == 1


async def test_a_run_started_by_the_old_leader_is_fenced_after_the_takeover(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await enqueue(sessionmaker, owner_sessionmaker, (5, 0))  # до выдачи лидерства: короткий срок не должен истечь на подготовке
    old, old_lead = await leader(sessionmaker, ttl=timedelta(seconds=1))
    report = await orchestrator.dispatch_cycle(
        sessionmaker, old_lead, FakePlanner(), FakeActuator(sessionmaker, outcomes={})
    )
    assert report.stopped is None, report.stopped
    (started,) = report.started
    await asyncio.sleep(1.2)
    await leader(sessionmaker)  # новый лидер, эпоха 2
    async with transaction(sessionmaker) as session:
        await refused(ErrorCode.stale_run, leases.authenticate_run(session, run_id=started.run_id, run_token=started.run_token))


async def test_a_stalled_cycle_of_the_same_holder_with_a_stale_epoch_cannot_start_anything(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    holder, stale = await leader(sessionmaker, ttl=timedelta(seconds=1))  # эпоха 1
    (task_id,) = await enqueue(sessionmaker, owner_sessionmaker, (5, 0))
    await asyncio.sleep(1.2)
    _, fresh = await leader(sessionmaker, holder)  # тот же holder вернулся после истечения — эпоха 2
    assert (stale.leader_epoch, fresh.leader_epoch) == (1, 2)

    report = await orchestrator.dispatch_cycle(sessionmaker, stale, FakePlanner(), FakeActuator(sessionmaker))
    assert report.stopped == "no_authority" and report.started == []
    async with transaction(sessionmaker) as session:  # и в обход проверки цикла: сама выдача run сверяет эпоху под блокировкой
        await refused(
            ErrorCode.authority_unavailable,
            leases.start_task(
                session, task_id, expected_revision="1", holder_id=holder, leader_epoch=stale.leader_epoch,
                prompt_bundle_id=uuid.uuid4(), adapter_digest=digest("fake-adapter"),
            ),
        )
    assert await task_state(sessionmaker, task_id) == "queued"
    assert len((await orchestrator.dispatch_cycle(sessionmaker, fresh, FakePlanner(), FakeActuator(sessionmaker))).started) == 1


# ---- порядок очереди -------------------------------------------------------------------------------


async def test_the_queue_orders_by_effective_priority_then_fifo(sessionmaker, owner_sessionmaker):
    low_old, mid, high_new, high_old, mid_older = await enqueue(
        sessionmaker, owner_sessionmaker, (1, 5), (3, 10), (5, 1), (5, 20), (3, 40)
    )
    found = await candidates(sessionmaker)
    # эффективные: 5/1м → 5, 5/20м → 5 (потолок), 3/40м → 3+2 = 5, 3/10м → 3, 1/5м → 1; внутри пятёрок — FIFO по queued_at
    assert [c.task_id for c in found] == [mid_older, high_old, high_new, mid, low_old]
    assert [c.effective_priority for c in found] == [5, 5, 5, 3, 1]


async def test_aging_adds_one_per_step_and_stops_at_five(sessionmaker, owner_sessionmaker):
    ids = await enqueue(sessionmaker, owner_sessionmaker, (1, 14), (1, 16), (1, 31), (1, 200), (4, 100), (0, 46))
    by_id = {c.task_id: c for c in await candidates(sessionmaker)}
    got = [by_id[i].effective_priority for i in ids]
    assert got == [1, 2, 3, 5, 5, 3]  # 14м → +0, 16м → +1, 31м → +2, потолок 5; 4 + шаги ≤ 5; 0 + 3
    assert by_id[ids[1]].priority == 1  # базовый приоритет не меняется — старение только про порядок

    custom = {c.task_id: c.effective_priority for c in await candidates(sessionmaker, aging_step=timedelta(minutes=5))}
    assert custom[ids[0]] == 3  # 14 минут при шаге 5 → +2


async def test_an_older_low_priority_task_overtakes_a_fresh_higher_one_only_after_enough_aging(sessionmaker, owner_sessionmaker):
    fresh_high, aged_low = await enqueue(sessionmaker, owner_sessionmaker, (4, 0), (1, 61))  # 1 + 4 = 5 > 4
    assert [c.task_id for c in await candidates(sessionmaker)] == [aged_low, fresh_high]
    (fresh_high2, aged_low2) = await enqueue(sessionmaker, owner_sessionmaker, (4, 0), (1, 31))  # 1 + 2 = 3 < 4
    order = [c.task_id for c in await candidates(sessionmaker)]
    assert order.index(fresh_high2) < order.index(aged_low2)


async def test_held_or_running_tasks_are_not_candidates(sessionmaker, owner_sessionmaker):
    held, free = await enqueue(sessionmaker, owner_sessionmaker, (5, 0), (5, 0))
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, held)
        await tasks.pause_task(session, held, expected_revision=snap.revision, reason="пауза")
    assert [c.task_id for c in await candidates(sessionmaker)] == [free]


# ---- диспетчер -------------------------------------------------------------------------------------


async def test_a_cycle_starts_the_front_of_the_queue_until_the_pool_is_full(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps=TWO_EXECUTORS)
    holder, lead = await leader(sessionmaker)
    ids = await enqueue(sessionmaker, owner_sessionmaker, (1, 0), (5, 3), (3, 0), (5, 9), (2, 0))
    expected = [c.task_id for c in await candidates(sessionmaker)]
    actuator = FakeActuator(sessionmaker)

    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), actuator)
    assert actuator.launched == expected[:2]  # голова очереди
    assert report.waiting_resource == 3 and report.stopped is None and len(report.started) == 2
    states = {task_id: await task_state(sessionmaker, task_id) for task_id in ids}
    assert sorted(states.values()) == ["queued"] * 3 + ["running"] * 2
    assert all(states[task_id] == "running" for task_id in expected[:2])

    again = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert again.started == [] and again.waiting_resource == 3  # место занято, лишнего не запускается


async def test_confirmed_release_lets_the_next_task_in(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps={**CAPS, "ram_bytes": EXECUTOR["ram_bytes"]})
    holder, lead = await leader(sessionmaker)
    first, second = await enqueue(sessionmaker, owner_sessionmaker, (5, 10), (5, 5))
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    (run,) = report.started

    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, first)
        await tasks.finish_task(
            session, first, run_id=run.run_id, run_token=run.run_token, expected_revision=snap.revision,
            outcome="completed", summary="готово",
        )
    blocked = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert blocked.started == [] and blocked.waiting_resource == 1  # процесс ещё не подтверждён исчезнувшим

    async with transaction(sessionmaker) as session:
        for lease in await resources.list_leases(session, run_id=run.run_id):
            await resources.confirm_released(session, lease.resource_lease_id, ack_id=uuid.uuid4(), absence_confirmed=True)
    freed = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker))
    assert [s.run_id for s in freed.started] and await task_state(sessionmaker, second) == "running"


@pytest.mark.parametrize("condition", ["paused", "network_not_ready", "no_authority"])
async def test_global_conditions_stop_the_whole_cycle_and_start_nothing(sessionmaker, owner_sessionmaker, condition):
    await boot(sessionmaker)
    holder, lead = await leader(sessionmaker)
    ids = await enqueue(sessionmaker, owner_sessionmaker, (5, 0), (5, 1))
    if condition == "paused":
        async with transaction(sessionmaker) as session:
            control = await system.get_system_control(session)
            await system.pause_system(session, expected_revision=control.revision, reason="пауза владельца")
    elif condition == "network_not_ready":
        async with transaction(owner_sessionmaker) as session:
            await session.execute(text("UPDATE host_context SET network_generation = network_generation + 1, revision = revision + 1"))
    else:
        async with transaction(sessionmaker) as session:
            await orchestrator.release_leadership(session, holder, 1)
    actuator = FakeActuator(sessionmaker)

    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), actuator)
    assert report.stopped == condition and report.started == [] and actuator.launched == []
    async with transaction(owner_sessionmaker) as session:
        assert (await session.execute(text("SELECT count(*) FROM agent_runs"))).scalar_one() == 0
        assert (await session.execute(text("SELECT count(*) FROM resource_leases"))).scalar_one() == 0
    expected_state = "paused" if condition == "paused" else "queued"  # пауза системы кладёт задачи на hold сама
    assert [await task_state(sessionmaker, i) for i in ids] == [expected_state] * 2


async def test_a_task_the_planner_cannot_launch_stays_queued_and_does_not_block_others(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    holder, lead = await leader(sessionmaker)
    first, second = await enqueue(sessionmaker, owner_sessionmaker, (5, 10), (5, 5))
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(skip={first}), FakeActuator(sessionmaker))
    assert report.skipped == 1 and len(report.started) == 1
    assert await task_state(sessionmaker, first) == "queued" and await task_state(sessionmaker, second) == "running"


async def test_a_proven_failed_launch_is_recorded_and_frees_the_task_or_fails_it(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    holder, lead = await leader(sessionmaker)
    not_started, failed, fine = await enqueue(sessionmaker, owner_sessionmaker, (5, 30), (5, 20), (5, 10))
    actuator = FakeActuator(
        sessionmaker,
        outcomes={
            not_started: LaunchOutcome("not_started", "контейнер не создан"),
            failed: LaunchOutcome("failed", "образ не найден"),
        },
    )
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), actuator)
    assert len(report.started) == 3
    assert await task_state(sessionmaker, not_started) == "queued"  # доказано «не запущено» — вернулась в очередь
    assert await task_state(sessionmaker, failed) == "failed"
    assert await task_state(sessionmaker, fine) == "running"
    async with transaction(sessionmaker) as session:
        (result,) = [await tasks.get_task_result(session, failed)]
        assert result is not None and result.reason == "образ не найден"
        # lease неудавшихся запусков ждёт подтверждения освобождения, а не исчезает
        states = sorted(lease.state.value for lease in await resources.list_leases(session))
    assert states == ["active", "releasing", "releasing"]


async def test_an_actuator_that_raises_does_not_stop_the_cycle_and_returns_the_task_to_the_queue(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    holder, lead = await leader(sessionmaker)
    broken, fine = await enqueue(sessionmaker, owner_sessionmaker, (5, 20), (5, 10))

    class Exploding(FakeActuator):
        async def launch(self, started, candidate):
            if candidate.task_id == broken:
                raise RuntimeError("secret-looking detail must not leak")
            return await super().launch(started, candidate)

    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), Exploding(sessionmaker))
    assert len(report.started) == 2
    outcome = report.outcomes[next(s.run_id for s in report.started if s.task_id == broken)]
    assert outcome.kind == "not_started" and "secret" not in (outcome.reason or "")
    assert await task_state(sessionmaker, broken) == "queued"
    assert await task_state(sessionmaker, fine) == "running"


async def test_two_cycles_at_once_never_start_the_same_task_twice(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker, caps={key: value * 8 for key, value in CAPS.items()})  # шесть executor-ов должны влезть
    holder, lead = await leader(sessionmaker)
    ids = await enqueue(sessionmaker, owner_sessionmaker, *[(5, i) for i in range(6)])
    reports = await asyncio.gather(
        *(orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), FakeActuator(sessionmaker)) for _ in range(3))
    )
    started = [s.run_id for r in reports for s in r.started]
    assert len(started) == len(set(started)) == 6
    async with transaction(owner_sessionmaker) as session:
        per_task = (await session.execute(text("SELECT task_id, count(*) FROM agent_runs GROUP BY task_id"))).all()
        leases_per_run = (await session.execute(text("SELECT run_id, count(*) FROM resource_leases GROUP BY run_id"))).all()
    assert len(per_task) == 6 and all(count == 1 for _, count in per_task)
    assert len(leases_per_run) == 6 and all(count == 1 for _, count in leases_per_run)
    assert {await task_state(sessionmaker, i) for i in ids} == {"running"}


# ---- приоритет задач и детей -----------------------------------------------------------------------


async def test_owner_tasks_start_at_priority_five_and_children_take_a_capped_snapshot(sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker)
    async with transaction(sessionmaker) as session:
        parent = await tasks.get_task_snapshot(session, run.task_id)
        child = await tasks.spawn_child(
            session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=parent.revision,
            child_request_id=uuid.uuid4(), role="researcher", goal="дочерняя",
        )
    async with transaction(owner_sessionmaker) as session:
        rows = dict((await session.execute(text("SELECT id::text, priority FROM tasks"))).all())
    assert rows[run.task_id] == 5 and rows[child.child_task.task_id] == 3  # родитель ≥ 4 — ребёнку не выше 3

    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET priority = 2 WHERE id = :id"), {"id": uuid.UUID(run.task_id)})
    async with transaction(sessionmaker) as session:
        parent = await tasks.get_task_snapshot(session, run.task_id)
        low_child = await tasks.spawn_child(
            session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=parent.revision,
            child_request_id=uuid.uuid4(), role="researcher", goal="вторая дочерняя",
        )
    async with transaction(owner_sessionmaker) as session:
        low = (await session.execute(text("SELECT priority FROM tasks WHERE id = :id"), {"id": uuid.UUID(low_child.child_task.task_id)})).scalar_one()
    assert low == 2  # без повышения: снимок родителя


async def test_a_launcher_that_crashes_returns_the_task_to_the_queue_instead_of_leaving_it_starting(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    holder, lead = await leader(sessionmaker)
    crashing, fine = await enqueue(sessionmaker, owner_sessionmaker, (5, 30), (5, 10))

    class Crashing(FakeActuator):
        async def launch(self, started, candidate):
            if candidate.task_id == crashing:
                raise RuntimeError("исполнитель упал")
            return await super().launch(started, candidate)

    report = await orchestrator.dispatch_cycle(sessionmaker, lead, FakePlanner(), Crashing(sessionmaker))
    assert len(report.started) == 2  # цикл не оборван: следующая задача запущена
    assert await task_state(sessionmaker, crashing) == "queued" and await task_state(sessionmaker, fine) == "running"
