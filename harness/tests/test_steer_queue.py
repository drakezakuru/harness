"""Tests for local durable steer queue (`ENG-03`) & safe-boundary integration in AgentLoop."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.loop import STEER_HEADER, resume_task, run_task
from harness.port import ToolPort
from harness.steer import LocalSteerTransport, SteerConflictError, SteerQueueFullError, SteerStore


def test_steer_store_idempotency_conflict_and_cap(tmp_path: Path) -> None:
    store = SteerStore(tmp_path, max_pending=2)
    s1 = store.submit("req-1", "note", "focus on tests with sk-12345678901234567890")
    assert "sk-1234" not in s1.text
    assert store.submit("req-1", "note", "focus on tests with sk-12345678901234567890") == s1

    with pytest.raises(SteerConflictError, match="invalid_request"):
        store.submit("req-1", "note", "different text")
    with pytest.raises(SteerConflictError, match="invalid_request"):
        store.submit("req-1", "goal", s1.text)

    store.submit("req-2", "goal", "new explicit goal")
    with pytest.raises(SteerQueueFullError, match="steer_queue_full"):
        store.submit("req-3", "note", "overflow")

    # After reload from disk, pending items and applied ACKs persist
    store2 = SteerStore(tmp_path, max_pending=2)
    assert [i.override_id for i in store2.pending()] == ["req-1", "req-2"]
    store2.applied(["req-1"])
    store3 = SteerStore(tmp_path, max_pending=2)
    assert [i.override_id for i in store3.pending()] == ["req-2"]


def test_steer_arriving_during_slow_write_applies_only_on_safe_boundary(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    store = SteerStore(Path(cfg.session.dir) / "s1")
    transport = LocalSteerTransport(store)
    write_started = threading.Event()
    write_finished = threading.Event()

    class SlowWritePort(ToolPort):
        def read(self, path, offset=0, limit=None):
            return "ok"

        def write(self, path, content):
            write_started.set()
            # Enqueue steer mid-write: must NOT abort write or apply until next step boundary
            store.submit("r-mid", "note", "use strict typing")
            time.sleep(0.05)
            (Path(cfg.workspace.root) / path).write_text(content, encoding="utf-8")
            write_finished.set()
            return "written"

        def search_files(self, pattern, path="."):
            return ""

        def web_search(self, query, limit=5):
            return ""

        def web_fetch(self, url):
            return ""

        def browser_open(self, url):
            return ""

        def browser_click(self, selector, label=""):
            return ""

        def browser_type(self, selector, text):
            return ""

        def browser_screenshot(self):
            return ""

        def spawn(self, role, goal, limits=None):
            return ""

        def wait_children(self):
            return ""

    model = FakeModel([
        act("write", path="a.txt", content="clean-content"),
        act("finish", summary="done with typing"),
    ])
    deps, _ = make_deps(
        model,
        FakeBridge(),
        steer=transport,
        port_factory=lambda _children: SlowWritePort(),
        confirm=lambda *_: True,
    )
    report = run_task(cfg, deps, "initial goal", "s1")
    assert report.stop_reason == "finish"
    assert write_started.is_set() and write_finished.is_set()
    assert (Path(cfg.workspace.root) / "a.txt").read_text(encoding="utf-8") == "clean-content"
    # First model call had NO steer; second call received STEER_HEADER
    assert STEER_HEADER not in str(model.calls[0])
    assert STEER_HEADER in model.calls[1][-1]["content"]
    assert "use strict typing" in model.calls[1][-1]["content"]
    assert store.pending() == []


def test_unapplied_steer_survives_stop_and_applies_on_resume_with_goal_update(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    store = SteerStore(Path(cfg.session.dir) / "s1")
    transport = LocalSteerTransport(store)

    stopped = [False]
    m1 = FakeModel([act("read", path="missing.txt")])

    def should_stop():
        if len(m1.calls) >= 1:
            store.submit("g-1", "goal", "switched target")
            stopped[0] = True
            return True
        return False

    deps1, _ = make_deps(m1, FakeBridge(), steer=transport, should_stop=should_stop, confirm=lambda *_: True)
    rep1 = run_task(cfg, deps1, "old target", "s1")
    assert rep1.stop_reason == "stopped" and stopped[0]
    # Because stop fired before next step, steer stays pending in store
    assert [i.override_id for i in store.pending()] == ["g-1"]

    m2 = FakeModel([act("finish", summary="done new goal")])
    deps2, _ = make_deps(m2, FakeBridge(), steer=transport, confirm=lambda *_: True)
    rep2 = resume_task(cfg, deps2, "s1")
    assert rep2.stop_reason == "finish"
    assert "switched target" in m2.calls[0][-1]["content"]
    assert store.pending() == []
