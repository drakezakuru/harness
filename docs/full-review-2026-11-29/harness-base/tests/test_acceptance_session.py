"""AC-04..AC-06: session lifecycle, capability handles and exit evidence."""

from __future__ import annotations

import dataclasses
import json
import os
import threading

import pytest

from hermesrooms.session import (
    LifecycleError,
    LifecycleService,
    SubagentLaunchRequest,
    SubagentState,
    detect_unclean_exit,
    mark_exited,
    read_sentinel,
    record_startup,
)


class Parent:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.provider = "own"


def test_ac04_launch_status_wait_result_and_late_cancel() -> None:
    calls: list[str] = []
    release = threading.Event()

    def runner(request: SubagentLaunchRequest) -> dict:
        calls.append(request.goal)
        release.wait(timeout=5.0)
        return {"status": "completed", "summary": "done", "api_calls": 1}

    service = LifecycleService(lambda: Parent("s1"), runner=runner)
    handle = service.launch(SubagentLaunchRequest(goal="analyse"))
    assert handle.capability and handle.parent_session_id == "s1"

    not_ready = service.result(handle)
    assert not_ready.ready is False
    assert not_ready.diagnostic == "NOT_READY"
    timed_out = service.wait(handle, timeout_seconds=0.01)
    assert timed_out.completed is False and timed_out.timed_out is True

    release.set()
    terminal = service.wait(handle, timeout_seconds=3.0)
    assert terminal.completed is True
    assert terminal.state is SubagentState.SUCCEEDED

    result = service.result(handle)
    assert result.ready is True
    assert result.summary == "done"
    assert result.result_hash is not None
    assert calls == ["analyse"]

    cancelled = service.cancel(handle, reason="too late")
    assert cancelled.already_terminal is True
    service.shutdown(wait=True)


def test_ac05_forged_handles_never_run_work() -> None:
    calls: list[int] = []
    service = LifecycleService(
        lambda: Parent("s1"),
        runner=lambda request: calls.append(1) or {"status": "completed", "summary": "ok"},
    )
    good = service.launch(SubagentLaunchRequest(goal="real", correlation_id="c1"))
    service.wait(good, timeout_seconds=3.0)
    assert len(calls) == 1

    for forged in (
        dataclasses.replace(good, created_at=good.created_at + 1.0),
        dataclasses.replace(good, parent_session_id="other"),
        dataclasses.replace(good, depth="deep"),
        dataclasses.replace(good, capability="0" * 64),
    ):
        status = service.status(forged)
        assert status.state is SubagentState.UNKNOWN
        assert status.diagnostic == "UNKNOWN_HANDLE"
        assert service.result(forged).diagnostic == "UNKNOWN_HANDLE"
        assert service.reconnect(forged).connected is False
        assert service.cancel(forged, reason="forged").unknown_handle is True
    assert len(calls) == 1

    with pytest.raises(LifecycleError):
        service.launch(SubagentLaunchRequest(goal=""))
    with pytest.raises(LifecycleError):
        service.launch(SubagentLaunchRequest(goal="x", role="root"))
    with pytest.raises(LifecycleError):
        service.launch(SubagentLaunchRequest(goal="x", blocked_tools=("shell",)))
    with pytest.raises(LifecycleError):
        service.launch(SubagentLaunchRequest(goal="dup", correlation_id="c1"))
    with pytest.raises(LifecycleError):
        service.launch(SubagentLaunchRequest(goal="x", parent_session_id="mismatch"))
    with pytest.raises(LifecycleError):
        type(good).from_dict({"unexpected": 1})
    assert len(calls) == 1
    service.shutdown(wait=True)


def test_ac06_unclean_exit_sentinel_and_clean_exit(tmp_path) -> None:
    sentinel = tmp_path / "state" / "gateway.lifecycle.json"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text(
        json.dumps({"phase": "running", "pid": 999997, "start_time": 10.0, "started_at": "before"}),
        encoding="utf-8",
    )
    evidence = detect_unclean_exit(sentinel, alive=lambda pid, create_time: False)
    assert evidence is not None and evidence["prior_pid"] == 999997
    assert detect_unclean_exit(sentinel, alive=lambda pid, create_time: True) is None

    claim_evidence = record_startup(sentinel, pid=os.getpid())
    assert claim_evidence is not None
    assert read_sentinel(sentinel)["phase"] == "running"
    assert mark_exited(sentinel) is True
    assert read_sentinel(sentinel)["phase"] == "exited"

    sentinel.write_text(json.dumps({"phase": "running", "pid": 999997}), encoding="utf-8")
    assert mark_exited(sentinel, pid=os.getpid()) is False
    assert read_sentinel(sentinel)["phase"] == "running"
