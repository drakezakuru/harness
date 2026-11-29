"""QA scratch integration contracts; namespace isolation itself is covered by core tests."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from dontdo.guards.process_group import capture_process
from swarmdeck.services import qa_runner, roy_integrator, swarm_scratch


def _positive_disk(monkeypatch):
    def disk_mount(path, *, expected_device=None):
        device = path.stat().st_dev
        return swarm_scratch.guard.Mount(Path("/"), "ext4", (os.major(device), os.minor(device)), 1)

    monkeypatch.setattr(swarm_scratch.guard, "disk_mount", disk_mount)


@pytest.fixture
def local_scratch(monkeypatch):
    """Existing Git/merge tests keep real allocation, not host namespace requirements."""
    _positive_disk(monkeypatch)
    monkeypatch.setattr(swarm_scratch.Scratch, "namespace_argv", lambda self, command, **kwargs: command)
    monkeypatch.setattr(swarm_scratch.Scratch, "namespace_env", swarm_scratch.Scratch.host_env)


def test_core_namespace_env_applied_after_run_overrides(tmp_path, monkeypatch):
    _positive_disk(monkeypatch)
    scratch = swarm_scratch.allocate(tmp_path, operation="qa-env")
    overrides = {"TMPDIR": "/override", "TMP": "/override", "TEMP": "/override", "XDG_CACHE_HOME": "/override", "PYTHONPATH": "explicit-source"}
    env = scratch.namespace_env(overrides)
    assert env["TMPDIR"] == env["TMP"] == env["TEMP"] == "/tmp"
    assert env["PYTHONPATH"] == "explicit-source" and overrides["TMPDIR"] == "/override"
    assert env["XDG_CACHE_HOME"] != "/override"
    assert env["PYTEST_DEBUG_TEMPROOT"] != "/override"
    host = scratch.host_env(overrides)
    assert host["TMPDIR"] == str(scratch.tmp) and host["PYTEST_DEBUG_TEMPROOT"] == str(scratch.tests)


@pytest.fixture
def recording_scratch(tmp_path, monkeypatch):
    allocations = []
    wrappers = []

    def allocate(workspace, *, root=None, operation="run", **kwargs):
        run_root = (root if root is not None else workspace / "scratch") / f"run-{len(allocations)}"
        for name in ("tmp", "var-tmp", "tests", "cache"):
            (run_root / name).mkdir(parents=True, exist_ok=True)
        scratch = SimpleNamespace(
            root=run_root,
            tmp=run_root / "tmp",
            var_tmp=run_root / "var-tmp",
            tests=run_root / "tests",
            cache=run_root / "cache",
        )

        def namespace_env(existing=None):
            return {
                **(existing or {}),
                "TMPDIR": "/tmp",
                "TMP": "/tmp",
                "TEMP": "/tmp",
                "PYTEST_DEBUG_TEMPROOT": str(scratch.tests),
                "XDG_CACHE_HOME": str(scratch.cache),
            }

        def namespace_argv(command, *, cwd, pid_file=None):
            wrapped = ["scratch-namespace", str(run_root), "--", *command]
            wrappers.append((command, cwd, wrapped))
            return wrapped

        scratch.namespace_env = Mock(side_effect=namespace_env)
        scratch.namespace_argv = Mock(side_effect=namespace_argv)
        allocations.append((workspace, root, operation, scratch))
        return scratch

    monkeypatch.setattr(swarm_scratch, "allocate", allocate)
    session = SimpleNamespace(leader=SimpleNamespace(start_ticks=123), close=Mock())
    monkeypatch.setattr(roy_integrator, "capture_owned_session", Mock(return_value=session))
    monkeypatch.setattr(qa_runner, "capture_owned_session", Mock(return_value=session))
    monkeypatch.setattr(swarm_scratch, "exclude_from_git", Mock())
    return allocations, wrappers


async def test_async_runs_allocate_distinct_explicit_scratch(tmp_path, monkeypatch, recording_scratch):
    allocations, wrappers = recording_scratch
    calls = []

    async def launch(*argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(pid=99999999, returncode=0, communicate=AsyncMock(return_value=(b"2 passed in 0.01s\n", None)))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    specs = [qa_runner.RunSpec("one", ("pytest",)), qa_runner.RunSpec("two", ("pytest",))]
    statement = await qa_runner.run_suites(specs, repo_root=tmp_path, runner=qa_runner.SubprocessRunner())
    assert statement.verdict == "green" and [run.passed for run in statement.runs] == [2, 2]
    assert len(allocations) == len(calls) == 2
    assert len({item[3].root for item in allocations}) == 2
    for index, (argv, kwargs) in enumerate(calls):
        assert argv == tuple(wrappers[index][2])
        assert kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"]["TMPDIR"] == "/tmp"
        assert kwargs["env"]["PYTEST_DEBUG_TEMPROOT"] == str(allocations[index][3].tests)
    assert [run.command for run in statement.runs] == [spec.command for spec in specs]


def test_integrator_commands_get_distinct_scratch_and_expanded_source_env(tmp_path, monkeypatch, recording_scratch):
    allocations, wrappers = recording_scratch
    calls = []

    def popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(pid=99999999, returncode=0, communicate=Mock(return_value=("ok", "")))

    monkeypatch.setattr(roy_integrator.subprocess, "Popen", popen)
    monkeypatch.setenv("QA_INHERITED", "retained")
    commands = [roy_integrator.TestCommand(("pytest", "unit"), 9), roy_integrator.TestCommand(("pytest", "integration"), 11)]
    results = roy_integrator._run_tests(
        str(tmp_path), commands,
        env={"PYTHONPATH": "{repo}/backend:{repo}", "TMPDIR": "/override", "TEMP": "/override"},
    )
    assert len(allocations) == len(results) == len(calls) == 2
    assert len({item[3].root for item in allocations}) == 2
    assert all(item[0] == tmp_path and item[2] == "integration-test" for item in allocations)
    assert roy_integrator.capture_owned_session.return_value.close.call_count == 2
    for index, (argv, kwargs) in enumerate(calls):
        assert argv == wrappers[index][2] and kwargs["cwd"] == str(tmp_path)
        assert kwargs["env"]["PYTHONPATH"] == f"{tmp_path}/backend:{tmp_path}"
        assert kwargs["env"]["QA_INHERITED"] == "retained"
        assert kwargs["env"]["GIT_TERMINAL_PROMPT"] == "0"
        assert kwargs["env"]["LC_ALL"] == "C.UTF-8"
        assert kwargs["env"]["TMPDIR"] == kwargs["env"]["TEMP"] == "/tmp"
        assert kwargs["env"]["PYTEST_DEBUG_TEMPROOT"] == str(allocations[index][3].tests)
        assert kwargs["start_new_session"] is True
        assert results[index]["argv"] == list(commands[index].argv)
        assert results[index]["passed"] is True and results[index]["timed_out"] is False
        assert allocations[index][3].namespace_env.call_args.args[0]["TMPDIR"] == "/override"


def test_integrator_explicit_scratch_root_is_retained(tmp_path, monkeypatch, recording_scratch):
    allocations, _ = recording_scratch
    workspace = tmp_path / "disposable-worktree"
    workspace.mkdir()
    retained = tmp_path / "retained" / "runs"
    monkeypatch.setattr(roy_integrator.subprocess, "Popen", lambda argv, **kwargs: SimpleNamespace(pid=99999999, returncode=0, communicate=Mock(return_value=("", ""))))
    roy_integrator._run_tests(str(workspace), [roy_integrator.TestCommand(("pytest",))], scratch_root=retained)
    assert allocations[0][1] == retained
    assert allocations[0][3].root.is_relative_to(retained)
    assert not allocations[0][3].root.is_relative_to(workspace)


@pytest.mark.parametrize("failure", [RuntimeError("scratch unavailable"), OSError("disk unavailable")])
def test_integrator_scratch_failure_is_reported_without_launch(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(swarm_scratch, "allocate", Mock(side_effect=failure))
    launch = Mock()
    monkeypatch.setattr(roy_integrator.subprocess, "Popen", launch)
    results = roy_integrator._run_tests(str(tmp_path), [roy_integrator.TestCommand(("pytest",))])
    assert len(results) == 1 and results[0]["passed"] is False
    assert results[0]["returncode"] is None and results[0]["timed_out"] is False
    assert "scratch" in results[0]["stderr"] and type(failure).__name__ in results[0]["stderr"]
    launch.assert_not_called()


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired(["wrapped"], 4, output="partial"), FileNotFoundError("wrapper")])
def test_integrator_namespace_execution_preserves_failure_semantics(tmp_path, monkeypatch, recording_scratch, failure):
    process = SimpleNamespace(pid=99999999, communicate=Mock(side_effect=[failure, ("partial", "")]))
    if isinstance(failure, subprocess.TimeoutExpired):
        popen = Mock(return_value=process)
    else:
        popen = Mock(side_effect=failure)
    monkeypatch.setattr(roy_integrator.subprocess, "Popen", popen)
    cleanup = Mock(return_value={"confirmed": True})
    monkeypatch.setattr(roy_integrator, "terminate_owned", cleanup)
    command = roy_integrator.TestCommand(("pytest",), 4)
    results = roy_integrator._run_tests(str(tmp_path), [command])
    assert results[0]["argv"] == list(command.argv)
    assert results[0]["passed"] is False and results[0]["returncode"] is None
    assert results[0]["timed_out"] is isinstance(failure, subprocess.TimeoutExpired)
    if isinstance(failure, subprocess.TimeoutExpired):
        assert results[0]["stdout"] == "partial" and results[0]["stderr"] == "timeout"
        cleanup.assert_called_once_with(process.pid, expected_start_ticks=123, workspace=tmp_path, session=roy_integrator.capture_owned_session.return_value)
        process.communicate.assert_any_call(timeout=4)
        process.communicate.assert_any_call(timeout=roy_integrator.TIMEOUT_DRAIN_SECONDS)
        roy_integrator.capture_owned_session.return_value.close.assert_called_once_with()
    else:
        cleanup.assert_not_called()


def _tree_command(pid_file, *, exit_early=False):
    child = "import time; time.sleep(60)"
    return (
        sys.executable, "-u", "-c",
        "import os,subprocess,sys,time; from pathlib import Path; "
        f"p=subprocess.Popen([sys.executable,'-c',{child!r}]); "
        f"Path({str(pid_file)!r}).write_text(str(p.pid)); "
        f"print('partial-before-timeout',flush=True); time.sleep({0.2 if exit_early else 60})",
    )


def _assert_descendant_stopped(pid_file):
    pid = int(pid_file.read_text())
    identity = capture_process(pid)
    assert identity is None or identity.state in {"Z", "X", "x"}


@pytest.mark.parametrize("exit_early", [False, True])
async def test_async_timeout_terminates_ordinary_grandchild(tmp_path, local_scratch, exit_early):
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    result = await qa_runner.SubprocessRunner()(
        qa_runner.RunSpec("tree", _tree_command(pid_file, exit_early=exit_early), timeout_seconds=0.5), tmp_path,
    )
    assert result.timed_out and result.exit_code is None
    assert "partial-before-timeout" in result.output
    assert "не подтверждена" not in result.output
    assert time.monotonic() - started < 6
    _assert_descendant_stopped(pid_file)


@pytest.mark.parametrize("exit_early", [False, True])
def test_integrator_timeout_terminates_ordinary_grandchild(tmp_path, local_scratch, exit_early):
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    result = roy_integrator._run_tests(str(tmp_path), [roy_integrator.TestCommand(_tree_command(pid_file, exit_early=exit_early), 1)])[0]
    assert result["timed_out"] and result["passed"] is False
    assert "partial-before-timeout" in result["stdout"]
    assert result["stderr"] == "timeout"
    assert time.monotonic() - started < 6
    _assert_descendant_stopped(pid_file)
