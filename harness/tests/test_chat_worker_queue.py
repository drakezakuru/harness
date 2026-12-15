"""FIFO queue, concurrency, size/limit bounds, and isolation tests (`S133-09`)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, make_deps
from sqwidix.loop import Report
from sqwidix.tui import chat_repl
from sqwidix.tui.worker import MAX_TASK_BYTES, WorkerController, WorkerTask


def test_fifo_queue_single_worker_never_runs_concurrently(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    first_started = threading.Event()
    release_first = threading.Event()
    all_done = threading.Event()
    lock = threading.Lock()
    active = 0
    max_active = 0
    executed: list[str] = []

    def fake_run_task(_cfg, _turn_deps, task, sid):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            if task == "task-1":
                first_started.set()
                assert release_first.wait(5.0)
            executed.append(task)
            if len(executed) == 4:
                all_done.set()
            return Report(f"ok:{task}", False, "finish", 1, 0.0, sid)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(chat_repl, "run_task", fake_run_task)
    ids = iter(["q-1", "q-2", "q-3", "q-4"])
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))

    output: list[str] = []
    steps = iter([
        "task-1",
        lambda: (first_started.wait(5.0), "/queue task-2")[1],
        "/queue task-3",
        "/queue",
        "task-4",  # W045-08: a plain task while busy is queued (non-tty: without asking)
        lambda: (release_first.set(), all_done.wait(5.0), "/status")[2],
        "/exit",
    ])

    def input_fn(_p: str) -> str:
        item = next(steps)
        return item() if callable(item) else item

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=input_fn, out_fn=output.append, approval_mode="smart")

    assert code == 0
    assert max_active == 1
    assert executed == ["task-1", "task-2", "task-3", "task-4"]
    assert any("задача поставлена в очередь" in line for line in output)
    assert any("1. [q-2] task-2" in line and "2. [q-3] task-3" in line for line in output)


def test_queue_limit_clear_preview_truncation_and_size_limit(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    started = threading.Event()
    release = threading.Event()

    def blocked_run_task(_cfg, _turn_deps, _task, sid):
        started.set()
        release.wait(5.0)
        return Report("done", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", blocked_run_task)
    ids = iter([f"lim-{i}" for i in range(10)])
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))

    long_task = "A" * 120
    oversized = "B" * (MAX_TASK_BYTES + 1)
    output: list[str] = []
    steps = iter([
        "base",
        lambda: (started.wait(5.0), f"/queue {long_task}")[1],
        "/queue second",
        "/queue third-overflow",
        f"/queue {oversized}",
        "/queue",
        "/queue clear",
        "/queue",
        lambda: (release.set(), "/exit")[1],
    ])

    def input_fn(_p: str) -> str:
        item = next(steps)
        return item() if callable(item) else item

    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=input_fn, out_fn=output.append, approval_mode="smart", queue_limit=2
    )

    assert code == 0
    assert any("queue_full" in line for line in output)
    assert any("task_too_large" in line for line in output)
    queue_list = next(line for line in output if "очередь (2/2):" in line)
    preview_line = next(row for row in queue_list.splitlines() if "1." in row)
    # 80-char truncation for preview
    assert "A" * 80 in preview_line
    assert "A" * 81 not in preview_line
    assert any("очередь очищена (удалено: 2)" in line for line in output)
    assert any("очередь пуста (0/2)" in line for line in output)


def test_oversized_normal_line_and_invalid_queue_limit_rejected(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(ValueError, match="queue_limit"):
        chat_repl.run_chat_repl(cfg, deps, queue_limit=0)
    with pytest.raises(ValueError, match="queue_limit"):
        chat_repl.run_chat_repl(cfg, deps, queue_limit=9)

    output: list[str] = []
    oversized = "X" * (MAX_TASK_BYTES + 10)
    cmds = iter([oversized, "/exit"])
    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=lambda _: next(cmds), out_fn=output.append, approval_mode="smart"
    )
    assert code == 0
    assert any("task_too_large" in line for line in output)


def test_stopping_state_accepts_queue_rejects_normal_line_and_preserves_queue(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    started = threading.Event()
    release = threading.Event()
    ran: list[str] = []

    def run_fn(_cfg, _deps, task, sid):
        ran.append(task)
        started.set()
        release.wait(5.0)
        return Report("stopped", True, "stopped", 1, 0.0, sid)

    ctrl = WorkerController(run_task_fn=run_fn, out_fn=lambda _: None, stop_timeout=0.02)
    ok, _ = ctrl.submit(WorkerTask(session_id="s1", task_text="t1", effective_cfg=cfg, turn_deps=deps))
    assert ok
    assert started.wait(5.0)

    stop_res = ctrl.stop(clear_queue=False)
    assert stop_res.status == "stopping"
    assert ctrl.state == "stopping"

    # Normal submit rejected while stopping
    ok_submit, msg_submit = ctrl.submit(WorkerTask(session_id="s2", task_text="t2", effective_cfg=cfg, turn_deps=deps))
    assert not ok_submit
    assert "worker_busy" in msg_submit

    # Enqueue accepted while stopping
    ok_q, _ = ctrl.enqueue(WorkerTask(session_id="s3", task_text="t3", effective_cfg=cfg, turn_deps=deps))
    assert ok_q
    assert [item[1] for item in ctrl.list_queue()] == ["s3"]

    # Unblock worker: it returns to idle and preserves the queue without starting t3
    release.set()
    ev = threading.Event()
    for _ in range(100):
        if ctrl.state == "idle":
            break
        ev.wait(0.02)
    assert ctrl.state == "idle"
    assert ran == ["t1"]
    assert [item[1] for item in ctrl.list_queue()] == ["s3"]


def test_worker_receives_isolated_config_and_deps_copies(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    done = threading.Event()

    def mutating_run_task(effective_cfg, turn_deps, _task, sid):
        assert effective_cfg is not cfg
        assert turn_deps is not deps
        turn_deps.approval_mode = "mutated"
        done.set()
        return Report("ok", False, "finish", 1, 0.0, sid)

    ctrl = WorkerController(run_task_fn=mutating_run_task, out_fn=lambda _: None)
    ok, _ = ctrl.submit(WorkerTask(session_id="iso-1", task_text="check", effective_cfg=cfg, turn_deps=deps))
    assert ok
    assert done.wait(5.0)
    assert deps.approval_mode == "ultra"
