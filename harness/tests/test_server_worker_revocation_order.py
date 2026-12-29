"""Revocation ordering around the real worker's first model entry.

These bounded synthetic comparisons drive the real ``ServerWorker.run_once``
loop and real ``run_server_task`` through the shared committed
``server_worker_timing_fixture`` helper with the existing 20ms heartbeat.
No provider, network, production timeout, or production module change is used.

* Before first model entry: an actual heartbeat revokes the lease while the
  executor is still held before the runtime; after release the runtime starts
  with ``should_stop`` already set, so the chat bridge is never called or
  entered.
* After model entry then release: earlier heartbeats stay healthy until the
  real gated chat call is entered, then a later heartbeat revokes the lease.
  The released reply is a write action that must be suppressed by the real
  runtime stop check rather than executed.
"""

from __future__ import annotations

import json
from typing import Any

from server_worker_timing_fixture import RevocationObservation, run_revocation_case
from test_server_worker import (
    FakeQueue,
    GatedChat,
    finish_action,
    make_assignment,
    make_worker,
    write_action,
)

HEARTBEAT_EVERY = 0.02


def _assert_lost_and_reaped(observation: RevocationObservation, assignment) -> None:
    """Assert the actual worker/runtime lifecycle and cleanup evidence."""
    expected_view = {
        "run_id": assignment.run_id,
        "task_id": assignment.task_id,
        "state": "lost",
        "result": None,
    }
    assert observation.run_id == assignment.run_id
    assert observation.task_id == assignment.task_id
    assert observation.view == expected_view
    assert observation.receipt == expected_view
    assert observation.revoked_observed is True
    assert observation.beats_before_entry + observation.beats_after_entry >= 1
    assert observation.completions == 0
    assert observation.cancel_acks == 0
    assert observation.published_events == 0
    assert observation.result_dir_exists is False
    assert observation.result_dir == observation.attempt_dir / "result"
    assert not observation.result_dir.exists()
    assert observation.worker_thread_alive is False
    assert observation.executor_threads_reaped is True
    assert observation.session_file_exists is True

    session_file = (
        observation.attempt_dir / "session" / assignment.session_id / "session.jsonl"
    )
    assert session_file.is_file()
    lifecycle: list[dict[str, Any]] = []
    for line in session_file.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("kind") in ("agent_started", "report"):
            lifecycle.append(record)
    started = [record for record in lifecycle if record["kind"] == "agent_started"]
    reports = [record for record in lifecycle if record["kind"] == "report"]
    assert started and started[0].get("agent") == "root"
    assert started[0].get("role") == "coder"
    assert reports and reports[-1].get("stop_reason") == "stopped"
    assert reports[-1].get("partial") is True


def test_revocation_before_first_model_entry_never_enters_chat(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=HEARTBEAT_EVERY)
    assert worker.heartbeat_every == HEARTBEAT_EVERY

    observation = run_revocation_case(worker, a, phase="before_entry", timeout=10.0)

    _assert_lost_and_reaped(observation, a)
    assert observation.beats_before_entry >= 1
    assert observation.beats_after_entry == 0
    assert observation.entered_observed is False
    assert observation.entered_at_revocation is False
    assert observation.revoked_before_entry is True
    assert observation.chat_calls == 0
    assert not chat.entered.is_set()
    assert chat.calls == 0
    assert not (observation.attempt_dir / "work" / "out.txt").exists()


def test_revocation_after_entry_suppresses_released_write(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=HEARTBEAT_EVERY)
    assert worker.heartbeat_every == HEARTBEAT_EVERY

    observation = run_revocation_case(worker, a, phase="after_entry", timeout=10.0)

    _assert_lost_and_reaped(observation, a)
    assert observation.entered_observed is True
    assert observation.entered_at_revocation is True
    assert observation.revoked_before_entry is False
    assert observation.beats_after_entry >= 1
    assert observation.chat_calls == 1
    assert chat.entered.is_set()
    assert chat.calls == 1
    assert not (observation.attempt_dir / "work" / "out.txt").exists()
