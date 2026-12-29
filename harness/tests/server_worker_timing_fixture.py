"""Deterministic synthetic revocation timing for ServerWorker tests.

Drives the real ``ServerWorker.run_once`` loop and the real
``harness.server_runtime.run_server_task`` through the worker's own executor.
Heartbeat timing and model entry are observed from actual events rather than
inferred from a requested phase:

* ``before_entry``: the worker's executor is held at an instance-local gate
  before ``run_server_task`` while a real heartbeat revokes the lease.  After
  the worker observes the lease loss and sets its stop event, the gate is
  released and the real runtime starts with ``should_stop`` already true.
  The chat bridge is never called and its ``entered`` signal stays unset.
* ``after_entry``: pre-entry heartbeats stay healthy.  Once the real chat
  bridge reaches its blocking first call, a later real heartbeat revokes the
  lease.  The worker's stop event is observed before the chat gate is released,
  so the reply is discarded by the real ``stop_after_model`` stop check and
  its write action is never executed.

No production module, timeout or provider is modified.  The helper composes
with the existing test-local ``FakeQueue``/``GatedChat``/``make_worker``
objects without importing ``test_server_worker`` (avoiding circular imports).
It owns ``queue.on_beat`` only for the duration of the run and restores both
the queue hook and the instance-level ``_execute`` wrapper in ``finally``.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

from sqwidix.worker_adapter import ServerWorker, WorkerAssignment

Phase = Literal["before_entry", "after_entry"]

_WORKER_THREAD_PREFIX = "harness-worker"


class _TimingQueue(Protocol):
    on_beat: Callable[[Any, Any], None] | None
    revoked: set[str]
    beats: list[str]
    events: list[dict[str, Any]]
    completions: dict[str, Any]
    acks: list[str]


class _GatedChat(Protocol):
    entered: threading.Event
    release: threading.Event
    calls: int


@dataclass(frozen=True)
class RevocationObservation:
    """Observed facts from one synthetic worker/lease-revocation run."""

    phase: str
    run_id: str
    task_id: str
    view: dict[str, Any]
    receipt: dict[str, Any] | None
    beats_before_entry: int
    beats_after_entry: int
    entered_observed: bool
    entered_at_revocation: bool
    revoked_before_entry: bool
    revoked_observed: bool
    chat_calls: int
    completions: int
    cancel_acks: int
    published_events: int
    result_dir_exists: bool
    session_file_exists: bool
    attempt_dir: Path
    result_dir: Path
    worker_thread_alive: bool
    executor_threads_reaped: bool


def run_revocation_case(
    worker: ServerWorker,
    assignment: WorkerAssignment,
    *,
    phase: Phase,
    timeout: float = 10.0,
) -> RevocationObservation:
    """Run one real worker revocation and return only observed evidence.

    ``worker`` must be wired with a ``FakeQueue``-like queue holding
    ``assignment`` and a ``GatedChat``-like chat.  For ``after_entry`` the chat
    must block on its first call (``block_on=1``) and have at least one action.
    """
    if phase not in ("before_entry", "after_entry"):
        raise ValueError(f"unsupported phase: {phase!r}")
    if type(timeout) not in (int, float) or isinstance(timeout, bool) or not (timeout > 0):
        raise ValueError("timeout must be a positive number")

    raw_queue = worker.queue
    raw_chat = worker.chat
    if raw_chat is None or not all(hasattr(raw_chat, name) for name in ("entered", "release", "calls")):
        raise TypeError("worker.chat must expose entered/release/calls like GatedChat")
    if not all(hasattr(raw_queue, name) for name in ("revoked", "beats", "events", "completions", "acks")):
        raise TypeError("worker.queue must expose revoked/beats/events/completions/acks like FakeQueue")
    queue = cast(_TimingQueue, raw_queue)
    chat = cast(_GatedChat, raw_chat)

    baseline_threads = {t.ident for t in threading.enumerate()}
    stop_holder: list[threading.Event] = []
    execute_started = threading.Event()
    release_execution = threading.Event()
    revoked_event = threading.Event()
    beat_counts = {"before": 0, "after": 0}
    entered_at_revocation = {"value": False}

    previous_on_beat = queue.on_beat

    def on_beat(q: Any, current: Any) -> None:
        entered = bool(chat.entered.is_set())
        if entered:
            beat_counts["after"] += 1
        else:
            beat_counts["before"] += 1
        if phase == "after_entry" and not entered:
            return
        if current.run_id not in q.revoked:
            entered_at_revocation["value"] = entered
            q.revoked.add(current.run_id)
            revoked_event.set()

    queue.on_beat = on_beat

    original_execute = worker._execute
    had_instance_execute = "_execute" in worker.__dict__
    previous_instance_execute = worker.__dict__.get("_execute")

    def wrapped_execute(a: Any, work: Path, session_dir: Path, stop: threading.Event) -> Any:
        stop_holder.append(stop)
        execute_started.set()
        if phase == "before_entry" and not release_execution.wait(timeout):
            raise AssertionError("executor gate was not released")
        return original_execute(a, work, session_dir, stop)

    worker._execute = wrapped_execute  # type: ignore[method-assign]

    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["view"] = worker.run_once()
        except BaseException as exc:  # noqa: BLE001 — surface the real worker failure
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True, name="revocation-timing-worker")
    thread.start()
    try:
        if phase == "before_entry":
            if not revoked_event.wait(timeout):
                raise AssertionError("no real heartbeat revoked the lease before entry")
            if not execute_started.wait(timeout):
                raise AssertionError("worker executor did not reach the execution gate")
            if not stop_holder[0].wait(timeout):
                raise AssertionError("worker did not observe lease loss before entry")
            release_execution.set()
        else:
            if not chat.entered.wait(timeout):
                raise AssertionError("chat did not enter before revocation")
            if not revoked_event.wait(timeout):
                raise AssertionError("no real heartbeat revoked the lease after chat entry")
            if not execute_started.wait(timeout):
                raise AssertionError("worker executor did not start")
            if not stop_holder[0].wait(timeout):
                raise AssertionError("worker did not observe lease loss after chat entry")
            chat.release.set()
    finally:
        release_execution.set()
        chat.release.set()
        thread.join(timeout)
        queue.on_beat = previous_on_beat
        if had_instance_execute:
            worker._execute = previous_instance_execute  # type: ignore[method-assign]
        else:
            worker.__dict__.pop("_execute", None)

    if thread.is_alive():
        raise AssertionError("worker thread did not finish after revocation")
    if "error" in box:
        raise box["error"]
    view = box.get("view")
    if not isinstance(view, dict):
        raise AssertionError("worker.run_once() did not return a receipt view")

    lingering = [
        item for item in threading.enumerate()
        if item.ident not in baseline_threads
        and item.is_alive()
        and item.name.startswith(_WORKER_THREAD_PREFIX)
    ]
    if lingering:
        deadline = time.monotonic() + timeout
        while lingering and time.monotonic() < deadline:
            time.sleep(0.005)
            lingering = [
                item for item in threading.enumerate()
                if item.ident not in baseline_threads
                and item.is_alive()
                and item.name.startswith(_WORKER_THREAD_PREFIX)
            ]
    executor_threads_reaped = not lingering

    attempt_dir = worker.runs_root / assignment.task_id / f"attempt-{assignment.attempt_no}"
    result_dir = attempt_dir / "result"
    session_file = attempt_dir / "session" / assignment.session_id / "session.jsonl"
    return RevocationObservation(
        phase=phase,
        run_id=assignment.run_id,
        task_id=assignment.task_id,
        view=dict(view),
        receipt=worker.receipt(assignment.run_id),
        beats_before_entry=beat_counts["before"],
        beats_after_entry=beat_counts["after"],
        entered_observed=bool(chat.entered.is_set()),
        entered_at_revocation=entered_at_revocation["value"],
        revoked_before_entry=not entered_at_revocation["value"],
        revoked_observed=assignment.run_id in queue.revoked,
        chat_calls=int(chat.calls),
        completions=len(queue.completions),
        cancel_acks=len(queue.acks),
        published_events=len(queue.events),
        result_dir_exists=result_dir.exists(),
        session_file_exists=session_file.is_file(),
        attempt_dir=attempt_dir,
        result_dir=result_dir,
        worker_thread_alive=thread.is_alive(),
        executor_threads_reaped=executor_threads_reaped,
    )


__all__ = ["Phase", "RevocationObservation", "run_revocation_case"]
