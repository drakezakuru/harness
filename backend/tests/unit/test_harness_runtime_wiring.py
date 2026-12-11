"""B1 wiring без БД: composition root, planner, composite, orchestrator (реальные классы, подставных SQL нет)."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from swarmdeck import serve as serve_module
from swarmdeck.config import ConfigError, load_settings
from swarmdeck.runtime.composite import CompositeActuator
from swarmdeck.runtime.worker import Worker
from swarmdeck.serve import Runtime
from swarmdeck.services import harness_runtime, orchestrator, planning
from swarmdeck.services.orchestrator import Candidate, LaunchNotStarted, LaunchOutcome, LaunchSpec
from swarmdeck.wire.c01_lease import StartedTaskRun
from tests.unit.test_serve_wiring import env, secret


def worker_env(tmp_path, **extra):
    return env(
        tmp_path, SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart",
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32),
        SWARMDECK_ARTIFACT_DIR=str(tmp_path / "artifacts"), SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()), **extra)


def harness_env(tmp_path):
    return worker_env(tmp_path, SWARMDECK_HARNESS_RUNTIME="1", SWARMDECK_HARNESS_STORE_DIR=str(tmp_path / "store"),
                      SWARMDECK_HARNESS_RUNS_DIR=str(tmp_path / "runs"))


def test_runtime_is_opt_in_and_default_worker_has_no_harness(tmp_path, monkeypatch):
    monkeypatch.setattr(serve_module, "create_app", lambda *a, **k: SimpleNamespace(state=SimpleNamespace()))
    runtime = Runtime(load_settings(worker_env(tmp_path)))
    assert not isinstance(runtime.worker._actuator, CompositeActuator) or runtime.worker._actuator.harness is None
    assert runtime.worker._planner._harness_digest is None
    assert getattr(runtime.worker._actuator, "supports_harness", False) is False


def test_default_settings_leave_harness_execution_and_check_capabilities_unavailable(tmp_path, monkeypatch):
    from swarmdeck.api.routes.harness_operations import _executor
    from swarmdeck.services.harness_operations import OperationsExecutor

    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(serve_module, "create_app", lambda *a, **k: app)

    def unexpected_construction(*args, **kwargs):
        pytest.fail("default settings must not construct a harness execution capability")

    monkeypatch.setattr(Runtime, "_build_harness", unexpected_construction)
    monkeypatch.setattr(OperationsExecutor, "__init__", unexpected_construction)
    settings = load_settings(worker_env(tmp_path))
    assert settings.harness_runtime is False
    assert settings.harness_store_dir is None
    assert settings.harness_runs_dir is None
    runtime = Runtime(settings)
    assert runtime.worker._planner._harness_digest is None
    assert not getattr(runtime.worker._actuator, "supports_harness", False)
    assert runtime.operations is None
    assert not hasattr(app.state, "harness_workspace_store")
    assert not hasattr(app.state, "harness_operations")
    executor = _executor(SimpleNamespace(app=app))
    assert executor is None
    assert not bool(executor and executor.supports_checks)


def test_opt_in_builds_real_harness_actuator_in_the_composite(tmp_path, monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(serve_module, "create_app", lambda *a, **k: app)
    runtime = Runtime(load_settings(harness_env(tmp_path)))
    actuator = runtime.worker._actuator
    assert isinstance(actuator, CompositeActuator) and actuator.supports_harness
    assert type(actuator.harness).__name__ == "HarnessActuator" and actuator.harness._gateway is runtime.gateway
    assert runtime.worker._planner._harness_digest == harness_runtime.ADAPTER_DIGEST
    assert app.state.harness_workspace_store.root == tmp_path / "store"  # один корень для реестра и результатов
    assert (tmp_path / "runs").is_dir() and (tmp_path / "runs").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("bad", [
    {"SWARMDECK_HARNESS_RUNS_DIR": None},
    {"SWARMDECK_HARNESS_STORE_DIR": None},
    {"SWARMDECK_HARNESS_RUNS_DIR": "relative/runs"},
    {"SWARMDECK_HARNESS_RUNS_DIR": "{tmp}/store/inside"},
    {"SWARMDECK_WORKER": ""},
])
def test_config_rejects_unsafe_harness_settings(tmp_path, bad):
    config = dict(harness_env(tmp_path))
    for key, value in bad.items():
        if value is None:
            config.pop(key)
        else:
            config[key] = value.replace("{tmp}", str(tmp_path))
    with pytest.raises(ConfigError):
        load_settings(config)


def test_harness_settings_without_opt_in_change_nothing(tmp_path):
    settings = load_settings(worker_env(tmp_path, SWARMDECK_HARNESS_STORE_DIR=str(tmp_path / "s")))
    assert settings.harness_runtime is False and settings.harness_store_dir == str(tmp_path / "s")


# ---- планировщик ------------------------------------------------------------------------------------------------

def test_harness_capabilities_grant_spawn_but_never_sandbox_or_patches():
    for role in ("coder", "researcher", "reviewer", "implementer", "qa-engineer", "security-auditor", "finder", "auto"):
        caps = harness_runtime.harness_capabilities(role, important=True, ceiling=None)
        assert caps is not None and "task.control" in caps and "llm.paid" in caps
        assert not set(caps) & harness_runtime.WITHHELD
    for role in ("browser", "claim", "verify", "nonexistent"):
        assert harness_runtime.harness_capabilities(role, important=False, ceiling=None) is None
    assert harness_runtime.harness_capabilities("coder", important=False, ceiling=["llm.free"]) is None  # потолок без task.control


async def test_planner_without_adapter_keeps_harness_in_queue(monkeypatch):
    task = SimpleNamespace(id=uuid.uuid4(), params={"harness_v1": {}}, role="coder", important=False)

    @asynccontextmanager
    async def transaction(_):
        yield SimpleNamespace(get=AsyncMock(return_value=task))
    monkeypatch.setattr(planning, "transaction", transaction)
    planner = planning.RolePlanner(object(), adapter_digest="sha256:" + "a" * 64)
    assert await planner.plan(SimpleNamespace(task_id=str(task.id))) is None


async def test_planner_with_adapter_returns_harness_spec_with_server_caps(monkeypatch):
    task = SimpleNamespace(id=uuid.uuid4(), params={"harness_v1": {}}, role="coder", important=False)

    @asynccontextmanager
    async def transaction(_):
        yield SimpleNamespace(get=AsyncMock(return_value=task))
    monkeypatch.setattr(planning, "transaction", transaction)
    bundle = SimpleNamespace(bundle_id=str(uuid.uuid4()))
    monkeypatch.setattr(planning.prompts, "resolve_bundle", AsyncMock(return_value=bundle))
    monkeypatch.setattr(planning.RolePlanner, "_pinned", AsyncMock(return_value=None))
    monkeypatch.setattr(harness_runtime, "has_unreconciled_run", AsyncMock(return_value=False))
    planner = planning.RolePlanner(object(), adapter_digest="sha256:" + "a" * 64,
                                   harness_adapter_digest=harness_runtime.ADAPTER_DIGEST)
    spec = await planner.plan(SimpleNamespace(task_id=str(task.id)))
    monkeypatch.setattr(harness_runtime, "has_unreconciled_run", AsyncMock(return_value=True))
    assert await planner.plan(SimpleNamespace(task_id=str(task.id))) is None  # прежний запуск не сверен: новых run нет
    monkeypatch.setattr(harness_runtime, "has_unreconciled_run", AsyncMock(return_value=False))
    assert spec.execution == "harness" and spec.adapter_digest == harness_runtime.ADAPTER_DIGEST
    assert "children.spawn" in spec.capabilities and "sandbox.exec" not in spec.capabilities
    task.role = "browser"
    assert await planner.plan(SimpleNamespace(task_id=str(task.id))) is None  # исполнить нечем: остаётся в очереди


# ---- маршрутизация CompositeActuator ----------------------------------------------------------------------------

class Part:
    def __init__(self, name):
        self.name, self.launched = name, []
        self.live = []

    async def launch(self, started, candidate):
        self.launched.append(candidate.task_id)
        return self.name

    async def reap(self):
        return {"stopped": [], "released": [], "finished": []}

    async def renew(self):
        return 0

    def live_run_ids(self):
        return self.live

    async def shutdown(self):
        pass

    async def list_containers(self):
        return []

    async def kill(self, ref):
        return True

    async def pending_stop(self):
        return set()


LEAD = SimpleNamespace(holder_id=uuid.uuid4(), leader_epoch=1)


def cand(role, execution):
    return Candidate(str(uuid.uuid4()), "1", role, 5, 5, datetime.now(UTC), execution)


@pytest.mark.parametrize("role", ["coder", "researcher", "lead"])
async def test_harness_execution_routes_only_to_the_harness_actuator(role):
    inproc, box, harness = Part("inproc"), Part("sandbox"), Part("harness")
    composite = CompositeActuator(inproc, box, harness)
    assert await composite.launch(None, cand(role, "harness")) == "harness"
    assert not inproc.launched and not box.launched
    assert await composite.launch(None, cand("researcher", "default")) == "inproc"
    assert len(harness.launched) == 1


async def test_composite_without_harness_refuses_before_any_runtime():
    inproc = Part("inproc")
    composite = CompositeActuator(inproc, None)
    outcome = await composite.launch(None, cand("coder", "harness"))
    assert outcome.kind == "not_started" and not inproc.launched and composite.supports_harness is False


async def test_harness_pending_thread_blocks_in_process_stop_confirmation():
    inproc, harness = Part("inproc"), Part("harness")
    calls = []

    async def reap():
        calls.append("inproc")
        return {"stopped": ["x"], "released": [], "finished": []}
    inproc.reap = reap

    async def pending():
        return {"run"}
    harness.pending_stop = pending
    composite = CompositeActuator(inproc, None, harness)
    assert (await composite.reap())["stopped"] == [] and calls == []
    harness.pending_stop = AsyncMock(return_value=set())
    assert (await composite.reap())["stopped"] == ["x"] and calls == ["inproc"]


async def test_live_runs_and_inventory_include_the_harness_part():
    inproc, harness = Part("inproc"), Part("harness")
    inproc.live, harness.live = ["a"], ["b"]
    composite = CompositeActuator(inproc, None, harness)
    assert composite.live_run_ids() == ["a", "b"]
    assert await composite.kill("harness:" + "b") is True
    assert await CompositeActuator(inproc, None).kill("harness:b") is False


# ---- оркестратор ------------------------------------------------------------------------------------------------

def stub_dispatch(monkeypatch, candidate, launcher, *, persisted):
    @asynccontextmanager
    async def transaction(_):
        yield object()
    task_id = uuid.UUID(candidate.task_id)
    listing = AsyncMock(return_value=[candidate])
    monkeypatch.setattr(orchestrator, "transaction", transaction)
    monkeypatch.setattr(orchestrator, "_closed_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(orchestrator, "list_candidates", listing)
    monkeypatch.setattr(orchestrator.preemption, "preempt_cycle", AsyncMock(return_value=SimpleNamespace(preempted=[])))
    from swarmdeck.services import tasks
    monkeypatch.setattr(tasks, "_lock_control", AsyncMock())
    monkeypatch.setattr(tasks, "_lock_task_tree", AsyncMock(return_value=(None, {task_id: SimpleNamespace(params=persisted)})))
    started = StartedTaskRun(candidate.task_id, str(uuid.uuid4()), str(uuid.uuid4()), "1", "t", "tok")
    monkeypatch.setattr(orchestrator.leases, "start_task", AsyncMock(return_value=started))
    recorded = AsyncMock()
    monkeypatch.setattr(orchestrator, "_record_failed_launch", recorded)
    return listing, recorded


async def test_dispatch_lists_harness_candidates_only_for_a_harness_capable_launcher(monkeypatch):
    candidate = cand("coder", "harness")
    listing, _ = stub_dispatch(monkeypatch, candidate, None, persisted={"harness_v1": {"execution": "harness"}})
    planner = SimpleNamespace(plan=AsyncMock(return_value=LaunchSpec(uuid.uuid4(), "sha256:" + "a" * 64, (), 1, "harness")))
    plain = SimpleNamespace(launch=AsyncMock())
    report = await orchestrator.dispatch_cycle(object(), LEAD, planner, plain)
    assert report.skipped == 1 and not report.started and listing.call_args.kwargs.get("include_harness") is None
    plain.launch.assert_not_called()
    capable = SimpleNamespace(launch=AsyncMock(return_value=LaunchOutcome("started")), supports_harness=True)
    report = await orchestrator.dispatch_cycle(object(), LEAD, planner, capable)
    assert len(report.started) == 1 and listing.call_args.kwargs["include_harness"] is True
    capable.launch.assert_awaited_once()


async def test_dispatch_requires_persisted_discriminator_to_match_plan(monkeypatch):
    candidate = cand("coder", "harness")
    stub_dispatch(monkeypatch, candidate, None, persisted={})  # в БД задача уже не harness: гонка/подмена
    planner = SimpleNamespace(plan=AsyncMock(return_value=LaunchSpec(uuid.uuid4(), "sha256:" + "a" * 64, (), 1, "harness")))
    capable = SimpleNamespace(launch=AsyncMock(), supports_harness=True)
    report = await orchestrator.dispatch_cycle(object(), LEAD, planner, capable)
    assert report.skipped == 1 and not report.started
    capable.launch.assert_not_called()


@pytest.mark.parametrize("exc,expected", [
    (RuntimeError("boom"), "unknown"), (TimeoutError(), "unknown"), (LaunchNotStarted(), "not_started"),
])
async def test_launcher_exception_after_possible_effect_is_unknown_for_harness(monkeypatch, exc, expected):
    candidate = cand("coder", "harness")
    _, recorded = stub_dispatch(monkeypatch, candidate, None, persisted={"harness_v1": {"execution": "harness"}})
    planner = SimpleNamespace(plan=AsyncMock(return_value=LaunchSpec(uuid.uuid4(), "sha256:" + "a" * 64, (), 1, "harness")))
    launcher = SimpleNamespace(launch=AsyncMock(side_effect=exc), supports_harness=True)
    report = await orchestrator.dispatch_cycle(object(), LEAD, planner, launcher)
    (outcome,) = report.outcomes.values()
    assert outcome.kind == expected
    assert (outcome.operation_id is not None) == (expected == "unknown")
    recorded.assert_awaited_once()
    assert "boom" not in (outcome.reason or "")


async def test_default_launcher_exception_stays_not_started(monkeypatch):
    candidate = cand("researcher", "default")
    _, recorded = stub_dispatch(monkeypatch, candidate, None, persisted={})
    planner = SimpleNamespace(plan=AsyncMock(return_value=LaunchSpec(uuid.uuid4(), "sha256:" + "a" * 64, ("task.control",))))
    launcher = SimpleNamespace(launch=AsyncMock(side_effect=RuntimeError("x")))
    report = await orchestrator.dispatch_cycle(object(), LEAD, planner, launcher)
    assert next(iter(report.outcomes.values())).kind == "not_started"


def test_worker_keeps_composite_sandbox_attribute_for_the_stop_participant():
    composite = CompositeActuator(Part("inproc"), None, Part("harness"))
    worker = Worker(object(), object(), composite)
    assert worker.stop_participant is not None


async def test_harness_actuator_run_coder_passes_ultra_and_fail_closed_confirm(tmp_path, monkeypatch):
    import swarmdeck.runtime.harness as hr
    from swarmdeck.runtime.harness import HarnessActuator, _Live

    actuator = HarnessActuator(object(), object(), SimpleNamespace(root=tmp_path / "store"), tmp_path / "runs", object())
    run_id = uuid.uuid4()
    task_id = uuid.uuid4()
    started = SimpleNamespace(run_id=run_id, run_token="tok")
    prepared = SimpleNamespace(
        task_id=task_id,
        run_id=run_id,
        goal="write hello.py",
        role="coder",
        limits=SimpleNamespace(steps=8, tokens=None, seconds=None, cycles=None),
        bootstrap=SimpleNamespace(capabilities=("task.control", "files.write")),
    )
    run_dir = tmp_path / "runs" / str(task_id) / "attempt-1"
    (run_dir / "work").mkdir(parents=True)
    (run_dir / "session").mkdir(parents=True)
    auth = SimpleNamespace(capability_refs=("task.control", "files.write"))

    emitted = []
    captured = {}

    async def fake_beating(*_a, **_kw):
        return None

    async def fake_sync(*_a, **_kw):
        return 0

    async def fake_publish(*_a, **_kw):
        return None

    def fake_emit(self, seq, kind, summary, *, source="runtime"):
        emitted.append((seq, kind, summary, source))

    def fake_run_server_task(**kwargs):
        captured.update(kwargs)
        assert kwargs["approval_mode"] == "ultra"
        assert kwargs["allow_write"] is True
        assert kwargs["max_steps"] == 8
        assert callable(kwargs["confirm"])
        assert kwargs["confirm"]("write", "outside workspace") is False
        return SimpleNamespace(stop_reason="finished", partial=False, summary="ok")

    monkeypatch.setattr(actuator, "_beating", fake_beating)
    monkeypatch.setattr(actuator, "_publish", fake_publish)
    monkeypatch.setattr(actuator, "_chat_bridge", lambda *_a, **_kw: lambda *_m: None)
    monkeypatch.setattr(hr.harness_control, "sync_session_log", fake_sync)
    monkeypatch.setattr(hr.harness_control.EventBridge, "emit", fake_emit)
    monkeypatch.setattr(hr, "run_server_task", fake_run_server_task)

    await actuator._run(started, prepared, _Live(run_id), auth, run_dir, resume=False)
    assert captured["role"] == "coder"
    assert emitted == [(None, "approval_denied", "write: outside workspace", "server")]
