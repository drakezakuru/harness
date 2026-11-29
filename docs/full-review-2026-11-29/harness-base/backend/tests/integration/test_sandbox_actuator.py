import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import LeaderLease, Task
from swarmdeck.runtime.containers import ContainerCommandTimeout, ContainerRuntimeError
from swarmdeck.runtime.sandbox import SandboxActuator
from swarmdeck.services import leases, orchestrator, prompts, recovery, resources, tasks
from swarmdeck.services.planning import RolePlanner
from swarmdeck.testing.containers import FakeContainerRuntime
from swarmdeck.testing.hosts import prepare_host
from swarmdeck.wire.enums import TaskState

pytestmark = pytest.mark.pg
IMAGE = "registry.example/coder@sha256:" + "c" * 64
ADAPTER = "sha256:" + "d" * 64


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def create_coder_run(sessionmaker, goal="Изменить синтетический файл"):
    holder, owner = uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        session.add(LeaderLease(
            name="orchestrator", holder_id=holder, leader_epoch=7,
            expires_at=datetime.now(UTC) + timedelta(hours=1), revision=1,
        ))
        from swarmdeck.services import system

        await system.set_dispatch_ready(session, expected_revision=(await system.get_system_control(session)).revision, ready=True)
        await prepare_host(session)
        await prompts.seed_defaults(session, author_id=owner)
        await tasks.create_task(session, goal=goal, created_by=owner, role="coder")
    async with transaction(sessionmaker) as session:
        candidate = (await orchestrator.list_candidates(session))[0]
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER, supported_roles=frozenset({"coder"}))
    launch_spec = await planner.plan(candidate)
    assert launch_spec is not None
    async with transaction(sessionmaker) as session:
        started = await leases.start_task(
            session,
            candidate.task_id,
            expected_revision=candidate.revision,
            holder_id=holder,
            leader_epoch=7,
            prompt_bundle_id=launch_spec.prompt_bundle_id,
            adapter_digest=launch_spec.adapter_digest,
            capabilities=launch_spec.capabilities,
            policy_revision=launch_spec.policy_revision,
        )
    return started, candidate


def actuator(sessionmaker, runtime, workroot, **kwargs):
    return SandboxActuator(
        sessionmaker,
        runtime,
        image_digest=IMAGE,
        network="none",
        workroot=workroot,
        gateway_url="http://gateway:8000",
        **kwargs,
    )


def put_result(runtime, ref, started, *, outcome="completed", summary="Готово.", limitations=None, files=()):
    workdir = runtime.specs[ref].mounts[0].source
    for name in files:
        path = workdir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    (workdir / ".swarmdeck" / "result.json").write_text(
        json.dumps(
            {
                "run_id": started.run_id,
                "task_id": started.task_id,
                "outcome": outcome,
                "summary": summary,
                "limitations": limitations or [],
                "files": list(files),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


async def snapshot(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return await tasks.get_task_snapshot(session, task_id)


async def c12_lease(sessionmaker, run_id):
    async with transaction(sessionmaker) as session:
        return (await resources.list_leases(session, run_id=run_id, include_released=True))[0]


@pytest.mark.asyncio
async def test_launch_exit_result_finishes_once_and_releases_executor(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")

    outcome = await runner.launch(started, candidate)
    ref = runtime.specs.keys().__iter__().__next__()
    token = started.run_token
    workdir = runtime.specs[ref].mounts[0].source
    assert outcome.kind == "started"
    assert token.encode() not in b"".join(path.read_bytes() for path in workdir.rglob("*") if path.is_file())
    argv = runtime.argv[ref]
    assert argv.count(f"SWARMDECK_RUN_TOKEN={token}") == 1
    assert token not in [value for value in argv if not value.startswith("SWARMDECK_RUN_TOKEN=")]

    put_result(runtime, ref, started, files=("solution.py",))
    runtime.set_state(ref, "exited", 0)
    first = await runner.reap()
    second = await runner.reap()
    result = await snapshot(sessionmaker, started.task_id)
    lease = await c12_lease(sessionmaker, started.run_id)

    assert started.run_id in first["finished"]
    assert str(lease.resource_lease_id) in second["released"]
    assert result.state == TaskState.done.value and result.result_outcome == "completed"
    assert lease.state.value == "released"
    revision = lease.revision
    assert "failed" not in first
    assert not (await runner.reap())["released"]
    assert (await c12_lease(sessionmaker, started.run_id)).revision == revision


@pytest.mark.asyncio
async def test_exit_without_result_is_not_completed(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))
    runtime.set_state(ref, "exited", 0)

    await runner.reap()
    result = await snapshot(sessionmaker, started.task_id)
    assert result.state == TaskState.failed.value
    assert result.result_outcome == "failed"

@pytest.mark.asyncio
async def test_oom_fails_with_specific_reason(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "oom")
    assert (await runner.launch(started, candidate)).kind == "started"
    runtime.set_state(next(iter(runtime.specs)), "oom", 137)
    await runner.reap()
    failed = await snapshot(sessionmaker, started.task_id)
    async with transaction(sessionmaker) as session:
        task = await session.get(Task, uuid.UUID(started.task_id))
    assert failed.state == TaskState.failed.value
    assert task.result["reason"] == "Песочница завершилась из-за OOM."


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["foreign", "symlink", "huge", "malformed"])
async def test_corrupt_or_foreign_result_never_completes(sessionmaker, tmp_path, damage):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / damage)
    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))
    result_path = runtime.specs[ref].mounts[0].source / ".swarmdeck" / "result.json"
    if damage == "foreign":
        put_result(runtime, ref, started)
        value = json.loads(result_path.read_text(encoding="utf-8"))
        value["run_id"] = str(uuid.uuid4())
        result_path.write_text(json.dumps(value), encoding="utf-8")
    elif damage == "symlink":
        outside = tmp_path / f"{damage}-outside.json"
        outside.write_text('{"outcome":"completed"}', encoding="utf-8")
        result_path.symlink_to(outside)
    elif damage == "huge":
        result_path.write_text(" " * (128 * 1024 + 1), encoding="utf-8")
    else:
        result_path.write_text("not-json", encoding="utf-8")
    runtime.set_state(ref, "exited", 0)

    await runner.reap()
    result = await snapshot(sessionmaker, started.task_id)
    assert result.state == TaskState.failed.value
    assert result.result_outcome != "completed"


@pytest.mark.asyncio
async def test_stopping_run_kills_container_and_confirms_stop(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))
    async with transaction(sessionmaker) as session:
        await leases.revoke_lease(session, started.run_id)

    report = await runner.reap()
    state = await runtime.inspect(ref)
    result = await snapshot(sessionmaker, started.task_id)

    assert started.run_id in report["stopped"]
    assert state.status == "missing"
    assert result.state == TaskState.queued.value
    await runner.reap()
    assert (await c12_lease(sessionmaker, started.run_id)).state.value == "released"


@pytest.mark.asyncio
async def test_new_actuator_lists_and_kills_existing_run_container(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    original = actuator(sessionmaker, runtime, tmp_path / "work")
    assert (await original.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))

    after_restart = actuator(sessionmaker, runtime, tmp_path / "work")
    containers = await after_restart.list_containers()
    assert [(item.physical_ref, item.run_id) for item in containers] == [(ref, started.run_id)]
    assert await after_restart.kill(ref) is True
    assert (await runtime.inspect(ref)).status == "missing"


@pytest.mark.asyncio
async def test_runtime_refusal_is_not_started_and_releases_through_orchestrator_path(sessionmaker, tmp_path, monkeypatch):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime(start_error=ContainerRuntimeError("safe error"))
    runner = actuator(sessionmaker, runtime, tmp_path / "work")

    outcome = await runner.launch(started, candidate)
    before = await snapshot(sessionmaker, started.task_id)
    async with transaction(sessionmaker) as session:
        await leases.record_start_outcome(
            session,
            started.task_id,
            run_id=started.run_id,
            expected_revision=before.revision,
            outcome="not_started",
            reason=outcome.reason,
        )
    report = await runner.reap()
    lease = await c12_lease(sessionmaker, started.run_id)
    assert report["released"] == []
    assert lease.state.value == "releasing"
    async with transaction(sessionmaker) as session:
        leader = await session.get(LeaderLease, "orchestrator")
        assert leader is not None
        leadership = orchestrator.Leadership(leader.holder_id, leader.leader_epoch, leader.expires_at)

    stale = orchestrator.Leadership(uuid.uuid4(), leadership.leader_epoch, leadership.expires_at)
    assert await recovery.release_finished_leases(sessionmaker, stale, runner) == []
    with monkeypatch.context() as patch:
        patch.setattr(runner, "list_containers", AsyncMock(side_effect=RuntimeError("inventory unavailable")))
        assert await recovery.release_finished_leases(sessionmaker, leadership, runner) == []
    assert (await c12_lease(sessionmaker, started.run_id)).state.value == "releasing"

    released = await recovery.release_finished_leases(sessionmaker, leadership, runner)
    after = await snapshot(sessionmaker, started.task_id)
    lease = await c12_lease(sessionmaker, started.run_id)

    assert outcome.kind == "not_started"
    assert after.state == TaskState.queued.value
    assert lease.state.value == "released"
    assert released == [str(lease.resource_lease_id)]


@pytest.mark.asyncio
async def test_canary_file_and_logs_do_not_enter_result_or_argv(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))
    secret = "ghp_" + "a" * 35
    workdir = runtime.specs[ref].mounts[0].source
    (workdir / "notes.txt").write_text(secret, encoding="utf-8")
    runtime.logs[ref] = f"access_token={secret}"
    put_result(runtime, ref, started, files=("notes.txt",))
    runtime.set_state(ref, "exited", 0)

    safe_logs = await runtime.logs_tail(ref, 1024)
    argv = runtime.argv[ref]
    result_bytes = (workdir / ".swarmdeck/result.json").read_bytes()
    await runner.reap()
    async with transaction(sessionmaker) as session:
        stored_task = await session.get(Task, uuid.UUID(started.task_id))

    assert secret not in safe_logs
    assert secret.encode() not in result_bytes
    assert all(secret not in value for value in argv)
    assert secret not in json.dumps(stored_task.result, ensure_ascii=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_run_id", ["../outside", "/tmp/outside"])
async def test_invalid_run_id_cannot_escape_workroot(sessionmaker, tmp_path, bad_run_id):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    tampered = type(started)(
        task_id=started.task_id, run_id=bad_run_id, lease_id=started.lease_id,
        run_epoch=started.run_epoch, lease_expires_at=started.lease_expires_at, run_token=started.run_token,
    )

    outcome = await runner.launch(tampered, candidate)

    assert outcome.kind == "not_started"
    assert not runtime.specs
    assert list((tmp_path / "work").glob("*")) == []


@pytest.mark.asyncio
async def test_oom_creates_exactly_one_automatic_retry_and_the_retry_does_not_chain(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "oom-retry")
    assert (await runner.launch(started, candidate)).kind == "started"
    runtime.set_state(next(iter(runtime.specs)), "oom", 137)
    await runner.reap()
    async with transaction(sessionmaker) as session:
        retries = list(await session.scalars(select(Task).where(Task.retry_of == uuid.UUID(started.task_id))))
    assert len(retries) == 1
    retry = retries[0]
    assert retry.state == TaskState.queued.value and retry.role == "coder" and retry.params["oom_retried"] is True
    async with transaction(sessionmaker) as session:
        await SandboxActuator._retry_after_oom(session, retry.id)  # повтор сам помечен: второй автоматический не создаётся
        assert not list(await session.scalars(select(Task).where(Task.retry_of == retry.id)))


@pytest.mark.asyncio
async def test_renew_heartbeats_a_live_container_so_a_long_task_keeps_its_lease_and_becomes_running(sessionmaker, tmp_path):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "long")
    assert (await runner.launch(started, candidate)).kind == "started"
    assert (await snapshot(sessionmaker, started.task_id)).state == TaskState.starting.value
    async with transaction(sessionmaker) as session:  # lease почти истёк: без heartbeat итог принять уже не удастся
        await session.execute(text("UPDATE agent_runs SET expires_at = now() + interval '3 seconds' WHERE run_id = :id"), {"id": started.run_id})

    await runner.renew()

    assert (await snapshot(sessionmaker, started.task_id)).state == TaskState.running.value
    async with transaction(sessionmaker) as session:
        left = await session.scalar(text("SELECT extract(epoch FROM expires_at - now()) FROM agent_runs WHERE run_id = :id"), {"id": started.run_id})
    assert left > 30
    ref = next(iter(runtime.specs))
    put_result(runtime, ref, started, files=("a.py",))
    runtime.set_state(ref, "exited", 0)
    assert started.run_id in (await runner.reap())["finished"]


class LostReply(FakeContainerRuntime):
    """`docker run` отвечает таймаутом; контейнер при этом мог создаться (`created`) или нет; инвентарь может быть недоступен."""

    created = False
    inventory_down = False

    async def start(self, spec):
        if self.created:
            await super().start(spec)
        raise ContainerCommandTimeout("ответ потерян")

    async def list_by_label(self, label):
        if self.inventory_down:
            raise ContainerRuntimeError("инвентарь недоступен")
        return await super().list_by_label(label)


@pytest.mark.asyncio
@pytest.mark.parametrize(("created", "inventory_down", "expected"), [(False, False, "not_started"), (True, False, "started"), (False, True, "unknown")])
async def test_a_lost_start_reply_is_settled_by_the_inventory_and_unknown_only_when_it_is_unreadable(sessionmaker, tmp_path, created, inventory_down, expected):
    started, candidate = await create_coder_run(sessionmaker)
    runtime = LostReply()
    runtime.created, runtime.inventory_down = created, inventory_down
    outcome = await actuator(sessionmaker, runtime, tmp_path / f"lost-{created}-{inventory_down}").launch(started, candidate)
    assert outcome.kind == expected
    if expected == "started":
        lease = await c12_lease(sessionmaker, started.run_id)
        assert lease.state.value == "active" and lease.physical_ref == next(iter(runtime.specs))


async def patches_of(sessionmaker):
    from swarmdeck.core.models.patches import PatchRow

    async with transaction(sessionmaker) as session:
        return list((await session.execute(select(PatchRow))).scalars())


async def run_with_seed(sessionmaker, tmp_path, *, goal, outcome="completed", change=True, exit_code=0):
    seed = tmp_path / "seeds" / "demo"
    (seed / "pkg").mkdir(parents=True)
    (seed / "pkg" / "mod.py").write_text("keep\nold\n", encoding="utf-8")
    started, candidate = await create_coder_run(sessionmaker, goal)
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    assert (await runner.launch(started, candidate)).kind == "started"
    ref = next(iter(runtime.specs))
    workdir = runtime.specs[ref].mounts[0].source
    if change:
        (workdir / "pkg").mkdir(exist_ok=True)  # без @seed заготовка не скопирована
        (workdir / "pkg" / "mod.py").write_text("keep\nnew\n", encoding="utf-8")
        (workdir / "pkg" / "added.py").write_text("print('hi')\n", encoding="utf-8")
    put_result(runtime, ref, started, outcome=outcome, summary="Исправил модуль.\nПодробности ниже.", files=("pkg/mod.py",))
    runtime.set_state(ref, "exited", exit_code)
    await runner.reap()
    return started


async def test_a_coder_result_on_a_seed_becomes_one_proposed_patch_for_the_owner(sessionmaker, tmp_path):
    started = await run_with_seed(sessionmaker, tmp_path, goal="@seed: demo\nИсправить модуль")
    (patch,) = await patches_of(sessionmaker)
    assert patch.state == "proposed" and patch.base_label == "seed:demo" and patch.summary == "Исправил модуль."
    assert str(patch.task_id) == started.task_id and str(patch.run_id) == started.run_id
    assert sorted(f["path"] for f in patch.files) == ["pkg/added.py", "pkg/mod.py"] and (patch.additions, patch.deletions) == (2, 1)
    assert "-old" in patch.diff_text and "+new" in patch.diff_text and ".swarmdeck" not in patch.diff_text  # служебные файлы запуска в патч не входят


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [({"goal": "Исправить модуль без заготовки"}, "нет @seed"), ({"goal": "@seed: demo\nЦель", "change": False}, "кодер ничего не менял"),
     ({"goal": "@seed: demo\nЦель", "outcome": "failed", "exit_code": 1}, "запуск не удался")],
)
async def test_no_patch_is_proposed_without_a_seed_without_changes_or_after_a_failure(sessionmaker, tmp_path, kwargs, why):
    await run_with_seed(sessionmaker, tmp_path, **kwargs)
    assert await patches_of(sessionmaker) == [], why


async def test_a_change_to_a_protected_path_gives_no_patch_but_the_run_still_finishes(sessionmaker, tmp_path):
    seed = tmp_path / "seeds" / "demo"
    (seed / "dontdo").mkdir(parents=True)
    (seed / "dontdo" / "guard.py").write_text("keep\n", encoding="utf-8")
    started, candidate = await create_coder_run(sessionmaker, "@seed: demo\nЦель")
    runtime = FakeContainerRuntime()
    runner = actuator(sessionmaker, runtime, tmp_path / "work")
    await runner.launch(started, candidate)
    ref = next(iter(runtime.specs))
    (runtime.specs[ref].mounts[0].source / "dontdo" / "guard.py").write_text("changed\n", encoding="utf-8")
    put_result(runtime, ref, started, files=("dontdo/guard.py",))
    runtime.set_state(ref, "exited", 0)
    await runner.reap()
    assert await patches_of(sessionmaker) == []  # барьер B17 не пускает правку охраны
    assert (await snapshot(sessionmaker, started.task_id)).result_outcome == "completed"
