"""Fencing between claim, workspace preparation and entry into the real runtime."""

import threading

import pytest

from sqwidix.worker_adapter import WorkerError
from test_server_worker import (
    FakeQueue, GatedChat, finish_action, join, make_assignment, make_worker, published_input, run_threaded,
)


@pytest.mark.parametrize(("change", "expected"), [("expire", "lost"), ("revoke", "lost"), ("cancel", "cancelled")])
def test_prepared_attempt_is_fenced_before_entering_runtime(tmp_path, monkeypatch, change, expected):
    now = 100.0

    def clock():
        return now

    root, manifest, digest = published_input(tmp_path, {"input.txt": "immutable input"})
    assignment = make_assignment(input_root=root, input_manifest=manifest, input_digest=digest, expires_at=110.0)
    queue = FakeQueue([assignment], clock=clock)
    chat = GatedChat([finish_action()])
    worker = make_worker(tmp_path, queue, chat=chat, clock=clock)
    prepare = worker._prepare_input

    def prepare_then_change(a, work):
        nonlocal now
        prepare(a, work)
        if change == "expire":
            now = 111.0
        elif change == "revoke":
            queue.revoked.add(a.run_id)
        else:
            queue.cancel.add(a.run_id)

    monkeypatch.setattr(worker, "_prepare_input", prepare_then_change)

    assert worker.run_once()["state"] == expected
    assert chat.calls == 0
    assert not queue.events and not queue.completions
    assert queue.acks == ([assignment.run_id] if change == "cancel" else [])
    attempt = tmp_path / "runs" / assignment.task_id / "attempt-1"
    assert not (attempt / "session").exists()
    assert not (attempt / "result").exists()


def test_attempt_is_reserved_before_copying_input(tmp_path, monkeypatch):
    a = make_assignment()
    first = make_worker(tmp_path, FakeQueue([a]), chat=GatedChat([finish_action()]))
    second_chat = GatedChat([finish_action()])
    second = make_worker(tmp_path, FakeQueue([a]), chat=second_chat)
    copying, release = threading.Event(), threading.Event()
    prepare = first._prepare_input

    def gated_prepare(assignment, work):
        copying.set()
        assert release.wait(10)
        prepare(assignment, work)

    monkeypatch.setattr(first, "_prepare_input", gated_prepare)
    thread, box = run_threaded(first)
    try:
        assert copying.wait(10)
        with pytest.raises(WorkerError, match="attempt directory already exists"):
            second.run_once()
    finally:
        release.set()
        first_view = join(thread, box)
    assert first_view["state"] == "completed"
    assert second_chat.calls == 0


@pytest.mark.parametrize("bad_expiry", [float("nan"), 0.0])
def test_invalid_heartbeat_expiry_does_not_confirm_lease(tmp_path, bad_expiry):
    a = make_assignment()
    chat = GatedChat([finish_action()], block_on=1)

    class InvalidHeartbeat(FakeQueue):
        def heartbeat(self, assignment):
            assert chat.entered.wait(10)
            chat.release.set()
            return bad_expiry

    queue = InvalidHeartbeat([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.01)
    assert worker.run_once()["state"] == "lost"
    assert not queue.completions and not queue.acks
