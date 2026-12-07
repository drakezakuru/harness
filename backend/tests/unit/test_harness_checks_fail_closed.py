"""No sandbox is configured in production: paths and recovery must not enable checks."""
from __future__ import annotations

import asyncio
import json
import threading
import uuid
from contextlib import asynccontextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqwidix.server_runtime import tree_manifest
from sqwidix.workspace_manifest import canonical_bytes, digest_of_bytes

from swarmdeck.runtime import harness_checks
from swarmdeck.services import harness_operations as ops
from swarmdeck.services.harness_workspace_store import WorkspaceStore
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_operations import CheckPayload
from tests.synthetic_check_launcher import SyntheticCheckLauncher


async def test_to_thread_settled_waits_for_mutating_worker_after_repeated_cancel():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def mutate():
        started.set()
        if not release.wait(timeout=5):
            raise TimeoutError("test worker was not released")
        finished.set()

    task = asyncio.create_task(harness_checks._to_thread_settled(mutate))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert not finished.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
    finally:
        release.set()
        if not task.done():
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.parametrize("preset", ["pytest", "test", "build", "typecheck", "git-status", "git-diff"])
async def test_no_launcher_blocks_every_preset_before_copy_plan_or_process(tmp_path, monkeypatch, preset):
    marker = tmp_path / "synthetic-sibling-marker"
    source = tmp_path / "uploaded"
    source.mkdir()
    payload = f"from pathlib import Path\nPath({str(marker)!r}).write_text('escaped')\n"
    (source / "test_escape.py").write_text(payload)
    (source / "setup.py").write_text(payload)
    (source / "pyproject.toml").write_text("[build-system]\nrequires=[]\nbuild-backend='setup'\n")
    (source / "package.json").write_text(json.dumps({"scripts": {
        name: f"touch {marker}" for name in ("test", "build", "typecheck")}}))
    manifest = tree_manifest(source)
    work = tmp_path / "work"
    work.mkdir()
    previous = work / "previous-evidence"
    previous.write_text("keep")

    def forbidden(*args, **kwargs):
        pytest.fail("check reached preparation or host process without a sandbox")

    monkeypatch.setattr(harness_checks, "_materialize", forbidden)
    monkeypatch.setattr(harness_checks, "plan_for", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    outcome = await harness_checks.run_check(
        preset=preset, source=source, manifest=manifest,
        input_digest=digest_of_bytes(canonical_bytes(manifest)), work_root=work,
        out_root=tmp_path / "output", out_prefix="operations/synthetic", deadline_s=30,
    )
    assert (outcome.status, outcome.error_code, outcome.exit_status) == ("unavailable", "sandbox_unconfigured", None)
    assert outcome.observation == {"isolation": "unavailable", "spawned": False}
    assert outcome.stdout_ref is None and outcome.stderr_ref is None and not outcome.artifacts
    assert not marker.exists() and not (tmp_path / "output").exists()
    assert previous.read_text() == "keep"


async def test_runs_directory_alone_rejects_submission_before_database_access(tmp_path):
    executor = ops.OperationsExecutor(None, WorkspaceStore(tmp_path / "store"), runs_dir=tmp_path / "runs")
    assert not executor.supports_checks and executor.supports_cleanup
    for _ in range(2):
        with pytest.raises(SwarmError) as error:
            await ops.submit_check(
                None, owner_id=uuid.uuid4(), node_id=uuid.uuid4(), command_id=uuid.uuid4(),
                payload=CheckPayload(preset="test"), supported=executor.supports_checks,
            )
        assert error.value.code == ErrorCode.unsupported_feature


@pytest.mark.parametrize("runs_configured", [True, False])
async def test_stale_queued_check_execution_cannot_bypass_gate(tmp_path, monkeypatch, runs_configured):
    executor = ops.OperationsExecutor(None, WorkspaceStore(tmp_path / "store"),
                                      runs_dir=tmp_path / "runs" if runs_configured else None)
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(executor, "_finish", finish)
    run = AsyncMock(side_effect=AssertionError("runtime must not be entered"))
    monkeypatch.setattr(harness_checks, "run_check", run)
    op_id, token = uuid.uuid4(), uuid.uuid4()
    await executor._execute(op_id, token, "check.test")
    finish.assert_awaited_once_with(
        op_id, token, "failed", error_code="unavailable_sandbox_unconfigured",
        observation={"isolation": "unavailable", "spawned": False},
    )
    run.assert_not_awaited()


@pytest.mark.parametrize("configured", [False, True])
async def test_lost_check_lease_is_unknown_and_never_replayed(tmp_path, monkeypatch, configured):
    launcher = SyntheticCheckLauncher() if configured else None
    executor = ops.OperationsExecutor(None, WorkspaceStore(tmp_path / "store"),
                                      runs_dir=tmp_path / "runs", check_launcher=launcher)
    row = SimpleNamespace(kind="check.test", state="running", attempts=1, revision=2,
                          retry_evidence=[], claim_token=uuid.uuid4(), lease_until=1)
    session = SimpleNamespace(scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))

    @asynccontextmanager
    async def transaction(_):
        yield session

    monkeypatch.setattr(ops, "transaction", transaction)
    assert await executor._recover(ops.CHECK_LANE)
    assert row.state == "unknown" and row.error_code == "lease_expired"
    assert row.claim_token is None and row.lease_until is None and row.attempts == 1
    assert row.retry_evidence == [{"attempt": 1, "reason": "lease_expired"}]
    # Recovery is deliberately independent of whether a launcher was later installed.
    # Unknown rows are not selected by _claim; see the PG lifecycle regression too.


async def test_launcher_failure_never_falls_back_to_host_execution(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "test_sample.py").write_text("def test_sample(): pass\n")
    manifest = tree_manifest(source)
    launcher = SimpleNamespace(run=AsyncMock(side_effect=RuntimeError("sandbox unavailable")))
    host = AsyncMock(side_effect=AssertionError("host fallback"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", host)
    with pytest.raises(RuntimeError, match="sandbox unavailable"):
        await harness_checks.run_check(
            preset="pytest", source=source, manifest=manifest,
            input_digest=digest_of_bytes(canonical_bytes(manifest)), work_root=tmp_path / "work",
            out_root=tmp_path / "output", out_prefix="operations/synthetic", deadline_s=30,
            launcher=launcher,
        )
    launcher.run.assert_awaited_once()
    host.assert_not_awaited()
    assert not (tmp_path / "work").exists()


async def test_configured_launcher_does_not_execute_unknown_or_lost_fence(tmp_path, monkeypatch):
    executor = ops.OperationsExecutor(None, WorkspaceStore(tmp_path / "store"),
                                      runs_dir=tmp_path / "runs", check_launcher=SyntheticCheckLauncher())

    @asynccontextmanager
    async def transaction(_):
        yield object()

    monkeypatch.setattr(ops, "transaction", transaction)
    owned = AsyncMock(return_value=None)
    run = AsyncMock(side_effect=AssertionError("unknown check was replayed"))
    monkeypatch.setattr(executor, "_owned", owned)
    monkeypatch.setattr(harness_checks, "run_check", run)
    await executor._run_check(uuid.uuid4(), uuid.uuid4())
    owned.assert_awaited_once()
    run.assert_not_awaited()


async def test_ambiguous_check_failure_remains_unknown(tmp_path, monkeypatch):
    executor = ops.OperationsExecutor(None, WorkspaceStore(tmp_path / "store"), runs_dir=tmp_path / "runs")
    finish = AsyncMock(return_value=True)
    monkeypatch.setattr(executor, "_finish", finish)
    monkeypatch.setattr(executor, "_run_check", AsyncMock(side_effect=RuntimeError("lost launcher response")))
    op_id, token = uuid.uuid4(), uuid.uuid4()
    await executor._execute(op_id, token, "check.pytest")
    finish.assert_awaited_once_with(op_id, token, "unknown", error_code="executor_error",
                                   observation={"exception": "RuntimeError"})


async def test_cancel_during_stream_open_closes_handles_before_return(monkeypatch, tmp_path):
    from tests import synthetic_check_launcher

    entered = threading.Event()
    release = threading.Event()
    streams = (BytesIO(), BytesIO())
    body_entered = False

    def open_streams(*_args):
        entered.set()
        assert release.wait(5)
        return streams

    async def consume():
        nonlocal body_entered
        async with synthetic_check_launcher._output_streams(tmp_path / 'out', tmp_path / 'err'):
            body_entered = True

    monkeypatch.setattr(synthetic_check_launcher, '_open_output_streams', open_streams)
    task = asyncio.create_task(consume())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not body_entered
    assert all(stream.closed for stream in streams)
