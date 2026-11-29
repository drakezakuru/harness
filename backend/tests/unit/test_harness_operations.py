"""A3 без БД: wire, пресеты (настоящие подпроцессы), отпечатки cleanup, контроллер службы, миграция 0086, права, сборка в serve."""

from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from harness.server_runtime import tree_manifest
from harness.workspace_manifest import canonical_bytes, digest_of_bytes
from pydantic import ValidationError

from dontdo.guards.base import GuardViolation
from swarmdeck.db import grants
from swarmdeck.db.roles import RUNTIME
from swarmdeck.runtime import harness_checks
from swarmdeck.services import harness_operations as ops
from swarmdeck.services import roy_worker_restart as rwr
from swarmdeck.services import workspace_revisions
from swarmdeck.wire import harness_operations as wire
from tests.migration_chain import assert_links, linear_order, read, single_head
from tests.synthetic_check_launcher import SyntheticCheckLauncher

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


# ---------------------------------------------------------------- wire

def test_payloads_are_strict_and_bounded():
    assert wire.WorkerPayload(action="restart").action == "restart"
    assert wire.CheckPayload(preset="pytest", workspace_revision="rev-x").deadline_s == wire.DEFAULT_DEADLINE_S
    assert wire.CheckPayload(preset="git-diff").workspace_revision is None
    for bad in ({"action": "reboot"}, {"action": "stop", "unit": "ssh"}, {}):
        with pytest.raises(ValidationError):
            wire.WorkerPayload(**bad)
    for bad in ({"preset": "rm"}, {"preset": "pytest", "deadline_s": 0}, {"preset": "pytest", "deadline_s": 601},
                {"preset": "pytest", "argv": ["x"]}, {"preset": "pytest", "run_id": "not-a-uuid"}, {"preset": "pytest", "deadline_s": True}):
        with pytest.raises(ValidationError):
            wire.CheckPayload(**bad)
    with pytest.raises(ValidationError):
        wire.CleanupExecutePayload(preview_digest="short")
    with pytest.raises(ValidationError):
        wire.CleanupPreviewPayload(keep=-1)


def test_wire_time_is_utc_with_six_digits():
    assert wire.wire_time(None) is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", wire.wire_time(datetime.now(UTC)))
    assert wire.wire_time(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)) == "2026-01-02T03:04:05.000000Z"


def test_presets_are_the_same_set_in_wire_and_guard():
    from dontdo.guards import harness_operations as guard

    assert set(wire.PRESETS) == guard.PRESETS == {"pytest", "typecheck", "test", "build", "git-status", "git-diff"}


# ---------------------------------------------------------------- service controller

def obs(state, pid=None, enter=None):
    return rwr.ServiceObservation(state, pid, enter, datetime.now(UTC))


def test_goal_is_reached_only_by_observation_and_restart_needs_a_new_start():
    before = obs("active", 10, "t1")
    assert rwr.goal_reached("stop", before, obs("inactive"))
    assert not rwr.goal_reached("stop", before, obs("active", 10, "t1"))
    assert not rwr.goal_reached("stop", before, obs("unavailable"))  # unavailable != stopped
    assert rwr.goal_reached("start", None, obs("active", 11, "t2"))
    assert not rwr.goal_reached("start", None, obs("activating"))
    assert not rwr.goal_reached("restart", before, obs("active", 10, "t1"))  # той же службы после «restart» — не доказательство
    assert rwr.goal_reached("restart", before, obs("active", 11, "t1"))
    assert rwr.goal_reached("restart", before, obs("active", 10, "t2"))
    assert not rwr.goal_reached("restart", before, obs("failed"))


async def test_systemd_control_parses_show_output_and_maps_failures(monkeypatch):
    calls = []

    async def fake(*args):
        calls.append(args)
        if args[0] == "show":
            return subprocess.CompletedProcess(args, 0, "ActiveState=active\nMainPID=321\nActiveEnterTimestamp=Sat 2026\n", "")
        return subprocess.CompletedProcess(args, 5, "", "secret path /etc/x")

    monkeypatch.setattr(rwr, "run_systemctl", fake)
    control = rwr.SystemdControl("swarmdeck-roy-worker")
    seen = await control.observe()
    assert (seen.state, seen.pid, seen.enter_ts) == ("active", 321, "Sat 2026") and seen.observed_at.tzinfo is not None
    with pytest.raises(rwr.ControlRefused) as refused:
        await control.apply("restart")
    assert refused.value.code == "control_exit_5" and "secret" not in str(refused.value)
    with pytest.raises(ValueError):
        await control.apply("disable")
    assert calls[-1] == ("restart", "swarmdeck-roy-worker")

    async def broken(*args):
        raise OSError("no systemctl")

    monkeypatch.setattr(rwr, "run_systemctl", broken)
    assert (await control.observe()).state == "unavailable"

    async def timeout(*args):
        raise subprocess.TimeoutExpired("systemctl", 1)

    monkeypatch.setattr(rwr, "run_systemctl", timeout)
    with pytest.raises(rwr.ControlTimeout):
        await control.apply("stop")

    async def weird(*args):
        return subprocess.CompletedProcess(args, 0, "ActiveState=banana\n", "")

    monkeypatch.setattr(rwr, "run_systemctl", weird)
    assert (await control.observe()).state == "unavailable"


def test_existing_restart_helpers_are_untouched():
    assert rwr.unit_name() and rwr.is_restarting() is False and callable(rwr.restart)


# ---------------------------------------------------------------- presets: real subprocesses

def project(root: Path, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return digest_of_bytes(canonical_bytes(tree_manifest(root)))


async def run_preset(tmp_path, preset, files, **kw):
    src = tmp_path / "src"
    src.mkdir()
    digest = kw.pop("digest", None) or project(src, files)
    manifest = tree_manifest(src)
    return await harness_checks.run_check(
        preset=preset, source=src, manifest=manifest, input_digest=digest, work_root=tmp_path / "w", out_root=tmp_path / "o",
        out_prefix="operations/op1", deadline_s=kw.pop("deadline_s", 60), launcher=SyntheticCheckLauncher(), **kw)


async def test_pytest_preset_runs_real_tests_returns_exit_output_and_a_known_artifact(tmp_path):
    out = await run_preset(tmp_path, "pytest", {
        "pyproject.toml": "[project]\nname='x'\n",
        "test_a.py": "def test_a():\n    open('made.txt', 'w').write('x')\n    assert True\n"})
    assert (out.status, out.exit_status, out.error_code) == ("completed", 0, None)
    assert "1 passed" in (tmp_path / "o" / out.stdout_ref).read_text()
    assert [a["path"] for a in out.artifacts] == ["made.txt"] and out.observation["process"]["survivors_remaining"] == []
    assert not (tmp_path / "w").exists()  # приватная копия убрана


async def test_failing_preset_keeps_a_nonzero_exit(tmp_path):
    out = await run_preset(tmp_path, "pytest", {"test_a.py": "def test_a():\n    assert 1 == 2\n"})
    assert (out.status, out.exit_status, out.error_code) == ("failed", 1, "exit_nonzero")
    assert "assert 1 == 2" in (tmp_path / "o" / out.stdout_ref).read_text()


@pytest.mark.parametrize("preset,files,code", [
    ("pytest", {"notes.txt": "x"}, "no_tests"), ("build", {"notes.txt": "x"}, "no_manifest"),
    ("test", {"notes.txt": "x"}, "no_tests"), ("typecheck", {"notes.txt": "x"}, "no_manifest"),
    ("build", {"package.json": '{"scripts": {}}'}, "no_package_script"),
    ("build", {"package.json": "{not json"}, "package_json_invalid"),
])
async def test_missing_manifest_or_tests_is_a_concrete_unavailable_outcome(tmp_path, preset, files, code):
    out = await run_preset(tmp_path, preset, files)
    assert (out.status, out.error_code, out.exit_status) == ("unavailable", code, None)


async def test_input_digest_mismatch_never_runs_anything(tmp_path):
    out = await run_preset(tmp_path, "pytest", {"test_a.py": "def test_a():\n    open('ran', 'w')\n"}, digest="0" * 64)
    assert (out.status, out.error_code) == ("failed", "input_mismatch") and out.stdout_ref is None


def _gone(pid: int, wait_s: float = 5.0) -> bool:
    """Процесса нет: ESRCH либо зомби (в контейнере без init осиротевший убитый процесс не пожинается)."""
    end = time.monotonic() + wait_s
    while True:
        try:
            os.kill(pid, 0)
            raw = open(f"/proc/{pid}/stat").read()
            if raw[raw.rindex(")") + 2:].split()[0] == "Z":
                return True
        except (ProcessLookupError, FileNotFoundError):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.05)


async def test_deadline_kills_the_process_group_including_grandchildren(tmp_path):
    started = time.monotonic()
    out = await run_preset(tmp_path, "pytest", {"test_slow.py": (
        "import subprocess, sys, time\n\ndef test_slow():\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n    time.sleep(60)\n")}, deadline_s=2)
    assert time.monotonic() - started < 30
    process = out.observation["process"]
    assert out.error_code == "deadline_exceeded" and process["timed_out"] and len(process["seen"]) >= 2
    for item in process["seen"]:
        assert _gone(item["pid"]), f"process {item} still alive"


async def test_secrets_in_output_are_redacted_and_environment_is_minimal(tmp_path, monkeypatch):
    key = "sk-" + "A1b2C3d4" * 6
    monkeypatch.setenv("SWARMDECK_SYNTHETIC_SECRET", key)
    out = await run_preset(tmp_path, "test", {"test_env.py": (
        "import os, unittest\n\n\nclass T(unittest.TestCase):\n    def test_env(self):\n"
        "        print('KEY=' + os.environ.get('SWARMDECK_SYNTHETIC_SECRET', 'absent'))\n"
        f"        print('leak={key}')\n")})
    assert out.status == "completed", out
    text = (tmp_path / "o" / out.stdout_ref).read_text() + (tmp_path / "o" / out.stderr_ref).read_text()
    assert "KEY=absent" in text and key not in text


async def test_git_presets_use_the_input_as_baseline_and_ignore_user_git_config(tmp_path):
    files = {"a.txt": "one\n", "b.txt": "two\n"}
    clean = await run_preset(tmp_path, "git-status", files)
    assert clean.status == "completed" and (tmp_path / "o" / clean.stdout_ref).read_text() == ""
    shutil_tmp = tmp_path / "second"
    shutil_tmp.mkdir()
    overlay = shutil_tmp / "overlay"
    overlay.mkdir()
    (overlay / "a.txt").write_text("changed\n")
    (overlay / "c.txt").write_text("new\n")
    second = tmp_path / "third"
    second.mkdir()
    src = second / "src"
    src.mkdir()
    digest = project(src, files)
    out = await harness_checks.run_check(
        preset="git-diff", source=src, manifest=tree_manifest(src), input_digest=digest, work_root=second / "w", out_root=second / "o",
        out_prefix="operations/op", deadline_s=30, overlay=overlay, deleted=["b.txt"], launcher=SyntheticCheckLauncher())
    patch = (second / "o" / out.stdout_ref).read_text()
    assert out.status == "completed" and "-one" in patch and "+changed" in patch and "-two" in patch and "+new" in patch


def test_plan_argv_is_named_and_goes_through_the_guard(tmp_path):
    (tmp_path / "test_x.py").write_text("")
    plan = harness_checks.plan_for("pytest", tmp_path)
    assert plan.argv[1:3] == ["-m", "pytest"] and not plan.git
    assert harness_checks.plan_for("git-status", tmp_path).git
    with pytest.raises(GuardViolation):
        harness_checks.plan_for("shell", tmp_path)


# ---------------------------------------------------------------- cleanup: отпечаток и digest

def test_fingerprint_changes_with_inode_content_size_and_new_files(tmp_path):
    root = tmp_path
    (root / "staging" / "o").mkdir(parents=True)
    (root / "staging" / "o" / "a.txt").write_bytes(b"aaa")
    first = ops.fingerprint_path(root, "staging/o")
    assert first["files"] == 1 and first["bytes"] == 3 and first["ino"] > 0 and len(first["tree"]) == 64
    assert ops.fingerprint_path(root, "staging/o") == first  # стабилен без изменений
    (root / "staging" / "o" / "a.txt").write_bytes(b"aab")
    assert ops.fingerprint_path(root, "staging/o")["tree"] != first["tree"]
    os.rename(root / "staging" / "o", root / "staging" / "moved")
    import shutil
    shutil.copytree(root / "staging" / "moved", root / "staging" / "o")
    assert ops.fingerprint_path(root, "staging/o")["ino"] != first["ino"]  # те же байты, другой inode
    assert ops.fingerprint_path(root, "staging/absent") is None
    (root / "staging" / "o" / "x").symlink_to("/etc/passwd")
    assert ops.fingerprint_path(root, "staging/o")["files"] == 2  # симлинк учтён как есть, не разыменован


def test_plan_digest_is_deterministic_and_depends_on_every_part():
    owner, node = uuid.uuid4(), uuid.uuid4()
    items = [{"kind": "staging", "ref": "r", "path": "staging/r", "fingerprint": {"a": 1}}]
    base = ops.plan_digest(owner_id=owner, node_id=node, keep=1, items=items)
    assert base == ops.plan_digest(owner_id=owner, node_id=node, keep=1, items=list(items)) and len(base) == 64
    assert base != ops.plan_digest(owner_id=owner, node_id=node, keep=2, items=items)
    assert base != ops.plan_digest(owner_id=uuid.uuid4(), node_id=node, keep=1, items=items)
    assert base != ops.plan_digest(owner_id=owner, node_id=node, keep=1, items=[])
    assert base != ops.plan_digest(owner_id=owner, node_id=node, keep=1, items=[{**items[0], "path": "staging/x"}])


def test_under_refuses_symlinks_in_the_path_chain(tmp_path):
    (tmp_path / "published").mkdir()
    (tmp_path / "outside").mkdir()
    (tmp_path / "published" / "link").symlink_to(tmp_path / "outside")
    assert ops._under(tmp_path, "published") == tmp_path / "published"
    with pytest.raises(ops.ServerRuntimeError):
        ops._under(tmp_path, "published/link")


def test_frozen_staleness_keeps_the_running_verify_and_current_generation():
    stale = workspace_revisions.frozen_is_stale
    assert not stale("verifying", 2, False, 2) and stale("verifying", 3, False, 2)
    assert not stale("verified", 2, False, 2) and stale("verified", 3, False, 2) and stale("verified", None, False, 1)
    assert stale("active", None, False, 1) and stale("failed", None, False, 1) and stale("staging", None, True, 1)
    assert stale("registered", None, False, 1)
    assert not stale(None, None, False, 1)  # чужая/неизвестная копия — не кандидат


# ---------------------------------------------------------------- миграция и права

def test_migration_0086_follows_0085_and_chain_has_single_head():
    migrations = read()
    # 0086 остаётся проверяемым звеном, но головой быть не обязана.
    assert_links(migrations, ("0086_harness_operations.py", "0086", "0085"))
    assert single_head(migrations) == linear_order(migrations)[-1]


def test_migration_sql_declares_states_coalescing_immutability_and_minimal_grants():
    text = (VERSIONS / "0086_harness_operations.py").read_text(encoding="utf-8")
    for needle in ("uq_harness_operations_open", "WHERE state IN ('queued', 'running')", "uq_harness_operations_preview_once",
                   "ck_harness_operations_running", "harness operation is final", "harness_revision_retirements",
                   "GRANT SELECT, INSERT, UPDATE ON harness_operations TO swarmdeck_runtime",
                   "GRANT SELECT, INSERT ON harness_revision_retirements TO swarmdeck_runtime"):
        assert needle in text, needle
    for state in ("queued", "running", "completed", "failed", "unknown"):
        assert f"'{state}'" in text
    assert "DELETE ON" not in text.split("GRANT", 1)[1] and "RuntimeError" in text  # откат только пустых таблиц


def test_models_and_declared_grants_match_the_migration():
    from swarmdeck.core.models import harness_operations as model
    from swarmdeck.core.models.base import Base

    assert {"harness_operations", "harness_revision_retirements"} <= set(Base.metadata.tables)
    declared = grants.tables(RUNTIME)
    assert declared["harness_operations"] == frozenset({"INSERT", "SELECT", "UPDATE"})
    assert declared["harness_revision_retirements"] == frozenset({"INSERT", "SELECT"})
    sql = (VERSIONS / "0086_harness_operations.py").read_text(encoding="utf-8")
    for kind in model.OPERATION_KINDS:
        assert f"'{kind}'" in sql
    columns = {c.name for c in model.HarnessOperation.__table__.columns}
    assert all(f" {name} " in sql or f"\n    {name} " in sql for name in columns), columns


# ---------------------------------------------------------------- маршруты и сборка

def test_routes_are_discovered_and_are_owner_command_routes():
    from swarmdeck.api.routes import harness_operations as routes

    paths = {(tuple(sorted(r.methods)), r.path) for r in routes.router.routes}
    assert (("GET",), "/api/harness/servers/{server_id}/operations") in paths
    assert (("POST",), "/api/harness/servers/{server_id}/worker") in paths
    assert (("POST",), "/api/harness/servers/{server_id}/checks") in paths
    assert (("POST",), "/api/harness/servers/{server_id}/cleanup/preview") in paths
    assert (("POST",), "/api/harness/operations/{operation_id}/cleanup") in paths
    assert (("GET",), "/api/harness/operations/{operation_id}") in paths
    source = Path(routes.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in source and "systemctl" not in source and "os.system" not in source  # никакого shell из API


def test_executor_capabilities_and_runs_dir_must_be_outside_the_registry(tmp_path):
    from swarmdeck.services.harness_workspace_store import WorkspaceStore

    store = WorkspaceStore(tmp_path / "store")
    node = uuid.uuid4()
    with pytest.raises(ValueError):
        ops.OperationsExecutor(None, store, runs_dir=tmp_path / "store" / "runs")
    plain = ops.OperationsExecutor(None, store, runs_dir=None)
    assert not plain.supports_checks and not plain.supports_worker(node) and plain.supports_cleanup
    full = ops.OperationsExecutor(None, store, runs_dir=tmp_path / "runs", control=SimpleNamespace(), control_node_id=node)
    assert not full.supports_checks and full.supports_worker(node) and not full.supports_worker(uuid.uuid4())
    configured = ops.OperationsExecutor(None, store, runs_dir=tmp_path / "runs", check_launcher=SyntheticCheckLauncher())
    assert configured.supports_checks
    no_runs = ops.OperationsExecutor(None, store, runs_dir=None, check_launcher=SyntheticCheckLauncher())
    assert not no_runs.supports_checks
    status = asyncio.run(plain.observe_worker(node))
    assert (status.supported, status.state, status.observed_at) == (False, "unavailable", None)


def test_serve_builds_the_executor_only_with_worker_and_registry(tmp_path, monkeypatch):
    from swarmdeck import serve as serve_module
    from swarmdeck.config import load_settings
    from tests.unit.test_serve_wiring import env

    monkeypatch.setattr(serve_module, "create_app", lambda *a, **k: SimpleNamespace(state=SimpleNamespace()))
    plain = serve_module.Runtime(load_settings(env(tmp_path)))
    assert plain.operations is None
    from tests.unit.test_harness_runtime_wiring import worker_env

    store, runs = tmp_path / "store", tmp_path / "runs"
    store.mkdir()
    settings = load_settings(worker_env(tmp_path, SWARMDECK_HARNESS_STORE_DIR=str(store), SWARMDECK_HARNESS_RUNS_DIR=str(runs)))
    runtime = serve_module.Runtime(settings)
    assert isinstance(runtime.operations, ops.OperationsExecutor) and runtime.app.state.harness_operations is runtime.operations
    assert not runtime.operations.supports_checks and not runtime.operations.control  # управление службой — только по явному узлу
    monkeypatch.setenv("SWARMDECK_HARNESS_CONTROL_NODE_ID", str(uuid.UUID(int=77)))
    monkeypatch.setattr(rwr.SystemdControl, "available", staticmethod(lambda: True))
    with_control = serve_module.Runtime(settings)
    assert with_control.operations.supports_worker(uuid.UUID(int=77)) and not with_control.operations.supports_worker(uuid.UUID(int=78))
