"""Рабочий цикл + actuator «в процессе»: от очереди до готовой задачи, отмена, перезапуск процесса (PostgreSQL, подставная модель)."""

import asyncio
import uuid

import pytest
from sqlalchemy import text
from test_agent_runtime import PRODUCER, Resolver, Web, j
from test_orchestrator import boot

from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.core.db import transaction
from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.worker import Worker
from swarmdeck.services import prompts, resources, tasks
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.planning import RolePlanner
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.factories import digest
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)
ADAPTER = digest("loop-adapter")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Models:
    """Подставная модель: ответы по задаче; `block` — модель «думает» до сигнала."""

    def __init__(self):
        self.scripts: dict[str, list[str]] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.calls = 0

    def chat_for(self, goal):
        async def chat(messages):
            self.calls += 1
            gate = self.gates.get(goal)
            if gate is not None:
                await gate.wait()
            return self.scripts[goal].pop(0)

        return chat


def journaled(sessionmaker, factory):
    def wrapped(started, task, bootstrap):
        return JournalingPort(factory(started, task, bootstrap), sessionmaker, task_id=task.id, run_id=uuid.UUID(started.run_id))

    return wrapped


def build(sessionmaker, tmp_path, models, *, holder=None, supported=frozenset({"researcher", "finder"})):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=Web())

    def port_factory(started, task, bootstrap):
        return ServicePort(
            sessionmaker, task_id=task.id, run_id=uuid.UUID(started.run_id), run_token=started.run_token, owner_id=task.created_by,
            capabilities=tuple(bootstrap.capabilities),
            chat_fn=models.chat_for(task.goal), storage=storage, producer_id=PRODUCER, tools=tools,
        )

    actuator = InProcessActuator(sessionmaker, journaled(sessionmaker, port_factory))
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER, supported_roles=supported)
    return Worker(sessionmaker, planner, actuator, holder_id=holder), actuator


async def make_task(sessionmaker, goal, role="researcher"):
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal=goal, created_by=OWNER, role=role)
    return created.task_id


async def state(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return await tasks.get_task_snapshot(session, task_id)


async def pass_the_retry_pause(owner_sessionmaker):
    """Перевыдача после потери аренды идёт с паузой backoff: в тесте прокручиваем её, а не спим минуту."""
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET retry_after = now() - interval '1 second' WHERE retry_after > now()"))


async def settle(worker, rounds=6):
    for _ in range(rounds):
        await worker.tick()
        await asyncio.sleep(0.05)


async def prepare(sessionmaker):
    await boot(sessionmaker)
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)


async def test_a_queued_task_runs_to_completion_through_the_worker_and_its_slot_is_released(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    models.scripts["найти кредиты"] = [j(action="fetch", url="https://acme.example/free"), j(action="finish", outcome="completed", summary="готово", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker, actuator = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "найти кредиты")
    first = await worker.tick()
    assert first.leader and first.started == 1
    await settle(worker)
    snap = await state(sessionmaker, task)
    assert snap.state.value == "done" and snap.result_outcome.value == "completed"
    async with transaction(sessionmaker) as session:
        assert await resources.list_leases(session) == []  # место освобождено после подтверждения
    assert models.calls == 2


async def test_a_goal_the_api_accepts_is_a_goal_the_agent_can_start_with(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    goal = "найти кредиты. " * 700  # около 19 КиБ в UTF-8: больше прежнего предела запуска (8 КиБ), меньше предела создания задачи (32 КиБ)
    models = Models()
    models.scripts[goal] = [j(action="finish", outcome="completed", summary="готово", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, goal)
    await settle(worker)
    assert (await state(sessionmaker, task)).state.value == "done" and models.calls == 1


async def test_data_that_never_passes_the_launch_check_fails_the_task_instead_of_requeueing_it_forever(sessionmaker, tmp_path, monkeypatch):
    from swarmdeck.runtime import actuator as actuator_module
    from swarmdeck.wire.errors import ErrorCode, SwarmError

    await prepare(sessionmaker)

    def reject(raw):
        raise SwarmError(ErrorCode.validation_error)

    monkeypatch.setattr(actuator_module, "parse_bootstrap", reject)
    worker, _ = build(sessionmaker, tmp_path, Models())
    task = await make_task(sessionmaker, "любая цель")
    await settle(worker, 4)
    assert (await state(sessionmaker, task)).state.value == "failed"


async def test_a_bootstrap_for_another_task_is_refused_before_the_first_model_call(sessionmaker, tmp_path, monkeypatch):
    """T-17: verify_bootstrap работает в рантайме — тело про чужую задачу не доходит до порта и модели."""
    from swarmdeck.runtime import actuator as actuator_module

    await prepare(sessionmaker)
    real_parse = actuator_module.parse_bootstrap
    monkeypatch.setattr(
        actuator_module, "parse_bootstrap",
        lambda raw: real_parse(raw).model_copy(update={"task_id": str(uuid.UUID(int=999))}),
    )
    models = Models()
    models.scripts["чужая задача"] = []
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "чужая задача")
    await settle(worker, 4)
    assert models.calls == 0  # до первого обращения к модели
    assert (await state(sessionmaker, task)).state.value == "failed"


async def test_roles_without_a_sandbox_stay_queued_and_prompts_are_required(sessionmaker, tmp_path):
    await boot(sessionmaker)  # промптов нет
    models = Models()
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "без промптов")
    await settle(worker, 2)
    assert (await state(sessionmaker, task)).state.value == "queued" and models.calls == 0
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    coder = await make_task(sessionmaker, "написать код", role="coder")
    await settle(worker, 2)
    assert (await state(sessionmaker, coder)).state.value == "queued"  # исполнить нечем: песочницы нет


async def test_cancel_stops_the_loop_confirms_the_stop_and_frees_the_slot(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    models.gates["долгая"] = asyncio.Event()
    models.scripts["долгая"] = [j(action="finish", outcome="completed", summary="поздно", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker, actuator = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "долгая")
    await worker.tick()
    await asyncio.sleep(0.05)
    assert (await state(sessionmaker, task)).state.value in ("starting", "running")
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, task)
        await tasks.cancel_task(session, task, expected_revision=snap.revision)
    await settle(worker, 3)
    assert (await state(sessionmaker, task)).state.value == "cancelled"
    assert await actuator.list_containers() == []
    async with transaction(sessionmaker) as session:
        assert await resources.list_leases(session) == []


async def test_after_a_process_restart_the_lost_run_is_requeued_and_started_again(sessionmaker, owner_sessionmaker, tmp_path):
    await prepare(sessionmaker)
    holder = uuid.uuid4()
    models = Models()
    models.gates["переживёт"] = asyncio.Event()
    models.scripts["переживёт"] = [j(action="finish", outcome="completed", summary="первый", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker_a, actuator_a = build(sessionmaker, tmp_path, models, holder=holder)
    task = await make_task(sessionmaker, "переживёт")
    await worker_a.tick()
    await asyncio.sleep(0.05)
    await actuator_a.shutdown()  # процесс «умер»: цикл пропал, а lease и run в БД остались
    assert (await state(sessionmaker, task)).state.value in ("starting", "running")

    models2 = Models()
    models2.scripts["переживёт"] = [j(action="finish", outcome="completed", summary="второй", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker_b, _ = build(sessionmaker, tmp_path, models2, holder=holder)  # новый процесс того же лидера
    report = await worker_b.tick()
    assert any("recovery: requeued=1" in n for n in report.notes)
    await pass_the_retry_pause(owner_sessionmaker)
    await settle(worker_b)
    snap = await state(sessionmaker, task)
    assert snap.state.value == "done" and models2.calls == 1


async def test_a_loop_error_while_the_process_is_shutting_down_leaves_the_run_for_recovery(sessionmaker, owner_sessionmaker, tmp_path):
    await prepare(sessionmaker)
    closing = False
    holder = uuid.uuid4()
    models = Models()
    models.gates["выход"] = asyncio.Event()
    worker_a, actuator_a = build(sessionmaker, tmp_path, models, holder=holder)
    actuator_a._closing = lambda: closing
    original = models.chat_for("выход")

    async def interrupted(messages):
        try:
            return await original(messages)
        finally:
            raise SwarmError(ErrorCode.dependency_unavailable)  # так шлюз обрывает идущий вызов при выходе

    models.chat_for = lambda goal: interrupted
    task = await make_task(sessionmaker, "выход")
    await worker_a.tick()
    await asyncio.sleep(0.05)
    closing = True
    models.gates["выход"].set()
    await asyncio.sleep(0.1)
    assert (await state(sessionmaker, task)).state.value in ("starting", "running")  # не failed

    models2 = Models()
    models2.scripts["выход"] = [j(action="finish", outcome="completed", summary="после рестарта", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker_b, _ = build(sessionmaker, tmp_path, models2, holder=holder)
    report = await worker_b.tick()
    assert any("recovery: requeued=1" in n for n in report.notes)
    await pass_the_retry_pause(owner_sessionmaker)
    await settle(worker_b)
    assert (await state(sessionmaker, task)).state.value == "done"


async def test_only_one_process_leads(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    first, _ = build(sessionmaker, tmp_path, models)
    second, _ = build(sessionmaker, tmp_path, models)
    assert (await first.tick()).leader is True
    assert (await second.tick()).leader is False


async def test_a_crashing_loop_fails_the_task_honestly(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    models = Models()
    models.scripts["упадёт"] = []  # pop из пустого списка → исключение внутри цикла
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "упадёт")
    await settle(worker)
    snap = await state(sessionmaker, task)
    assert snap.state.value == "failed" and snap.result_outcome.value == "failed"


async def test_every_run_leaves_a_session_journal_without_bodies(sessionmaker, owner_sessionmaker, tmp_path):
    from sqlalchemy import text

    await prepare(sessionmaker)
    models = Models()
    models.scripts["журнал"] = [j(action="fetch", url="https://acme.example/free?key=hunter2"), j(action="finish", outcome="completed", summary="готово", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)]
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "журнал")
    await settle(worker)
    async with transaction(owner_sessionmaker) as session:
        rows = (await session.execute(text("SELECT kind, summary FROM journal_entries ORDER BY seq"))).all()
        done = (await session.execute(text("SELECT outcome, finished_at IS NOT NULL FROM session_runs"))).one()
    kinds = [r.kind for r in rows]
    assert kinds == [
        "llm_request", "llm_response", "decision", "tool_call", "tool_result", "decision",
        "llm_request", "llm_response", "decision", "decision", "decision", "decision",  # intent, verify, завершение, step_result
    ]
    blob = " ".join(r.summary for r in rows)
    assert "acme.example" in blob and "hunter2" not in blob and "Кредиты" not in blob  # хост без query, тела страниц нет
    assert tuple(done) == ("completed", True) and (await state(sessionmaker, task)).state.value == "done"


class SweepingBrowser:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def sweep_expired(self):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else 0
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_leader_tick_closes_expired_browser_sessions_on_a_timer_and_survives_a_failure(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    worker, _ = build(sessionmaker, tmp_path, Models())
    browser = SweepingBrowser(2, RuntimeError("renderer gone"), 1)
    worker._browser = browser
    first = await worker.tick()
    assert browser.calls == 1 and "browser sessions expired: 2" in first.notes
    await worker.tick()
    assert browser.calls == 1  # интервал ещё не прошёл
    worker._browser_swept -= 31
    assert (await worker.tick()).leader and browser.calls == 2  # сбой не валит проход
    worker._browser_swept -= 31
    assert "browser sessions expired: 1" in (await worker.tick()).notes


async def test_a_run_over_its_role_time_limit_fails_instead_of_hanging(sessionmaker, tmp_path, monkeypatch):
    await prepare(sessionmaker)
    models = Models()
    models.scripts["завис"] = []
    models.gates["завис"] = asyncio.Event()  # модель «думает» вечно
    from swarmdeck.runtime import actuator as actuator_module

    monkeypatch.setitem(actuator_module.ROLE_MAX_SECONDS, "researcher", 0.3)
    worker, _ = build(sessionmaker, tmp_path, models)
    task = await make_task(sessionmaker, "завис")
    for _ in range(12):
        await worker.tick()
        await asyncio.sleep(0.1)
    snap = await state(sessionmaker, task)
    assert snap.state.value == "failed" and snap.result_outcome.value == "failed"
