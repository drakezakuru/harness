"""Tests for `CancelToken` cooperative cancellation with zero leaked child threads (`B5`)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from harness.children import ChildManager, ChildReport, ROLES
from harness.limits import Limits
from harness.loop import run_task
from harness.stop import CancelToken


def test_cancel_token_prevents_unstarted_children_and_leaves_zero_alive_threads() -> None:
    token = CancelToken()
    worker_threads: list[threading.Thread] = []
    started_first = threading.Event()
    finish_first = threading.Event()

    def runner(cid, role, goal, depth, rights, *, limits=None):
        t = threading.current_thread()
        if t is not threading.main_thread():
            worker_threads.append(t)
        if cid == "root.1":
            started_first.set()
            token.request("interrupt", reason="test")
            time.sleep(0.02)
            finish_first.set()
        return ChildReport(cid, role, "ok", False, "finish")

    mgr = ChildManager(runner, Limits(max_children=4), depth=0, parent_rights=ROLES["lead"], cancel=token)
    # Reader runs in a worker thread, flips CancelToken, then subsequent writer must not launch.
    mgr.spawn("researcher", "first")
    mgr.spawn("coder", "second")
    mgr.spawn("researcher", "third")
    summary = mgr.wait_children()
    assert started_first.is_set() and finish_first.is_set()
    assert "root.1 (researcher): ok" in summary
    assert "остановлено до запуска" in summary
    # Zero child worker threads left alive after wait_children returns
    assert worker_threads and all(not t.is_alive() for t in worker_threads)


def test_interrupt_cancel_token_sets_aborted_in_report(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    token = CancelToken()

    class CancellingModel(FakeModel):
        def complete(self, messages):
            if len(self.calls) == 1:
                token.request("interrupt", reason="user")
            return super().complete(messages)

    model = CancellingModel([act("read", path="missing.txt"), act("finish", summary="never reached")])
    deps, _ = make_deps(model, FakeBridge(), cancel=token)
    # Trigger cancel right on step boundary after step 1 check
    token.request("interrupt", reason="user")
    rep = run_task(cfg, deps, "t", "s1")
    assert rep.stop_reason == "stopped"
    assert rep.aborted is True
    assert rep.exit_code == 1
    assert model.calls == []
