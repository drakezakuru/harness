"""Real executor threads, deterministic events, no database/model/network calls."""
import asyncio
import threading
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.server_deps


@pytest.fixture(scope="module")
def runtime():
    from swarmdeck.runtime import harness

    return harness


async def wait_started(event):
    for _ in range(200):
        if event.is_set():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("worker did not start")


@pytest.mark.parametrize("raises", [False, True])
def test_repeated_cancellation_drains_actual_thread_without_blocking_loop(runtime, raises):
    async def scenario():
        started, release, stop = threading.Event(), threading.Event(), threading.Event()
        def worker():
            started.set()
            assert release.wait(5)
            if raises:
                raise RuntimeError("synthetic")
            return "done"
        future = asyncio.get_running_loop().run_in_executor(None, worker)
        task = asyncio.create_task(runtime._settle_worker(future, stop))
        try:
            await wait_started(started)
            await asyncio.sleep(0)  # enter the owner coroutine before cancelling it
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0.01)
                assert stop.is_set() and not task.done() and not future.cancelled()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert future.done() and not future.cancelled()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


def test_worker_raised_cancelled_error_is_propagated_once(runtime):
    async def scenario():
        stop = threading.Event()
        def worker():
            raise asyncio.CancelledError("worker exception")
        future = asyncio.get_running_loop().run_in_executor(None, worker)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runtime._settle_worker(future, stop), 1)
        assert future.done() and not future.cancelled() and stop.is_set()
    asyncio.run(scenario())


def test_settle_success_and_worker_failure_propagate(runtime):
    async def scenario():
        loop = asyncio.get_running_loop()
        assert await runtime._settle_worker(loop.run_in_executor(None, lambda: 42), threading.Event()) == 42
        def fail():
            raise ValueError("worker failure")
        with pytest.raises(ValueError, match="worker failure"):
            await runtime._settle_worker(loop.run_in_executor(None, fail), threading.Event())
    asyncio.run(scenario())


def test_runtime_cancel_does_not_sync_publish_ack_or_exit_before_worker_returns(runtime, tmp_path, monkeypatch):
    async def scenario():
        started_event, release = threading.Event(), threading.Event()
        run_id = uuid.uuid4()
        live = runtime._Live(run_id)
        actuator = object.__new__(runtime.HarnessActuator)
        actuator._sm = object()
        actuator._closing = lambda: False
        actuator._max_steps, actuator._max_minutes = 10, 1
        actuator._live = {str(run_id): live}
        actuator._launching = set()
        actuator._chat_bridge = lambda *args: None
        async def beating(*args):
            await asyncio.Event().wait()
        actuator._beating = beating
        actuator._publish = AsyncMock()
        actuator._fail = AsyncMock()
        actuator._ack = AsyncMock()
        sync, finish = AsyncMock(), AsyncMock()
        monkeypatch.setattr(runtime.harness_control, "SteerBridge", lambda *a, **k: object())
        monkeypatch.setattr(runtime.harness_control, "EventBridge", lambda *a, **k: SimpleNamespace(emit=lambda *a: None))
        monkeypatch.setattr(runtime.harness_control, "sync_session_log", sync)
        monkeypatch.setattr(runtime.harness_control, "finish_projected_session", finish)
        def worker(**kwargs):
            assert (kwargs["max_tokens"], kwargs["max_seconds"], kwargs["max_cycles"]) == (30, 15, 2)
            assert isinstance(kwargs["children"], runtime.harness_children.ChildBridge)
            assert kwargs["resume"] is False
            started_event.set()
            assert release.wait(5)
            assert kwargs["should_stop"]()
            return SimpleNamespace(stop_reason="stopped")
        monkeypatch.setattr(runtime, "run_server_task", worker)
        prepared = SimpleNamespace(run_id=run_id, task_id=uuid.uuid4(), goal="synthetic", role="coder",
                                   bootstrap=SimpleNamespace(capabilities=("children.spawn",)),
                                   limits=runtime.harness_runtime.physical_limits({
                                       "limits": {"tokens": 30, "seconds": 15, "cycles": 2},
                                   }))
        live.task = asyncio.create_task(actuator._run(SimpleNamespace(run_token="synthetic"), prepared, live, None, tmp_path,
                                                     resume=False))
        try:
            await wait_started(started_event)
            live.task.cancel()
            await asyncio.sleep(0.02)
            assert live.stop.is_set() and not live.exited
            assert not await actuator._stop_and_wait(str(run_id), wait_seconds=0.01)
            assert actuator.live_run_ids() == [str(run_id)]
            assert (await actuator.list_containers())[0].run_id == str(run_id)
            sync.assert_not_awaited()
            finish.assert_not_awaited()
            actuator._ack.assert_not_awaited()
            actuator._publish.assert_not_awaited()
            actuator._fail.assert_not_awaited()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(live.task, 2)
            assert live.exited and live.worker.done() and not live.worker.cancelled()
            assert await actuator._stop_and_wait(str(run_id), wait_seconds=0.01)
            assert actuator.live_run_ids() == []
            sync.assert_awaited_once()
            finish.assert_awaited_once()
            actuator._ack.assert_awaited_once()
            actuator._publish.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(live.task, return_exceptions=True)
    asyncio.run(scenario())


def test_cancel_during_heartbeat_finalizer_keeps_worker_exit_evidence(runtime, tmp_path, monkeypatch):
    async def scenario():
        run_id = uuid.uuid4()
        live = runtime._Live(run_id)
        actuator = object.__new__(runtime.HarnessActuator)
        actuator._sm = object()
        actuator._closing = lambda: False
        actuator._max_steps, actuator._max_minutes = 10, 1
        actuator._live, actuator._launching = {str(run_id): live}, set()
        actuator._chat_bridge = lambda *args: None
        finalizing = asyncio.Event()
        async def beating(*args):
            try:
                await asyncio.Event().wait()
            finally:
                finalizing.set()
                await asyncio.Event().wait()
        actuator._beating = beating
        actuator._publish = AsyncMock()
        actuator._fail = AsyncMock()
        actuator._ack = AsyncMock()
        monkeypatch.setattr(runtime.harness_control, "SteerBridge", lambda *a, **k: object())
        monkeypatch.setattr(runtime.harness_control, "EventBridge", lambda *a, **k: SimpleNamespace(emit=lambda *a: None))
        monkeypatch.setattr(runtime.harness_control, "sync_session_log", AsyncMock())
        monkeypatch.setattr(runtime.harness_control, "finish_projected_session", AsyncMock())
        monkeypatch.setattr(runtime, "run_server_task", lambda **kwargs: SimpleNamespace(stop_reason="stopped"))
        prepared = SimpleNamespace(run_id=run_id, task_id=uuid.uuid4(), goal="synthetic", role="coder",
                                   limits=runtime.harness_runtime.physical_limits({}))
        live.task = asyncio.create_task(actuator._run(SimpleNamespace(run_token="synthetic"), prepared, live, None, tmp_path,
                                                     resume=False))
        await asyncio.wait_for(finalizing.wait(), 2)
        assert live.worker.done() and not live.exited
        live.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(live.task, 2)
        assert live.exited
        assert await actuator._stop_and_wait(str(run_id), wait_seconds=0)
        assert actuator.live_run_ids() == []
        actuator._ack.assert_awaited_once()
    asyncio.run(scenario())


def test_publish_cancel_waits_for_copy_then_cleans_without_database_publication(runtime, tmp_path, monkeypatch):
    async def scenario():
        entered, release = threading.Event(), threading.Event()
        run_id = uuid.uuid4()
        live = runtime._Live(run_id)
        actuator = object.__new__(runtime.HarnessActuator)
        actuator._sm = object()
        actuator._version = "synthetic"
        actuator._store = SimpleNamespace(root=tmp_path)
        actuator._live = {str(run_id): live}
        @asynccontextmanager
        async def transaction(_sm):
            yield object()
        monkeypatch.setattr(runtime, "transaction", transaction)
        monkeypatch.setattr(runtime.leases, "is_run_active", AsyncMock(return_value=True))
        monkeypatch.setattr(runtime.harness_results, "remote_path", lambda *args: "result")
        record = AsyncMock()
        monkeypatch.setattr(runtime.harness_results, "record_result", record)
        def copying(before, work, out):
            out.mkdir()
            entered.set()
            assert release.wait(5)
            (out / "late.txt").write_text("complete")
            return SimpleNamespace(files=(), deleted=())
        monkeypatch.setattr(runtime, "compute_result", copying)
        report = SimpleNamespace(stop_reason="finish", partial=False, limitations="", unknown_usage_calls=0,
                                 steps=1, model_calls=1, summary="synthetic")
        prepared = SimpleNamespace(run_id=run_id, owner_id=uuid.uuid4(), node_id=uuid.uuid4(), manifest=())
        task = asyncio.create_task(actuator._publish(SimpleNamespace(run_token="synthetic"), prepared, report, tmp_path))
        try:
            await wait_started(entered)
            task.cancel()
            await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.01)
            assert not task.done() and live.stop.is_set()
            assert (tmp_path / "result").exists()
            record.assert_not_awaited()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert not (tmp_path / "result").exists()
            assert live.worker.done() and not live.worker.cancelled()
            record.assert_not_awaited()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(scenario())


def test_task_done_without_exit_evidence_is_not_stopped(runtime):
    async def scenario():
        run_id = uuid.uuid4()
        live = runtime._Live(run_id)
        actuator = object.__new__(runtime.HarnessActuator)
        actuator._live, actuator._launching = {str(run_id): live}, set()
        assert not await actuator._stop_and_wait(str(run_id), wait_seconds=0)
        live.task = asyncio.create_task(asyncio.sleep(0))
        await live.task
        assert not await actuator._stop_and_wait(str(run_id), wait_seconds=0)
        assert actuator.live_run_ids() == [str(run_id)]
        live.exited = True
        assert await actuator._stop_and_wait(str(run_id), wait_seconds=0)
    asyncio.run(scenario())
