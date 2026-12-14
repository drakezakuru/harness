"""Wave 4 Zone Z4C-TOOLS-SUBAGENTS tests (`H08-S06-04` and `H08-S10-11`)."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.acp import AcpServer
from sqwidix.background import (
    AUTO_BACKGROUND_NEVER_ACTIONS,
    AutoBackgroundResult,
    BackgroundTasks,
    DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS,
    format_auto_background_response,
    validate_auto_background_timeout_ms,
)
from sqwidix.persistent_worker import (
    SeatStopPrecondition as PWSeatStopPrecondition,
    WorkerLiveness as PWWorkerLiveness,
    WorkerSeat as PWWorkerSeat,
    checked_seat_stop as pw_checked_seat_stop,
    liveness_from_snapshot,
)
from sqwidix.port import ToolError
from sqwidix.subagent_registry import (
    ACTIVITY_LIVENESS_VALUES,
    RESUMABILITY_VALUES,
    SESSION_LIVENESS_VALUES,
    SeatStopPrecondition,
    WorkerLiveness,
    WorkerSeat,
    checked_seat_stop,
    classify_worker_liveness,
)
from sqwidix.tools import AutoBackgroundToolPort, LocalPort


# ---------------------------------------------------------------------------
# H08-S06-04: Auto-backgrounding long-running tool calls
# ---------------------------------------------------------------------------


def test_auto_background_timeout_ms_validation() -> None:
    assert DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS == 0
    assert validate_auto_background_timeout_ms(0) == 0
    assert validate_auto_background_timeout_ms(3000) == 3000
    assert validate_auto_background_timeout_ms(10000) == 10000
    for bad in (-1, -100, True, False, 3.5, "3000", None):
        with pytest.raises(ValueError):
            validate_auto_background_timeout_ms(bad)  # type: ignore[arg-type]


def test_auto_background_disabled_runs_synchronously() -> None:
    bg = BackgroundTasks(auto_background_timeout_ms=0)
    res = bg.run_with_auto_background("read", {"path": "a.txt"}, lambda: "hello")
    assert res.backgrounded is False
    assert res.task_id is None
    assert res.result == "hello"
    assert bg.running() == []
    assert bg.drain() == []


def test_auto_background_fast_tool_returns_sync_and_no_duplicate_event() -> None:
    bg = BackgroundTasks(auto_background_timeout_ms=500)
    res = bg.run_with_auto_background("grep", {"pattern": "x"}, lambda: "match:1")
    assert isinstance(res, AutoBackgroundResult)
    assert res.backgrounded is False
    assert res.task_id is None
    assert res.result == "match:1"
    assert bg.running() == []
    assert bg.drain() == []

    with pytest.raises(ToolError, match="boom"):
        bg.run_with_auto_background("read", {"path": "x"}, lambda: (_ for _ in ()).throw(ToolError("boom")))
    assert bg.drain() == []


def test_auto_background_slow_tool_transitions_without_cancelling() -> None:
    release = threading.Event()
    started = threading.Event()
    completed = threading.Event()

    def slow_tool() -> str:
        started.set()
        release.wait(timeout=5.0)
        completed.set()
        return "slow-output-ok"

    bg = BackgroundTasks(auto_background_timeout_ms=40)
    res = bg.run_with_auto_background("web_fetch", {"url": "https://example.test"}, slow_tool)
    assert started.is_set()
    assert res.backgrounded is True
    assert res.task_id is not None and res.task_id.startswith("bg-")
    assert res.task_id in bg.running()
    assert not completed.is_set()

    payload = json.loads(format_auto_background_response(res))
    assert payload["backgrounded"] is True
    assert payload["task_id"] == res.task_id
    assert payload["action"] == "web_fetch"

    # Let the uncancelled operation complete and verify tracked completion event.
    release.set()
    ev = bg.wait_for(res.task_id, timeout_s=5.0)
    assert ev is not None
    assert ev.ok is True
    assert ev.cancelled is False
    assert ev.result == "slow-output-ok"
    assert bg.running() == []


def test_wait_children_is_never_auto_backgrounded() -> None:
    assert "wait_children" in AUTO_BACKGROUND_NEVER_ACTIONS
    bg = BackgroundTasks(auto_background_timeout_ms=20)

    def slow_wait() -> str:
        time.sleep(0.06)
        return "all-children-done"

    res = bg.run_with_auto_background("wait_children", {}, slow_wait)
    assert res.backgrounded is False
    assert res.task_id is None
    assert res.result == "all-children-done"
    assert bg.running() == []
    assert bg.drain() == []


class _SlowChildManager:
    def __init__(self, delay_s: float = 0.06) -> None:
        self.delay_s = delay_s
        self._live = {"c-1", "c-2"}
        self._lock = threading.Lock()
        self._background_threads: dict[str, Any] = {}

    def wait_children(self) -> str:
        time.sleep(self.delay_s)
        return "children-finished"

    def wait_child(self, child_id: str) -> str:
        time.sleep(self.delay_s)
        return f"child-{child_id}-finished"


class _SlowWebClient:
    def __init__(self, release: threading.Event) -> None:
        self._release = release

    def search(self, query: str, limit: int) -> str:
        return f"search:{query}:{limit}"

    def fetch(self, url: str) -> str:
        self._release.wait(timeout=5.0)
        return f"fetched:{url}"


def test_auto_background_tool_port_and_local_port(tmp_path: Path) -> None:
    release = threading.Event()
    local = LocalPort(
        tmp_path,
        web=_SlowWebClient(release),
        children=_SlowChildManager(delay_s=0.06),  # type: ignore[arg-type]
        auto_background_timeout_ms=30,
    )
    assert local.auto_background_timeout_ms == 30
    local.auto_background_timeout_ms = 40
    assert local.auto_background_timeout_ms == 40

    port = AutoBackgroundToolPort(local, auto_background_timeout_ms=40)

    # Slow web_fetch auto-backgrounds and returns structured JSON with task_id & backgrounded=True.
    raw = port.web_fetch("https://slow.example")
    data = json.loads(raw)
    assert data["backgrounded"] is True
    assert isinstance(data["task_id"], str) and data["task_id"].startswith("bg-")
    assert data["action"] == "web_fetch"

    # wait_children is NEVER auto-backgrounded even though delay (60ms) > threshold (40ms).
    wait_out = port.wait_children()
    assert wait_out == "children-finished"

    # Unblock background web_fetch and verify it finishes without being cancelled.
    release.set()
    ev = port.background_tasks.wait_for(data["task_id"], timeout_s=5.0)
    assert ev is not None and ev.ok is True
    assert "fetched:https://slow.example" in ev.result


# ---------------------------------------------------------------------------
# H08-S10-11: 3-axis worker liveness taxonomy
# ---------------------------------------------------------------------------


def test_worker_liveness_taxonomy_honest_defaults_and_validation() -> None:
    default = WorkerLiveness()
    assert default.session == "not_verified"
    assert default.activity == "not_verified"
    assert default.resumability == "not_verified"
    assert default.is_verified is False
    assert default.is_live is False
    assert default.as_dict()["verified"] is False

    for axis_kwargs in (
        {"session": "probably_alive"},
        {"activity": "maybe_running"},
        {"resumability": "guess_yes"},
    ):
        with pytest.raises(ValueError):
            WorkerLiveness(**axis_kwargs)  # type: ignore[arg-type]

    assert {"unknown", "not_verified"} <= SESSION_LIVENESS_VALUES
    assert {"unknown", "not_verified"} <= ACTIVITY_LIVENESS_VALUES
    assert {"unknown", "not_verified"} <= RESUMABILITY_VALUES


def test_classify_worker_liveness_never_guesses() -> None:
    unprobed = classify_worker_liveness()
    assert (unprobed.session, unprobed.activity, unprobed.resumability) == (
        "not_verified", "not_verified", "not_verified"
    )

    failed_probe = classify_worker_liveness(probe_failed=True, evidence="timeout")
    assert (failed_probe.session, failed_probe.activity, failed_probe.resumability) == (
        "unknown", "unknown", "unknown"
    )
    assert failed_probe.evidence == "timeout"

    # executing=False with unknown pending_children must NOT claim quiescent/idle.
    partial = classify_worker_liveness(session_alive=True, executing=False, pending_children=None)
    assert partial.session == "active"
    assert partial.activity == "unknown"
    assert partial.resumability == "not_verified"

    live = classify_worker_liveness(
        session_alive=True, executing=True, has_resume_state=True, verified_at=12.5,
    )
    assert (live.session, live.activity, live.resumability) == ("active", "running", "resumable")
    assert live.is_verified is True
    assert live.is_live is True

    reconcile = classify_worker_liveness(
        session_alive=False, executing=False, pending_children=0, execution_unknown=True,
    )
    assert (reconcile.session, reconcile.activity, reconcile.resumability) == (
        "exited", "quiescent", "requires_reconciliation"
    )


def test_persistent_worker_liveness_from_snapshot_pure_stdlib() -> None:
    none_liveness = liveness_from_snapshot(None)
    assert isinstance(none_liveness, PWWorkerLiveness)
    assert none_liveness.session == "not_verified"
    assert none_liveness.activity == "not_verified"
    assert none_liveness.resumability == "not_verified"

    running = liveness_from_snapshot({"executing": True, "pending_children": ["c1"]}, has_resume_state=True)
    assert running.session == "active"
    assert running.activity == "running"
    assert running.resumability == "resumable"

    crashed = liveness_from_snapshot(
        {"executing": False, "pending_children": [], "exited": True},
        execution_unknown=True,
    )
    assert crashed.session == "exited"
    assert crashed.activity == "quiescent"
    assert crashed.resumability == "requires_reconciliation"


# ---------------------------------------------------------------------------
# H08-S10-11: Precondition check before forced stop (checked-seat-stop)
# ---------------------------------------------------------------------------


def test_checked_seat_stop_verifies_preconditions_and_refuses_stale_requests() -> None:
    active_liveness = WorkerLiveness(session="active", activity="running", resumability="resumable")
    seat = WorkerSeat(
        worker_id="w-1",
        seat_id="seat-A",
        run_epoch=3,
        session_id="sess-9",
        liveness=active_liveness,
    )

    calls: list[str] = []

    def stop_fn(target: WorkerSeat) -> bool:
        calls.append(target.worker_id)
        return True

    # 1. Missing seat
    r_missing = checked_seat_stop(None, SeatStopPrecondition(worker_id="w-1", seat_id="seat-A"), stop_fn)
    assert r_missing.ok is False and r_missing.stopped is False and r_missing.reason == "seat_missing"
    assert r_missing.action == "checked-seat-stop"

    # 2. Seat mismatch
    r_seat = checked_seat_stop(seat, SeatStopPrecondition(worker_id="w-1", seat_id="seat-B"), stop_fn)
    assert r_seat.ok is False and r_seat.reason == "seat_id_mismatch"

    # 3. Worker identity mismatch
    r_worker = checked_seat_stop(seat, SeatStopPrecondition(worker_id="w-2", seat_id="seat-A"), stop_fn)
    assert r_worker.ok is False and r_worker.reason == "worker_id_mismatch"

    # 4. Stale run_epoch
    r_epoch = checked_seat_stop(
        seat,
        SeatStopPrecondition(worker_id="w-1", seat_id="seat-A", expected_run_epoch=2),
        stop_fn,
    )
    assert r_epoch.ok is False and r_epoch.reason == "stale_run_epoch"

    # 5. Session mismatch
    r_sess = checked_seat_stop(
        seat,
        SeatStopPrecondition(worker_id="w-1", seat_id="seat-A", expected_session_id="sess-old"),
        stop_fn,
    )
    assert r_sess.ok is False and r_sess.reason == "session_id_mismatch"

    # 6. Already stopped / exited
    stopped_seat = WorkerSeat(
        worker_id="w-1", seat_id="seat-A", run_epoch=3, session_id="sess-9",
        liveness=WorkerLiveness(session="exited", activity="quiescent", resumability="non_resumable"),
    )
    r_already = checked_seat_stop(stopped_seat, SeatStopPrecondition(worker_id="w-1", seat_id="seat-A"), stop_fn)
    assert r_already.ok is False and r_already.reason == "already_stopped"

    # 7. Unverified liveness refused by default (fail-closed)
    unverified_seat = WorkerSeat(worker_id="w-1", seat_id="seat-A", run_epoch=3, session_id="sess-9")
    r_unver = checked_seat_stop(unverified_seat, SeatStopPrecondition(worker_id="w-1", seat_id="seat-A"), stop_fn)
    assert r_unver.ok is False and r_unver.reason == "liveness_unverified"
    assert calls == []

    # 8. Valid preconditions succeed via both subagent_registry and persistent_worker re-export
    r_ok = pw_checked_seat_stop(
        PWWorkerSeat(
            worker_id="w-1", seat_id="seat-A", run_epoch=3, session_id="sess-9",
            liveness=active_liveness,
        ),
        PWSeatStopPrecondition(
            worker_id="w-1", seat_id="seat-A", expected_run_epoch=3, expected_session_id="sess-9",
        ),
        stop_fn,
    )
    assert r_ok.ok is True and r_ok.stopped is True and r_ok.reason == "stopped"
    assert r_ok.liveness is not None and r_ok.liveness.session == "stopped"
    assert calls == ["w-1"]

    # 9. allow_unverified=True permits explicit forced stop on unverified seat
    r_force = checked_seat_stop(
        unverified_seat,
        SeatStopPrecondition(worker_id="w-1", seat_id="seat-A", allow_unverified=True),
        stop_fn,
    )
    assert r_force.ok is True and r_force.stopped is True
    assert calls == ["w-1", "w-1"]


# ---------------------------------------------------------------------------
# H08-S10-11: Progress notifications during long wait_children / acp.py
# ---------------------------------------------------------------------------


def test_local_port_wait_children_emits_progress_notifications(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    children = _SlowChildManager(delay_s=0.12)
    port = LocalPort(tmp_path, children=children)  # type: ignore[arg-type]

    result = port.wait_children_with_progress(
        progress_callback=lambda ev: events.append(ev),
        progress_interval_s=0.025,
    )
    assert result == "children-finished"
    assert len(events) >= 2
    for ev in events:
        assert ev["type"] == "wait_children_progress"
        assert ev["elapsed_s"] >= 0.0
        assert ev["active_count"] == 2
        worker_ids = {w["worker_id"] for w in ev["active_workers"]}
        assert worker_ids == {"c-1", "c-2"}


def test_acp_server_emits_periodic_progress_for_wait_children(tmp_path: Path) -> None:
    import io

    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="done")]))
    stdout = io.StringIO()
    stdin = io.StringIO("")
    workers_snapshot = [
        {
            "worker_id": "child-1",
            "liveness": WorkerLiveness(session="active", activity="running", resumability="not_verified").as_dict(),
        }
    ]
    server = AcpServer(
        cfg,
        deps=deps,
        stdin=stdin,
        stdout=stdout,
        wait_progress_interval_s=0.025,
        active_workers_provider=lambda: workers_snapshot,
    )
    session_id = server._request("session/new", {"cwd": str(tmp_path)})["sessionId"]
    session = server._session(session_id)
    assert session is not None

    # Simulate a long wait_children lifecycle via _tool_event
    server._tool_event(session, {"action": "wait_children", "step": 1, "phase": "start", "label": "wait_children"})
    time.sleep(0.09)
    # Also test explicit phase="progress" forwarding
    server._tool_event(
        session,
        {
            "action": "wait_children",
            "step": 1,
            "phase": "progress",
            "label": "wait_children",
            "elapsed_s": 0.1,
            "active_workers": workers_snapshot,
        },
    )
    server._tool_event(session, {"action": "wait_children", "step": 1, "phase": "done", "label": "wait_children", "note": "ok"})
    server._shutdown()

    messages = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    updates = [m["params"]["update"] for m in messages if m.get("method") == "session/update"]
    progress_updates = [u for u in updates if u.get("sessionUpdate") == "tool_call_update" and "progress" in u]
    completed_updates = [u for u in updates if u.get("sessionUpdate") == "tool_call_update" and u.get("status") == "completed"]

    assert len(progress_updates) >= 2
    for pu in progress_updates:
        assert pu["status"] == "in_progress"
        assert pu["progress"]["elapsed_s"] >= 0.0
        assert pu["progress"]["active_count"] == 1
        assert pu["progress"]["active_workers"][0]["worker_id"] == "child-1"
    assert len(completed_updates) == 1
