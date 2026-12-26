"""Measured serial/ordered-two-worker conformance over a sealed offline bundle.

The only inputs are the existing sealed investigation manifest and an optional,
explicitly named prior JSON report in the same private fixture.  Operations are
fixed by this module: a byte-digest observation and the investigation structure
inspector.  Threads receive immutable roots, never filesystem paths to open or
callbacks selected by JSON.  Complete replay is parent-only re-evaluation and
starts no workers; resume can reuse a committed baseline without repeating it.

Elapsed nanoseconds and completion order are measurements, not semantic proof.
Semantic digests cover ordered, parent-validated outcomes only.  An equivalent
report therefore does not assert a speedup, model correctness, or verification
by a provider.  No report writer is provided: callers choose whether to save
stdout themselves and may later name that private file with ``--verify``.
"""
from __future__ import annotations

import hashlib
import math
import threading
import time
from dataclasses import dataclass, field

from .nextgen_investigation import (
    InvestigationError,
    _SealedRoot,
    _check_manifest_depth,
    _digest as _sealed_digest,
    _inspect_roots,
    _load_bundle,
    _read_raw,
    _relative_evidence_path,
    _reopen_bundle,
    _sha,
)
from .nextgen_policy import PolicyError, RootBinding
from .nextgen_supervisor import FileObservationPort
from .nextgen_work import WorkError, canonical_json, load_json_object

REPORT_FORMAT = "nextgen.offline-conformance-report.v1"
MAX_REPORT_BYTES = 32 * 1024
MAX_CASES = 8
_OPERATIONS = ("digest-sha256", "inspect-structure")
_PHASE_SECONDS_MIN = 0.05
_PHASE_SECONDS_MAX = 30.0
_MAX_ELAPSED_NS = (1 << 63) - 1
_TIMING_NOTE = (
    "Monotonic per-phase measurements on this host; tiny samples and scheduling "
    "variation do not establish a speedup. Timing and finish order are excluded "
    "from semantic_digest."
)
_MISSING = object()


class ConformanceError(WorkError):
    """Stable invocation or report error without input or controller text."""


class ConformanceSignal(Exception):
    """Trusted-test cancellation signal; only a closed code set reaches output."""

    def __init__(self, code: str):
        super().__init__()
        self.code = code


class ConformanceController:
    """Explicit trusted-parent test seam; the CLI never constructs a controller.

    Operation hooks execute in an admitted worker. ``joined`` executes in the
    parent only after a thread has been confirmed joined and must not block.
    These hooks are not serialized into or selected by evidence JSON.
    """

    def before_operation(self, phase: str, case: _Case) -> None:
        del phase, case

    def after_operation(self, phase: str, case: _Case, outcome: dict):
        del phase, case
        return outcome

    def joined(self, phase: str, case: _Case) -> None:
        del phase, case


@dataclass(frozen=True)
class _Case:
    index: int
    root: _SealedRoot
    operation: str

    def public(self) -> dict[str, object]:
        return {
            "index": self.index,
            "operation": self.operation,
            "root_alias": self.root.alias,
            "root_path": self.root.path,
            "root_sha256": self.root.sha256,
        }


@dataclass
class _Slot:
    case: _Case
    thread: threading.Thread | None = None
    receipt: object = _MISSING
    start_attempted: bool = False
    registered: bool = False
    start_failed: bool = False
    joined: bool = False
    cleanup_attempted: bool = False
    joined_notified: bool = False


@dataclass(frozen=True)
class _Fault:
    code: str


@dataclass
class _Execution:
    condition: threading.Condition = field(default_factory=threading.Condition)
    stop: threading.Event = field(default_factory=threading.Event)
    active: dict[int, _Slot] = field(default_factory=dict)
    pending: dict[int, _Slot] = field(default_factory=dict)
    reserved_paths: dict[str, int] = field(default_factory=dict)
    finished: list[int] = field(default_factory=list)
    finish_order: list[int] = field(default_factory=list)
    admitted: int = 0
    start_attempts: int = 0
    max_in_flight: int = 0


@dataclass(frozen=True)
class _Workload:
    manifest_sha256: str
    source_digest: str
    anchors: tuple[dict[str, object], ...]
    tasks: tuple[_Case, ...]
    public_tasks: tuple[dict[str, object], ...]
    expected: tuple[dict[str, object], ...]
    inputs_digest: str
    roots: tuple[_SealedRoot, ...]


def _fail(code: str) -> None:
    raise ConformanceError("conformance:" + code)


def _digest_json(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _unknown(case: _Case, code: str) -> dict[str, object]:
    return {
        "index": case.index,
        "operation": case.operation,
        "root_alias": case.root.alias,
        "root_sha256": case.root.sha256,
        "status": "unknown",
        "error": code,
        "result_digest": None,
        "summary": None,
    }


def _execute_case(case: _Case) -> dict[str, object]:
    """Execute one closed operation over immutable bytes; no caller parameters."""
    root = case.root
    if case.operation == "digest-sha256":
        observed = _sha(root.data)
        if observed != root.sha256 or len(root.data) != root.byte_count:
            raise ConformanceSignal("source_digest_mismatch")
        summary = {
            "algorithm": "sha256",
            "byte_count": len(root.data),
            "digest": observed,
        }
    elif case.operation == "inspect-structure":
        findings = _inspect_roots([root])
        summary = {
            "finding_count": len(findings),
            "findings_digest": _digest_json(findings),
        }
    else:
        raise ConformanceSignal("operation_registry")
    semantic = {
        "operation": case.operation,
        "root_alias": root.alias,
        "root_sha256": root.sha256,
        "summary": summary,
    }
    return {
        "index": case.index,
        "operation": case.operation,
        "root_alias": root.alias,
        "root_sha256": root.sha256,
        "status": "completed",
        "error": None,
        "result_digest": _digest_json(semantic),
        "summary": summary,
    }


def _build_workload(manifest_raw: bytes, roots: list[_SealedRoot]) -> _Workload:
    immutable_roots = tuple(roots)
    tasks = []
    # Operation-major ordering puts distinct roots in the first two admissions.
    for operation in _OPERATIONS:
        for root in immutable_roots:
            tasks.append(_Case(len(tasks), root, operation))
    if not 1 <= len(tasks) <= MAX_CASES:
        _fail("case_bounds")
    expected = tuple(_execute_case(case) for case in tasks)
    public_tasks = tuple(case.public() for case in tasks)
    manifest_sha256 = _sha(manifest_raw)
    source_digest = _sealed_digest(manifest_sha256, roots)
    anchors = tuple(root.anchor() for root in immutable_roots)
    inputs_digest = _digest_json({"source_digest": source_digest, "tasks": public_tasks})
    return _Workload(
        manifest_sha256=manifest_sha256,
        source_digest=source_digest,
        anchors=anchors,
        tasks=tuple(tasks),
        public_tasks=public_tasks,
        expected=expected,
        inputs_digest=inputs_digest,
        roots=immutable_roots,
    )


def _is_stopped(execution: _Execution, external: threading.Event | None) -> bool:
    return execution.stop.is_set() or (external is not None and external.is_set())


def _remaining_ns(deadline_ns: int) -> int:
    return deadline_ns - time.monotonic_ns()


def _worker(
    execution: _Execution,
    slot: _Slot,
    gate: threading.Event,
    deadline_ns: int,
    phase: str,
    controller: ConformanceController,
    external_cancel: threading.Event | None,
) -> None:
    """Return only a candidate receipt; the parent remains the sole validator."""
    case = slot.case
    try:
        remaining = _remaining_ns(deadline_ns)
        if remaining <= 0 or not gate.wait(timeout=max(0.0, remaining / 1_000_000_000)):
            slot.receipt = _Fault("deadline_exceeded")
            return
        if _is_stopped(execution, external_cancel):
            slot.receipt = _Fault("cancelled")
            return
        try:
            controller.before_operation(phase, case)
        except ConformanceSignal as exc:
            code = exc.code if exc.code in {"context_aborted", "cancelled"} else "worker_controller_failed"
            slot.receipt = _Fault(code)
            return
        except BaseException:
            slot.receipt = _Fault("worker_controller_failed")
            return
        if _is_stopped(execution, external_cancel) or _remaining_ns(deadline_ns) <= 0:
            slot.receipt = _Fault("cancelled" if _is_stopped(execution, external_cancel) else "deadline_exceeded")
            return
        try:
            outcome = _execute_case(case)
        except ConformanceSignal as exc:
            slot.receipt = _Fault(exc.code if exc.code == "source_digest_mismatch" else "operation_failed")
            return
        except BaseException:
            slot.receipt = _Fault("operation_failed")
            return
        try:
            candidate = controller.after_operation(phase, case, outcome)
        except ConformanceSignal as exc:
            code = exc.code if exc.code in {"context_aborted", "cancelled"} else "worker_controller_failed"
            slot.receipt = _Fault(code)
            return
        except BaseException:
            slot.receipt = _Fault("worker_controller_failed")
            return
        if _is_stopped(execution, external_cancel):
            slot.receipt = _Fault("cancelled")
            return
        if _remaining_ns(deadline_ns) <= 0:
            slot.receipt = _Fault("deadline_exceeded")
            return
        if candidate is not None:
            slot.receipt = candidate
        # None deliberately remains a missing receipt, never a successful zero.
    finally:
        with execution.condition:
            execution.finished.append(case.index)
            execution.finish_order.append(case.index)
            execution.condition.notify_all()


def _consume_receipt(execution: _Execution, slot: _Slot, expected) -> dict[str, object]:
    case = slot.case
    receipt = slot.receipt
    if receipt is _MISSING:
        return _unknown(case, "worker_receipt_missing")
    if isinstance(receipt, _Fault):
        return _unknown(case, receipt.code)
    if type(receipt) is not dict or receipt != expected[case.index]:
        return _unknown(case, "worker_result_mismatch")
    # Never expose or retain the worker-owned object after exact comparison.
    return dict(expected[case.index])


def _phase_base(workload: _Workload, workers: int, seconds: float) -> dict[str, object]:
    return {
        "status": "incomplete",
        "reason": "not_admitted",
        "planned_workers": workers,
        "admitted": 0,
        "max_in_flight": 0,
        "active_in_flight": 0,
        "unconfirmed_joins": 0,
        "completed_count": 0,
        "elapsed_ns": 0,
        "budget": {
            "seconds": seconds,
            "steps": len(workload.tasks),
            "cycles": 1,
            "scope": "registered_thread_phase",
        },
        "steps_used": 0,
        "cycles_used": 1,
        "outcomes": [_unknown(case, "not_admitted") for case in workload.tasks],
        "finish_order": [],
        "semantic_digest": None,
        "prefix_committed": False,
        "prefix_count": 0,
        "prefix_digest": None,
    }


def _finish_phase(
    result: dict[str, object],
    workload: _Workload,
    execution: _Execution,
    start_ns: int,
    failure: str | None,
) -> dict[str, object]:
    outcomes = result["outcomes"]
    completed_count = sum(outcome["status"] == "completed" for outcome in outcomes)
    complete = completed_count == len(outcomes) and failure is None
    if failure is not None:
        result["reason"] = failure
    elif complete:
        result["status"] = "completed"
        result["reason"] = "validated"
    else:
        result["reason"] = "incomplete"
    prefix_count = 0
    for outcome in outcomes:
        if outcome["status"] != "completed":
            break
        prefix_count += 1
    clean_partial_suffix = all(
        outcome["status"] == "unknown" and outcome["error"] == "not_admitted"
        for outcome in outcomes[prefix_count:]
    )
    with execution.condition:
        # Any still-owned registration lacks confirmed cleanup. Pending
        # post-start failures are included: a native thread is never hidden by
        # the fact that Thread.start raised before admission registration.
        unconfirmed = len(execution.active) + len(execution.pending)
        active = unconfirmed
        finish_order = list(execution.finish_order)
    prefix_committed = (
        unconfirmed == 0
        and (
            complete
            or (
                prefix_count > 0
                and execution.admitted == prefix_count
                and clean_partial_suffix
            )
        )
    )
    semantic_digest = _digest_json(outcomes) if complete else None
    result.update({
        "admitted": execution.admitted,
        "max_in_flight": execution.max_in_flight,
        "active_in_flight": active,
        "unconfirmed_joins": unconfirmed,
        "completed_count": completed_count,
        "elapsed_ns": min(_MAX_ELAPSED_NS, max(0, time.monotonic_ns() - start_ns)),
        "steps_used": execution.start_attempts,
        "finish_order": finish_order,
        "semantic_digest": semantic_digest,
        "prefix_committed": prefix_committed,
        "prefix_count": prefix_count,
        "prefix_digest": _digest_json(outcomes[:prefix_count]) if prefix_committed and prefix_count else None,
    })
    return result


def _release_slot(execution: _Execution, slot: _Slot) -> None:
    """Release a path only after joined proof, or proof no native start occurred."""
    index = slot.case.index
    with execution.condition:
        execution.active.pop(index, None)
        execution.pending.pop(index, None)
        if execution.reserved_paths.get(slot.case.root.path) == index:
            execution.reserved_paths.pop(slot.case.root.path, None)


def _preserve_start_failure(execution: _Execution, slot: _Slot) -> None:
    """Track the exact public Thread identity after any ``start`` exception.

    ``Thread.ident`` is public native identity evidence. No private started flag
    or process-global registry is consulted. A start exception before native
    start has no ident and is not alive, so its reservation can be released;
    an exception after native start instead enters pending cleanup ownership.
    """
    index = slot.case.index
    try:
        identified = slot.thread is not None and slot.thread.ident is not None
        alive = slot.thread.is_alive() if slot.thread is not None else False
    except BaseException:
        identified, alive = True, True
    with execution.condition:
        signaled = index in execution.finished
        if identified or alive is not False or signaled:
            execution.pending[index] = slot
            execution.max_in_flight = max(
                execution.max_in_flight, len(execution.active) + len(execution.pending)
            )
    if index not in execution.pending:
        _release_slot(execution, slot)


def _bounded_join(slot: _Slot, deadline_ns: int) -> bool:
    """One phase-bounded join attempt with no exception or liveness assumption."""
    thread = slot.thread
    if thread is None:
        return False
    remaining = max(0, _remaining_ns(deadline_ns))
    try:
        thread.join(timeout=remaining / 1_000_000_000)
    except BaseException:
        return False
    try:
        joined = thread.is_alive() is False
    except BaseException:
        return False
    if joined:
        slot.joined = True
    return joined


def _run_phase(
    name: str,
    workload: _Workload,
    *,
    workers: int,
    seconds: float,
    controller: ConformanceController,
    thread_factory,
    external_cancel: threading.Event | None,
) -> dict[str, object]:
    """Run small disjoint-path waves with one absolute phase deadline."""
    result = _phase_base(workload, workers, seconds)
    outcomes = result["outcomes"]
    execution = _Execution()
    remaining_cases = set(range(len(workload.tasks)))
    failure = None
    # The deadline is created before thread construction or start, and is never
    # reset for a later wave, path reservation, controller, or join.
    start_ns = time.monotonic_ns()
    deadline_ns = start_ns + int(seconds * 1_000_000_000)

    while remaining_cases and failure is None:
        if _is_stopped(execution, external_cancel):
            failure = "cancelled"
            break
        if _remaining_ns(deadline_ns) <= 0:
            failure = "deadline_exceeded"
            break
        selected: list[_Case] = []
        paths = set()
        for index in sorted(remaining_cases):
            case = workload.tasks[index]
            if case.root.path in paths:
                continue
            selected.append(case)
            paths.add(case.root.path)
            if len(selected) == workers:
                break
        if not selected:
            failure = "scheduler_inconsistent"
            break

        gate = threading.Event()
        wave: dict[int, _Slot] = {}
        for case in selected:
            slot = _Slot(case)
            wave[case.index] = slot
            with execution.condition:
                if case.root.path in execution.reserved_paths:
                    failure = "scheduler_inconsistent"
                    break
                execution.reserved_paths[case.root.path] = case.index
            try:
                thread = thread_factory(
                    target=_worker,
                    args=(execution, slot, gate, deadline_ns, name, controller, external_cancel),
                    name="nextgen-conformance-" + name + "-" + str(case.index),
                    daemon=True,
                )
                if not isinstance(thread, threading.Thread):
                    raise TypeError("thread_adapter")
                slot.thread = thread
            except BaseException:
                failure = "worker_start_failed"
                outcomes[case.index] = _unknown(case, "worker_start_failed")
                _release_slot(execution, slot)
                break

        if failure is None:
            for case in selected:
                slot = wave[case.index]
                thread = slot.thread
                try:
                    if thread is None:
                        raise TypeError("thread_adapter")
                    slot.start_attempted = True
                    with execution.condition:
                        execution.start_attempts += 1
                    thread.start()
                except BaseException:
                    slot.start_failed = True
                    failure = "worker_start_failed"
                    outcomes[case.index] = _unknown(case, "worker_start_failed")
                    execution.stop.set()
                    _preserve_start_failure(execution, slot)
                    break
                slot.registered = True
                with execution.condition:
                    execution.active[case.index] = slot
                    execution.admitted += 1
                    execution.max_in_flight = max(
                        execution.max_in_flight, len(execution.active) + len(execution.pending)
                    )
        gate.set()
        # Constructed-but-never-started handles have no native ownership. Any
        # actual native identity from a post-start exception remains in pending.
        for slot in wave.values():
            if not slot.start_attempted:
                _release_slot(execution, slot)

        unconfirmed_cleanup = False
        while True:
            with execution.condition:
                owned = sorted(
                    index for index in set(execution.active) | set(execution.pending)
                    if index in wave and not wave[index].cleanup_attempted
                )
                if not owned:
                    break
                finished_index = None
                while execution.finished:
                    candidate = execution.finished.pop(0)
                    if candidate in owned:
                        finished_index = candidate
                        break
                remaining = _remaining_ns(deadline_ns)
                should_wait = finished_index is None and remaining > 0 and not unconfirmed_cleanup
            if should_wait:
                try:
                    with execution.condition:
                        if not execution.finished and _remaining_ns(deadline_ns) > 0:
                            execution.condition.wait(timeout=remaining / 1_000_000_000)
                except BaseException:
                    unconfirmed_cleanup = True
                    failure = "join_unconfirmed"
                    execution.stop.set()
                continue

            index = finished_index if finished_index is not None else owned[0]
            slot = wave[index]
            join_deadline = time.monotonic_ns() if unconfirmed_cleanup else deadline_ns
            joined = _bounded_join(slot, join_deadline)
            slot.cleanup_attempted = True
            if not joined:
                # Preserve both registration and reservation on unknown cleanup;
                # no later wave or receipt validation can imply completion.
                outcomes[index] = _unknown(slot.case, "join_unconfirmed")
                failure = "join_unconfirmed"
                unconfirmed_cleanup = True
                execution.stop.set()
                continue

            _release_slot(execution, slot)
            if slot.start_failed:
                outcomes[index] = _unknown(slot.case, "worker_start_failed")
            elif _remaining_ns(deadline_ns) <= 0:
                outcomes[index] = _unknown(slot.case, "deadline_exceeded")
                failure = failure or "deadline_exceeded"
            else:
                outcome = _consume_receipt(execution, slot, workload.expected)
                outcomes[index] = outcome
                if outcome["status"] != "completed":
                    failure = failure or outcome["error"]
            # joined hooks run only after a real join returned and is_alive was
            # confirmed False. Pending post-start failures never call this hook.
            if slot.registered and not slot.joined_notified:
                slot.joined_notified = True
                try:
                    controller.joined(name, slot.case)
                except BaseException:
                    failure = failure or "parent_controller_failed"
                    execution.stop.set()
            if _is_stopped(execution, external_cancel):
                failure = failure or "cancelled"
        if failure is None and _is_stopped(execution, external_cancel):
            failure = "cancelled"
        if failure is None and _remaining_ns(deadline_ns) <= 0:
            failure = "deadline_exceeded"
        if failure is not None:
            execution.stop.set()
            gate.set()
            break
        for case in selected:
            remaining_cases.discard(case.index)
    if external_cancel is not None and external_cancel.is_set() and failure is None:
        failure = "cancelled"
    return _finish_phase(result, workload, execution, start_ns, failure)


def _empty_validation(replay: bool, state: str) -> dict[str, object]:
    return {
        "state": state,
        "replay_requested": replay,
        "workers_started": 0,
        "admissions_this_call": 0,
        "baseline_reused": False,
        "parallel_reused": False,
    }


def _report(
    workload: _Workload | None,
    workers: int,
    status: str,
    reason: str,
    baseline,
    parallel,
    validation: dict[str, object],
) -> dict[str, object]:
    common = None
    if baseline is not None and parallel is not None:
        left, right = baseline.get("semantic_digest"), parallel.get("semantic_digest")
        if left is not None and left == right:
            common = left
    if status == "equivalent" and common is None:
        status, reason = "inconclusive", "semantic_digest_unavailable"
    result = {
        "format": REPORT_FORMAT,
        "command": "conformance-once",
        "status": status,
        "reason": reason,
        "read_only": True,
        "provider_calls": 0,
        "model_verified": False,
        "input_count": len(workload.tasks) if workload is not None else None,
        "planned_max_workers": workers,
        "manifest_sha256": workload.manifest_sha256 if workload is not None else None,
        "source_digest": workload.source_digest if workload is not None else None,
        "source_anchors": list(workload.anchors) if workload is not None else [],
        "tasks": list(workload.public_tasks) if workload is not None else [],
        "inputs_digest": workload.inputs_digest if workload is not None else None,
        "baseline": baseline,
        "parallel": parallel,
        "recorded_reverse_finish_order": (
            list(parallel["finish_order"])
            if parallel is not None and parallel["finish_order"] != list(range(len(workload.tasks)))
            else []
        ),
        "semantic_digest": common,
        "validation": validation,
        "timing_note": _TIMING_NOTE,
        "speedup": None,
    }
    canonical_json(result, max_bytes=MAX_REPORT_BYTES)
    return result


def _refusal(workload, workers: int, reason: str, replay: bool = False):
    state = "replay_refused" if replay else "not_replayed"
    return _report(workload, workers, "admission_refused", reason, None, None,
                   _empty_validation(replay, state))


def _refusal_reason(exc: BaseException) -> str:
    text = str(exc)
    code = text.split(":", 1)[-1]
    allowed = {
        "path_refused", "extension_refused", "unsafe_file_mode", "missing_input", "unsafe_input",
        "evidence_bounds", "malformed_manifest", "manifest_noncanonical", "manifest_schema",
        "children_not_zero", "alias_registry", "duplicate_root", "digest_mismatch", "root_binding",
        "depth_exceeded", "case_bounds", "operation_admission_failed", "report_bounds",
    }
    return code if code in allowed else "admission_refused"


def _confirm_sources(binding: RootBinding, manifest_path: str, workload: _Workload) -> None:
    manifest_raw, roots = _reopen_bundle(binding, manifest_path, list(workload.roots))
    if _sha(manifest_raw) != workload.manifest_sha256:
        raise InvestigationError("investigation:inputs_changed")
    if _sealed_digest(_sha(manifest_raw), roots) != workload.source_digest:
        raise InvestigationError("investigation:inputs_changed")


def _load_replay(binding: RootBinding, relative: str):
    try:
        relative = _relative_evidence_path(relative, "json")
        raw = _read_raw(FileObservationPort(binding), binding, relative)
        if len(raw) > MAX_REPORT_BYTES:
            raise ConformanceError("conformance:replay_bounds")
        _check_manifest_depth(raw)
        value = load_json_object(raw, max_bytes=MAX_REPORT_BYTES)
        if canonical_json(value, max_bytes=MAX_REPORT_BYTES).encode("utf-8") != raw:
            raise ConformanceError("conformance:replay_noncanonical")
        return value
    except (WorkError, PolicyError, OSError, ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ConformanceError("conformance:replay_schema") from exc


def _seconds_within_bounds(value) -> bool:
    """Validate exact numeric types without coercing arbitrary-size integers."""
    if type(value) is int:
        return _PHASE_SECONDS_MIN <= value <= _PHASE_SECONDS_MAX
    return (
        type(value) is float and math.isfinite(value)
        and _PHASE_SECONDS_MIN <= value <= _PHASE_SECONDS_MAX
    )


def _valid_elapsed(value) -> bool:
    return type(value) is int and 0 <= value <= _MAX_ELAPSED_NS


def _valid_budget(value, count: int) -> bool:
    return (
        type(value) is dict
        and set(value) == {"seconds", "steps", "cycles", "scope"}
        and _seconds_within_bounds(value["seconds"])
        and type(value["steps"]) is int and value["steps"] == count
        and type(value["cycles"]) is int and value["cycles"] == 1
        and value["scope"] == "registered_thread_phase"
    )


_PHASE_KEYS = {
    "status", "reason", "planned_workers", "admitted", "max_in_flight",
    "active_in_flight", "unconfirmed_joins", "completed_count", "elapsed_ns",
    "budget", "steps_used", "cycles_used", "outcomes", "finish_order",
    "semantic_digest", "prefix_committed", "prefix_count", "prefix_digest",
}


def _valid_finish_order(value, count: int) -> bool:
    return (
        type(value) is list and len(value) == count
        and all(type(item) is int for item in value)
        and sorted(value) == list(range(count))
    )


def _validated_complete_phase(value, workload: _Workload, workers: int):
    count = len(workload.tasks)
    if type(value) is not dict or set(value) != _PHASE_KEYS or value["status"] != "completed":
        _fail("replay_phase_schema")
    if (
        value["planned_workers"] != workers or type(value["planned_workers"]) is not int
        or type(value["admitted"]) is not int or value["admitted"] != count
        or type(value["max_in_flight"]) is not int
        or not 1 <= value["max_in_flight"] <= workers
        or type(value["active_in_flight"]) is not int or value["active_in_flight"] != 0
        or type(value["unconfirmed_joins"]) is not int or value["unconfirmed_joins"] != 0
        or type(value["completed_count"]) is not int or value["completed_count"] != count
        or not _valid_elapsed(value["elapsed_ns"]) or not _valid_budget(value["budget"], count)
        or type(value["steps_used"]) is not int or value["steps_used"] != count
        or type(value["cycles_used"]) is not int or value["cycles_used"] != 1
        or type(value["outcomes"]) is not list or value["outcomes"] != list(workload.expected)
        or not _valid_finish_order(value["finish_order"], count)
        or value["semantic_digest"] != _digest_json(workload.expected)
        or value["prefix_committed"] is not True
        or type(value["prefix_count"]) is not int or value["prefix_count"] != count
        or value["prefix_digest"] != value["semantic_digest"]
        or value["reason"] != "validated"
    ):
        _fail("replay_phase_mismatch")
    return value


def _validated_prefix_phase(value, workload: _Workload):
    count = len(workload.tasks)
    if type(value) is not dict or set(value) != _PHASE_KEYS or value["status"] != "incomplete":
        _fail("replay_phase_schema")
    if (
        type(value["outcomes"]) is not list or len(value["outcomes"]) != count
        or value["planned_workers"] != 1 or type(value["planned_workers"]) is not int
        or type(value["max_in_flight"]) is not int or not 0 <= value["max_in_flight"] <= 1
        or type(value["active_in_flight"]) is not int or value["active_in_flight"] != 0
        or type(value["unconfirmed_joins"]) is not int or value["unconfirmed_joins"] != 0
        or not _valid_elapsed(value["elapsed_ns"]) or not _valid_budget(value["budget"], count)
        or type(value["cycles_used"]) is not int or value["cycles_used"] != 1
        or value["prefix_committed"] is not True
        or type(value["prefix_count"]) is not int
        or type(value["reason"]) is not str
        or value["reason"] not in {"cancelled", "deadline_exceeded", "worker_start_failed",
                                    "worker_controller_failed", "context_aborted", "parent_controller_failed"}
    ):
        _fail("replay_phase_mismatch")
    prefix = value["prefix_count"]
    if not 1 <= prefix < count:
        _fail("replay_prefix_mismatch")
    suffix = [_unknown(case, "not_admitted") for case in workload.tasks[prefix:]]
    if (
        value["outcomes"][:prefix] != list(workload.expected[:prefix]) or value["outcomes"][prefix:] != suffix
        or type(value["admitted"]) is not int or value["admitted"] != prefix
        or type(value["steps_used"]) is not int or value["steps_used"] != prefix
        or type(value["completed_count"]) is not int or value["completed_count"] != prefix
        or value["finish_order"] != list(range(prefix))
        or value["semantic_digest"] is not None
        or value["prefix_digest"] != _digest_json(workload.expected[:prefix])
    ):
        _fail("replay_prefix_mismatch")
    return value


_REPORT_KEYS = {
    "format", "command", "status", "reason", "read_only", "provider_calls", "model_verified",
    "input_count", "planned_max_workers", "manifest_sha256", "source_digest", "source_anchors",
    "tasks", "inputs_digest", "baseline", "parallel", "recorded_reverse_finish_order",
    "semantic_digest", "validation",
    "timing_note", "speedup",
}


def _validate_replay_identity(value, workload: _Workload, workers: int) -> None:
    if (
        type(value) is not dict or set(value) != _REPORT_KEYS
        or value["format"] != REPORT_FORMAT or value["command"] != "conformance-once"
        or type(value["status"]) is not str or value["status"] not in {"equivalent", "inconclusive"}
        or type(value["reason"]) is not str or not 1 <= len(value["reason"]) <= 64
        or not value["reason"].replace("_", "a").isalnum() or not value["reason"].isascii()
        or value["read_only"] is not True or type(value["provider_calls"]) is not int
        or value["provider_calls"] != 0 or value["model_verified"] is not False
        or type(value["input_count"]) is not int or value["input_count"] != len(workload.tasks)
        or type(value["planned_max_workers"]) is not int or value["planned_max_workers"] != workers
        or value["manifest_sha256"] != workload.manifest_sha256
        or value["source_digest"] != workload.source_digest
        or value["source_anchors"] != list(workload.anchors)
        or value["tasks"] != list(workload.public_tasks)
        or value["inputs_digest"] != workload.inputs_digest
        or type(value["recorded_reverse_finish_order"]) is not list
        or value["timing_note"] != _TIMING_NOTE or value["speedup"] is not None
    ):
        _fail("replay_identity_mismatch")


def _replay_phases(prior, workload: _Workload, workers: int):
    """Return only independently validated committed phases from an old report."""
    if prior["parallel"] is not None:
        baseline = _validated_complete_phase(prior["baseline"], workload, 1)
        parallel = _validated_complete_phase(prior["parallel"], workload, workers)
        if (prior["status"] != "equivalent"
                or baseline["semantic_digest"] != parallel["semantic_digest"]
                or prior["semantic_digest"] != baseline["semantic_digest"]
                or prior["recorded_reverse_finish_order"] != (
                    parallel["finish_order"]
                    if parallel["finish_order"] != list(range(len(workload.tasks))) else []
                )):
            _fail("replay_topology")
        return baseline, parallel, True, True
    try:
        baseline = _validated_complete_phase(prior["baseline"], workload, 1)
    except ConformanceError:
        baseline = _validated_prefix_phase(prior["baseline"], workload)
    if prior["status"] != "inconclusive" or prior["semantic_digest"] is not None:
        _fail("replay_topology")
    if prior["recorded_reverse_finish_order"] != []:
        _fail("replay_topology")
    return baseline, None, True, False


def conformance_once(
    binding: RootBinding,
    manifest_path: str,
    *,
    workers: int = 2,
    seconds: float = 5.0,
    verify_path: str | None = None,
    controller: ConformanceController | None = None,
    thread_factory=None,
    cancel_event: threading.Event | None = None,
) -> dict[str, object]:
    """Measure serial and ordered comparison phases, or validate explicit replay.

    ``controller``, ``thread_factory`` and ``cancel_event`` are trusted parent /
    test construction only. Manifest and report bytes cannot select them.
    """
    if type(binding) is not RootBinding or type(manifest_path) is not str:
        _fail("arguments")
    if type(workers) is not int or workers not in {1, 2}:
        _fail("workers")
    if not _seconds_within_bounds(seconds):
        _fail("seconds")
    # Range validation above permits only small finite integers and floats, so
    # this conversion cannot overflow or hide an out-of-range value.
    seconds = float(seconds)
    if verify_path is not None and type(verify_path) is not str:
        _fail("verify_path")
    if controller is not None and not isinstance(controller, ConformanceController):
        _fail("controller")
    controller = ConformanceController() if controller is None else controller
    if thread_factory is not None and not callable(thread_factory):
        _fail("thread_factory")
    thread_factory = threading.Thread if thread_factory is None else thread_factory
    if cancel_event is not None and not isinstance(cancel_event, threading.Event):
        _fail("cancel_event")

    try:
        manifest_raw, roots = _load_bundle(binding, manifest_path)
        workload = _build_workload(manifest_raw, roots)
    except (InvestigationError, PolicyError, WorkError, OSError, ValueError, TypeError, RecursionError) as exc:
        return _refusal(None, workers, _refusal_reason(exc))

    prior = None
    if verify_path is not None:
        try:
            prior = _load_replay(binding, verify_path)
            _validate_replay_identity(prior, workload, workers)
        except (ConformanceError, WorkError) as exc:
            reason = str(exc).removeprefix("conformance:")
            if reason not in {"replay_schema", "replay_identity_mismatch", "replay_phase_schema",
                              "replay_phase_mismatch", "replay_prefix_mismatch", "replay_topology"}:
                reason = "replay_schema"
            return _refusal(workload, workers, reason, replay=True)

    baseline = None
    parallel = None
    reused_baseline = False
    reused_parallel = False
    if prior is not None:
        try:
            baseline, parallel, reused_baseline, reused_parallel = _replay_phases(prior, workload, workers)
        except ConformanceError as exc:
            reason = str(exc).removeprefix("conformance:")
            if reason not in {"replay_phase_schema", "replay_phase_mismatch", "replay_prefix_mismatch",
                              "replay_topology"}:
                reason = "replay_phase_schema"
            return _refusal(workload, workers, reason, replay=True)

    if reused_parallel:
        try:
            _confirm_sources(binding, manifest_path, workload)
        except (InvestigationError, PolicyError, WorkError, OSError) as exc:
            return _report(workload, workers, "inconclusive", "inputs_changed", baseline, None, {
                "state": "replay_inconclusive", "replay_requested": True, "workers_started": 0,
                "admissions_this_call": 0, "baseline_reused": True, "parallel_reused": False,
            })
        return _report(workload, workers, "equivalent", "serial_parallel_match", baseline, parallel, {
            "state": "replay_complete", "replay_requested": True, "workers_started": 0,
            "admissions_this_call": 0, "baseline_reused": True, "parallel_reused": True,
        })

    if baseline is None:
        baseline = _run_phase("baseline", workload, workers=1, seconds=seconds,
                              controller=controller, thread_factory=thread_factory,
                              external_cancel=cancel_event)
    status = "inconclusive"
    reason = baseline["reason"] if baseline["status"] != "completed" else "parallel_not_run"
    if (baseline["status"] == "completed"
            or (reused_baseline and baseline["prefix_committed"])) and parallel is None:
        try:
            _confirm_sources(binding, manifest_path, workload)
        except (InvestigationError, PolicyError, WorkError, OSError):
            reason = "inputs_changed"
        else:
            parallel = _run_phase("parallel", workload, workers=workers, seconds=seconds,
                                  controller=controller, thread_factory=thread_factory,
                                  external_cancel=cancel_event)
            reason = parallel["reason"] if parallel["status"] != "completed" else "semantic_mismatch"
    if baseline["prefix_committed"] and baseline["status"] != "completed" and parallel is None:
        # Preserve a reusable serial prefix in the returned report, not a claim
        # that the comparison completed.
        reason = baseline["reason"]
    if parallel is not None and parallel["status"] == "completed":
        try:
            _confirm_sources(binding, manifest_path, workload)
        except (InvestigationError, PolicyError, WorkError, OSError):
            reason = "inputs_changed"
        else:
            if baseline["status"] == "completed" and baseline["semantic_digest"] == parallel["semantic_digest"]:
                status, reason = "equivalent", "serial_parallel_match"
            elif baseline["prefix_committed"] and baseline["prefix_digest"] == (
                    _digest_json(parallel["outcomes"][:baseline["prefix_count"]])):
                reason = "baseline_prefix_incomplete"
            else:
                reason = "semantic_mismatch"
    admissions = ((0 if reused_baseline else baseline["admitted"]) if baseline is not None else 0)
    if parallel is not None and not reused_parallel:
        admissions += parallel["admitted"]
    state = "replay_baseline" if reused_baseline else ("not_replayed" if verify_path is None else "replay_started")
    return _report(workload, workers, status, reason, baseline, parallel, {
        "state": state,
        "replay_requested": verify_path is not None,
        "workers_started": admissions,
        "admissions_this_call": admissions,
        "baseline_reused": reused_baseline,
        "parallel_reused": False,
    })


__all__ = [
    "ConformanceController", "ConformanceError", "ConformanceSignal", "MAX_CASES",
    "MAX_REPORT_BYTES", "REPORT_FORMAT", "conformance_once",
]
