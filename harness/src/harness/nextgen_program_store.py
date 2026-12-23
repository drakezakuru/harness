"""Append-only, fenced records for optional detached-candidate program composition.

This store never turns a detached git commit into a parent worktree effect.
Lineage is keyed by run/run_epoch/attempt/lease/task/intent/parent-base.  It is a
separate database, so existing strict Phase2 rows and SELECT contracts remain
unchanged.  There are no provider factories or configuration/credential reads.
"""
from __future__ import annotations

import hashlib
import errno
import fcntl
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .nextgen_policy import PinnedStateDirectory, PolicyError
from .nextgen_work import (
    AttemptLease, ProcessIdentity, ReviewVerdict, WorkError, _finite_seconds,
    canonical_json, digest_json, load_json_object,
)

COMPOSITION_VERSION = 1
# One fresh paired review reserves its complete allowance before either child
# starts. Reservations survive owner death; recovery cannot refill them.
REVIEW_RESERVATION_STEPS = 2
_COMPONENTS = frozenset({"builder", "technical", "client", "repair-builder", "scanner", "check"})
_HEX40 = re.compile(r"[0-9a-f]{40}\Z").fullmatch
_HEX64 = re.compile(r"[0-9a-f]{64}\Z").fullmatch
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z").fullmatch


class ProgramStoreError(WorkError):
    """Stable private-store and lineage failures; always fail closed."""


def _keys(value: Any, fields: type, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != set(fields.__dataclass_fields__):
        raise ProgramStoreError("program_store:" + label + "_schema")
    return dict(value)


def _identity(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 256 \
            or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ProgramStoreError("program_store:" + field)
    return value


def _path(value: Any) -> str:
    if not isinstance(value, str) or not value or not Path(value).is_absolute() or "\x00" in value:
        raise ProgramStoreError("program_store:path")
    return value


COMPOSITION_EVIDENCE_LIMIT = 1024 * 1024


def read_composition_file(root: Path, relative: str | Path, *, max_bytes: int = COMPOSITION_EVIDENCE_LIMIT):
    """Read only a regular, privately owned file beneath a pinned state root.

    Paths are relative DTO fields, never caller-provided absolute filenames.
    ``atomic_write`` supplies full ancestry traversal, O_NOFOLLOW opens,
    same-device/hardlink checks, and growth/replacement checks. The additional
    directory-fd pass pins owner and mode for every directory below the trusted
    root, and confirms that the file it describes is the file actually read.
    """
    from .atomic_write import _open_dir_chain, file_identity, safe_open_read_bytes
    from .port import ToolError
    import stat
    fd, parent = -1, -1
    try:
        if not isinstance(root, Path) or not root.is_absolute() \
                or type(max_bytes) is not int or not 0 < max_bytes <= COMPOSITION_EVIDENCE_LIMIT:
            raise ProgramStoreError("program:bounded_evidence_configuration")
        from .atomic_write import _validate_rel_parts
        parts = _validate_rel_parts(relative)
        # The root itself is derived from PinnedStateDirectory state, not from
        # review JSON. No provided absolute receipt/identity path is opened.
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        root_info = os.fstat(fd)
        if root_info.st_uid != os.getuid() or root_info.st_mode & 0o077:
            raise ProgramStoreError("program:private_evidence_root_required")
        for component in parts[:-1]:
            next_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ProgramStoreError("program:private_evidence_directory_required")
        parent, _root_dev = _open_dir_chain(root, parts[:-1])
        before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        mode = stat.S_IMODE(before.st_mode)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid() \
                or mode not in {0o400, 0o600}:
            raise ProgramStoreError("program:private_regular_evidence_required")
        raw, digest, info = safe_open_read_bytes(root, Path(*parts), max_bytes=max_bytes)
        after = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) \
                or file_identity(before) != file_identity(info) \
                or after.st_uid != os.getuid() or stat.S_IMODE(after.st_mode) != mode:
            raise ProgramStoreError("program:evidence_changed_while_reading")
        return raw, digest, info
    except ProgramStoreError:
        raise
    except (OSError, TypeError, ValueError, ToolError) as exc:
        raise ProgramStoreError("program:bounded_evidence_read") from exc
    finally:
        for descriptor in (fd, parent):
            if descriptor >= 0:
                os.close(descriptor)


@dataclass(frozen=True)
class CandidateRef:
    """An immutable detached candidate, mapped to one exact durable attempt."""

    schema_version: int
    generation_id: str
    run_id: str
    run_epoch: int
    attempt_id: str
    lease_epoch: int
    task_id: str
    intent_digest: str
    parent_base_sha: str
    candidate_sha: str
    artifact_path: str
    artifact_sha256: str
    input_sha256: str
    body_sha256: str
    tail_sha256: str

    def __post_init__(self) -> None:
        if self.schema_version != COMPOSITION_VERSION:
            raise ProgramStoreError("candidate:version")
        for name in ("generation_id", "run_id", "attempt_id", "task_id"):
            _identity(getattr(self, name), name)
        expected = digest_json({"run_id": self.run_id, "run_epoch": self.run_epoch,
            "attempt_id": self.attempt_id, "lease_epoch": self.lease_epoch,
            "task_id": self.task_id, "intent_digest": self.intent_digest,
            "parent_base_sha": self.parent_base_sha})
        if self.generation_id != expected:
            raise ProgramStoreError("candidate:generation_id")
        if type(self.run_epoch) is not int or type(self.lease_epoch) is not int \
                or self.run_epoch < 1 or self.lease_epoch < 1:
            raise ProgramStoreError("candidate:lease")
        for name in ("parent_base_sha", "candidate_sha"):
            if not _HEX40(getattr(self, name)):
                raise ProgramStoreError("candidate:" + name)
        if not _DIGEST(self.intent_digest):
            raise ProgramStoreError("candidate:intent_digest")
        _path(self.artifact_path)
        for name in ("artifact_sha256", "input_sha256", "body_sha256", "tail_sha256"):
            if not _HEX64(getattr(self, name)):
                raise ProgramStoreError("candidate:" + name)

    @classmethod
    def create(cls, lease: AttemptLease, intent_digest: str, parent_base_sha: str, *,
               candidate_sha: str, artifact_path: str, artifact_sha256: str,
               input_sha256: str, body_sha256: str, tail_sha256: str) -> CandidateRef:
        generation_id = digest_json({"run_id": lease.run_id, "run_epoch": lease.run_epoch,
            "attempt_id": lease.attempt_id, "lease_epoch": lease.epoch,
            "task_id": lease.task_id, "intent_digest": intent_digest, "parent_base_sha": parent_base_sha})
        return cls(COMPOSITION_VERSION, generation_id, lease.run_id, lease.run_epoch,
            lease.attempt_id, lease.epoch, lease.task_id, intent_digest, parent_base_sha,
            candidate_sha, artifact_path, artifact_sha256, input_sha256, body_sha256, tail_sha256)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> CandidateRef:
        return cls(**_keys(value, cls, "candidate"))

    def candidate_attempt_lease(self, task_revision: int) -> AttemptLease:
        if type(task_revision) is not int or task_revision < 1:
            raise ProgramStoreError("candidate:task_revision")
        return AttemptLease(self.task_id, self.attempt_id, self.lease_epoch,
                            self.run_id, self.run_epoch, task_revision)

    @property
    def candidate_digest(self) -> str:
        return digest_json({"candidate_ref": self.to_dict(), "detached": True})

    def same_lineage(self, lease: AttemptLease, intent_digest: str, parent_base_sha: str) -> bool:
        return (self.run_id, self.run_epoch, self.attempt_id, self.lease_epoch,
                self.task_id, self.intent_digest, self.parent_base_sha) == (
                lease.run_id, lease.run_epoch, lease.attempt_id, lease.epoch,
                lease.task_id, intent_digest, parent_base_sha)


@dataclass(frozen=True)
class ComponentObservation:
    """An actual dedicated child process identity, observed before its wait loop."""

    schema_version: int
    generation_id: str
    component: str
    request_id: str
    correlation_id: str
    identity: ProcessIdentity
    pgid: int
    argv_sha256: str
    started_wall_seconds: float
    started_monotonic: float

    def __post_init__(self) -> None:
        if self.schema_version != COMPOSITION_VERSION or self.component not in _COMPONENTS:
            raise ProgramStoreError("process:component")
        for name in ("generation_id", "request_id"):
            _identity(getattr(self, name), name)
        if not isinstance(self.correlation_id, str) or len(self.correlation_id) > 256:
            raise ProgramStoreError("process:correlation")
        if type(self.identity) is not ProcessIdentity or type(self.pgid) is not int \
                or self.pgid != self.identity.pid or not _HEX64(self.argv_sha256):
            raise ProgramStoreError("process:identity")
        if any(type(value) not in (int, float) or not 0 <= value
               for value in (self.started_wall_seconds, self.started_monotonic)):
            raise ProgramStoreError("process:timing")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> ComponentObservation:
        raw = _keys(value, cls, "process")
        raw["identity"] = ProcessIdentity.from_dict(_keys(raw["identity"], ProcessIdentity, "identity"))
        return cls(**raw)


@dataclass(frozen=True)
class CandidateProcessEvidence:
    """Real child timing/exit/group evidence, explicitly not a parent FileEffect."""

    identity: ProcessIdentity
    argv_sha256: str
    started_wall_seconds: float
    ended_wall_seconds: float
    started_monotonic: float
    ended_monotonic: float
    exit_code: int
    waiter_observed_exit: bool
    group_reaped: bool
    candidate_sha: str
    parent_effects: str = "not-applicable-detached-generation"

    def __post_init__(self) -> None:
        if type(self.identity) is not ProcessIdentity or not _HEX64(self.argv_sha256):
            raise ProgramStoreError("candidate_process:identity")
        for name in ("started_wall_seconds", "ended_wall_seconds", "started_monotonic", "ended_monotonic"):
            _finite_seconds(getattr(self, name), name, zero=True)
        if self.ended_wall_seconds < self.started_wall_seconds \
                or self.ended_monotonic < self.started_monotonic:
            raise ProgramStoreError("candidate_process:time_order")
        if type(self.exit_code) is not int or type(self.waiter_observed_exit) is not bool \
                or type(self.group_reaped) is not bool or not _HEX40(self.candidate_sha):
            raise ProgramStoreError("candidate_process:observation")
        if self.parent_effects != "not-applicable-detached-generation":
            raise ProgramStoreError("candidate_process:parent_effects")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> CandidateProcessEvidence:
        raw = _keys(value, cls, "process_evidence")
        raw["identity"] = ProcessIdentity.from_dict(_keys(raw["identity"], ProcessIdentity, "identity"))
        return cls(**raw)


@dataclass(frozen=True)
class ComponentEvidence:
    observation: ComponentObservation
    evidence: CandidateProcessEvidence

    def __post_init__(self) -> None:
        if type(self.observation) is not ComponentObservation or type(self.evidence) is not CandidateProcessEvidence \
                or self.evidence.identity != self.observation.identity:
            raise ProgramStoreError("generation:process_binding")

    def to_dict(self) -> dict[str, Any]:
        return {"observation": self.observation.to_dict(), "evidence": self.evidence.to_dict()}

    @classmethod
    def from_dict(cls, value: Any) -> ComponentEvidence:
        raw = _keys(value, cls, "component")
        return cls(ComponentObservation.from_dict(raw["observation"]),
                   CandidateProcessEvidence.from_dict(raw["evidence"]))


@dataclass(frozen=True)
class GenerationExecution:
    """Real child evidence plus explicit absence of parent-worktree effects."""

    candidate: CandidateRef
    processes: tuple[ComponentEvidence, ...]
    result_sha256: str
    result_path: str
    parent_effects: str = "not-applicable-detached-generation"

    def __post_init__(self) -> None:
        if type(self.candidate) is not CandidateRef or type(self.processes) is not tuple \
                or not self.processes or any(type(item) is not ComponentEvidence for item in self.processes):
            raise ProgramStoreError("generation:evidence")
        if self.parent_effects != "not-applicable-detached-generation" or not _HEX64(self.result_sha256) \
                or not _path(self.result_path):
            raise ProgramStoreError("generation:parent_effects")
        for item in self.processes:
            if item.observation.generation_id != self.candidate.generation_id:
                raise ProgramStoreError("generation:process_lineage")
            if item.evidence.candidate_sha not in {self.candidate.candidate_sha, self.candidate.parent_base_sha}:
                raise ProgramStoreError("generation:candidate_identity")

    def to_dict(self) -> dict[str, Any]:
        return {"candidate": self.candidate.to_dict(), "processes": [item.to_dict() for item in self.processes],
                "result_sha256": self.result_sha256, "result_path": self.result_path, "parent_effects": self.parent_effects}

    @classmethod
    def from_dict(cls, value: Any) -> GenerationExecution:
        raw = _keys(value, cls, "execution")
        return cls(CandidateRef.from_dict(raw["candidate"]),
                   tuple(ComponentEvidence.from_dict(item) for item in raw["processes"]),
                   raw["result_sha256"], raw["result_path"], raw["parent_effects"])


@dataclass(frozen=True)
class ReviewStepReservation:
    """A durable two-step debit for one fresh technical/client review pair."""

    request_id: str
    generation_id: str
    correlation_id: str
    steps: int = REVIEW_RESERVATION_STEPS

    def __post_init__(self) -> None:
        for name in ("request_id", "generation_id", "correlation_id"):
            _identity(getattr(self, name), name)
        if not _DIGEST(self.generation_id) or self.steps != REVIEW_RESERVATION_STEPS \
                or type(self.steps) is not int:
            raise ProgramStoreError("program:review_step_reservation")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> ReviewStepReservation:
        return cls(**_keys(value, cls, "review_step_reservation"))


@dataclass(frozen=True)
class StepUsage:
    """Strict, non-authoritative counters revalidated from a sealed receipt."""

    steps_used: int
    steps_allocated: int


def _step_usage(observation: Any, label: str) -> StepUsage:
    from .nextgen_review_models import BudgetObservation
    if type(observation) is not BudgetObservation \
            or type(observation.steps_reported) is not int or type(observation.remaining_steps) is not int \
            or observation.steps_reported < 0 or observation.remaining_steps < 0:
        raise ProgramStoreError("program:" + label + "_step_budget_receipt")
    allocated = observation.steps_reported + observation.remaining_steps
    if allocated < 1:
        raise ProgramStoreError("program:" + label + "_step_budget_receipt")
    return StepUsage(observation.steps_reported, allocated)


def validate_generation_step_binding(result: Any, builder_body: Any, original_budget: Any) -> None:
    """Re-derive builder counters from sealed evidence and its original request.

    The outer receipt is not an independent source of truth. Its steps and
    allocation must match the sealed child/cycle reports and actual executor
    request each time generation evidence is reopened.
    """
    from .nextgen_review_models import Budget, BudgetObservation
    try:
        observation = BudgetObservation(**dict(result["budget"]))
        body = json.loads(builder_body)
        delegate = body["delegate"]
        reports = body["cycle_reports"]
        if type(original_budget) is not Budget or body["format"] != "nextgen.builder-evidence.v1" \
                or type(observation.allocated_cycles) is not int or type(observation.remaining_cycles) is not int \
                or delegate["format"] != "nextgen.child-result.v1" or delegate["reports"] != reports \
                or not isinstance(reports, list) or not reports \
                or type(delegate["steps"]) is not int or type(delegate["cycles"]) is not int \
                or delegate["cycles"] < 1 or delegate["cycles"] != len(reports) \
                or any(not isinstance(item, dict) or type(item.get("steps")) is not int
                       or item["steps"] < 0 for item in reports):
            raise ProgramStoreError("program:step_budget_exhausted")
        actual_steps = sum(item["steps"] for item in reports)
        usage = _step_usage(observation, "generation")
        if actual_steps != delegate["steps"] or usage.steps_used != actual_steps \
                or usage.steps_allocated != original_budget.steps \
                or actual_steps > original_budget.steps \
                or delegate["cycles"] > original_budget.cycles \
                or observation.allocated_cycles != original_budget.cycles \
                or observation.remaining_cycles != original_budget.cycles - delegate["cycles"]:
            raise ProgramStoreError("program:step_budget_exhausted")
    except ProgramStoreError:
        raise
    except (KeyError, TypeError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProgramStoreError("program:step_budget_exhausted") from exc


def generation_step_usage(execution: GenerationExecution, result: Any) -> StepUsage:
    """Read generation usage once from its already reopened signed result.

    The caller supplies the result obtained by ``find_generation_result``;
    this function deliberately does not repeat executable child-result walks.
    """
    from .nextgen_review_models import BudgetObservation
    if type(execution) is not GenerationExecution or not isinstance(result, Mapping) \
            or result.get("format") != "nextgen.execution-result.v1" \
            or result.get("request_id") != "gen-" + execution.candidate.attempt_id \
            or result.get("status") != "candidate_ready" \
            or result.get("candidate_sha") != execution.candidate.candidate_sha:
        raise ProgramStoreError("program:generation_step_budget_receipt")
    try:
        observation = BudgetObservation(**dict(result["budget"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ProgramStoreError("program:generation_step_budget_receipt") from exc
    return _step_usage(observation, "generation")


def _step_bound(execution: GenerationExecution, result: Any, records: list[dict[str, Any]],
                allowed_steps: int, *, expected_correlation: str | None = None,
                exclude_current_reservation: bool = False) -> int:
    """Enforce builder use plus each distinct, durable two-step reservation."""
    from .nextgen_work import _integer
    _integer(allowed_steps, "program.budget.steps", minimum=1, maximum=100_000)
    usage = generation_step_usage(execution, result)
    reservations = []
    for item in records:
        if item["kind"] != "review_reserved":
            continue
        reservation = ReviewStepReservation.from_dict(item["record"])
        if reservation.generation_id != execution.candidate.generation_id:
            raise ProgramStoreError("program:step_reservation_lineage")
        if any(old.request_id == reservation.request_id for old in reservations):
            raise ProgramStoreError("program:step_reservation_duplicate")
        reservations.append(reservation)
    if expected_correlation is not None:
        pending = [item for item in reservations if item.correlation_id == expected_correlation]
        if len(pending) != 1:
            raise ProgramStoreError("program:step_reservation_missing")
    used = usage.steps_used + sum(item.steps for item in reservations)
    if used > allowed_steps:
        raise ProgramStoreError("program:step_budget_exhausted")
    if exclude_current_reservation:
        if expected_correlation is None:
            raise ProgramStoreError("program:step_reservation_missing")
        # This is remaining-budget view of a debit, not a durable refund.
        used -= REVIEW_RESERVATION_STEPS
    return used


@dataclass(frozen=True)
class CandidateReviewResult:
    """Bounded Phase3 result mapped to the exact durable Phase2 lease."""

    lease: AttemptLease
    candidate: CandidateRef
    pipeline_result: dict[str, Any]
    result_path: str

    def __post_init__(self) -> None:
        from .nextgen_review_models import PipelineResult, canonical
        if type(self.lease) is not AttemptLease or type(self.candidate) is not CandidateRef \
                or (self.candidate.attempt_id, self.candidate.task_id) != (
                    self.lease.attempt_id, self.lease.task_id):
            raise ProgramStoreError("program_result:lineage")
        _path(self.result_path)
        if len(canonical(self.pipeline_result)) > 1024 * 1024:
            raise ProgramStoreError("program_result:bounded")
        parsed = PipelineResult.parse(self.pipeline_result)
        if parsed.candidate_sha != self.candidate.candidate_sha or parsed.input_sha256 != self.candidate.input_sha256:
            raise ProgramStoreError("program_result:candidate")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> CandidateReviewResult:
        raw = _keys(value, cls, "result")
        raw["lease"] = AttemptLease(**_keys(raw["lease"], AttemptLease, "lease"))
        raw["candidate"] = CandidateRef.from_dict(raw["candidate"])
        return cls(**raw)


@dataclass(frozen=True)
class GenerationNonpass:
    """A builder outcome that never created an admissible detached candidate."""

    generation_id: str
    status: str
    reason: str
    processes: tuple[ComponentEvidence, ...] = ()
    result_path: str = ""
    result_sha256: str = ""

    def __post_init__(self) -> None:
        if not _DIGEST(self.generation_id) or self.status not in {"cancelled", "rejected", "unknown"} \
                or not isinstance(self.reason, str) or not self.reason or len(self.reason) > 160:
            raise ProgramStoreError("generation:nonpass_lineage")
        if type(self.processes) is not tuple or len(self.processes) > 1 \
                or any(type(item) is not ComponentEvidence or item.observation.component != "builder"
                       or item.observation.generation_id != self.generation_id for item in self.processes):
            raise ProgramStoreError("generation:nonpass_processes")
        if bool(self.result_path) != bool(self.result_sha256):
            raise ProgramStoreError("generation:nonpass_result")
        if self.result_path:
            _path(self.result_path)
            if not _HEX64(self.result_sha256):
                raise ProgramStoreError("generation:nonpass_result")

    def to_dict(self) -> dict[str, Any]:
        return {"generation_id": self.generation_id, "status": self.status, "reason": self.reason,
                "processes": [item.to_dict() for item in self.processes],
                "result_path": self.result_path, "result_sha256": self.result_sha256}

    @classmethod
    def from_dict(cls, value: Any) -> GenerationNonpass:
        raw = _keys(value, cls, "nonpass")
        return cls(raw["generation_id"], raw["status"], raw["reason"],
                   tuple(ComponentEvidence.from_dict(item) for item in raw["processes"]),
                   raw["result_path"], raw["result_sha256"])


@dataclass(frozen=True)
class GenerationReview:
    candidate: CandidateRef
    reviewed_candidate_sha: str
    verdict: str
    reason: str
    result_sha256: str
    technical_session_id: str
    client_session_id: str
    artifact_sha256: str
    review_spec: dict[str, Any]
    result_path: str

    def __post_init__(self) -> None:
        if type(self.candidate) is not CandidateRef or self.candidate.candidate_sha != self.reviewed_candidate_sha \
                or not _HEX40(self.reviewed_candidate_sha) or not _HEX64(self.result_sha256) \
                or not _HEX64(self.artifact_sha256):
            raise ProgramStoreError("generation:review_lineage")
        if self.verdict not in {"accepted", "repair_required", "verification_required", "inconclusive", "cancelled"} \
                or not isinstance(self.reason, str) or len(self.reason) > 160:
            raise ProgramStoreError("generation:review_status")
        for name in ("technical_session_id", "client_session_id"):
            _identity(getattr(self, name), name)
        _path(self.result_path)
        self.pipeline_spec(self.candidate.artifact_path)

    def pipeline_spec(self, state_root):
        """Reconstruct only durable, non-secret reviewer/check configuration."""
        from .nextgen_review_models import Budget, ReviewerProfile
        from .review_pipeline import ReviewSpec, TrustedCheck, _review_spec_binding
        if set(self.review_spec) != {"request_id", "parent_correlation_id", "profiles",
                                     "reviewers_sha256", "required_checks"}:
            raise ProgramStoreError("generation:review_spec")
        try:
            profiles = tuple(ReviewerProfile.parse(item) for item in self.review_spec["profiles"])
            if len(profiles) != 2 or [item.view for item in profiles] != ["technical", "client"]:
                raise ProgramStoreError("generation:review_spec")
            checks = tuple(TrustedCheck(item["check_id"], tuple(item["argv"]), item["timeout_s"])
                           for item in self.review_spec["required_checks"])
            spec = ReviewSpec(self.review_spec["request_id"], self.review_spec["parent_correlation_id"],
                              Path(state_root), *profiles, checks, Budget(seconds=1.0, steps=2))
            if _review_spec_binding(spec) != self.review_spec:
                raise ProgramStoreError("generation:review_spec")
            return spec
        except (KeyError, IndexError, TypeError, ValueError, WorkError) as exc:
            raise ProgramStoreError("generation:review_spec") from exc

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> GenerationReview:
        raw = _keys(value, cls, "review")
        raw["candidate"] = CandidateRef.from_dict(raw["candidate"])
        return cls(**raw)


def pipeline_step_usage(result: Any) -> StepUsage:
    from .nextgen_review_models import PipelineResult
    if type(result) is not PipelineResult or result.budget is None:
        raise ProgramStoreError("program:review_step_budget_receipt")
    return _step_usage(result.budget, "review")


def review_step_usage(review: GenerationReview, result: Any) -> StepUsage:
    """Bind review resource counters to the exact admitted result/request."""
    from .nextgen_review_models import PipelineResult
    if type(review) is not GenerationReview or type(result) is not PipelineResult \
            or result.request_id != review.review_spec["request_id"] \
            or result.status == "accepted" and review.verdict != "accepted" \
            or result.status != "accepted" and review.verdict == "accepted":
        raise ProgramStoreError("program:review_step_budget_binding")
    return pipeline_step_usage(result)


@dataclass(frozen=True)
class ProgramReview:
    """The verdict and an ephemeral, parent-issued positive-admission capability.

    The capability is deliberately absent from serialized evidence. A result
    reconstructed after a restart must go through two new reviewer processes;
    restoring a receipt cannot restore execution authority.
    """

    review: GenerationReview
    verdict: ReviewVerdict
    execution: GenerationExecution | None = None
    admission: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.review) is not GenerationReview or type(self.verdict) is not ReviewVerdict \
                or (self.execution is not None and type(self.execution) is not GenerationExecution) \
                or (self.review.verdict != "accepted" and self.admission is not None):
            raise ProgramStoreError("generation:review_contract")


class _Lineage:
    """Public compatibility slot intentionally absent for parent FileEffects."""

    def __init__(self, candidate: CandidateRef):
        self.candidate = candidate

    @staticmethod
    def validate_evidence(item: CandidateProcessEvidence) -> None:
        if type(item) is not CandidateProcessEvidence:
            raise ProgramStoreError("candidate_process:type")


class ProgramGenerationStore:
    """Private append-only database; no mutation-through-inspection interface."""

    def __init__(self, directory: str | Path, *, clock: Callable[[], float],
                 fence: Callable[[AttemptLease], None] | None = None,
                 admission: PinnedStateDirectory | None = None):
        self.directory = Path(directory)
        self._fence = fence
        try:
            self._root = PinnedStateDirectory(self.directory)
        except (OSError, PolicyError) as exc:
            raise ProgramStoreError("program_store:private_path") from exc
        if admission is not None and (type(admission) is not PinnedStateDirectory
                or admission.path != Path(os.path.abspath(self.directory)).parent):
            self._root.close()
            raise ProgramStoreError("program_store:admission_root")
        self._admission_root = admission
        self.clock = clock
        self._lock = threading.RLock()
        self._admission_owner = None
        self._admission_depth = 0
        # Explicit parent ownership is narrower than a fork's inherited
        # snapshot. Only the lifecycle owner may drain its pinned root.
        self._root_owned_by_parent = admission is not None
        self._close_root_failed = False
        self._admission_users = 0
        self._closed = False
        try:
            self._ensure()
        except Exception:
            self._root.close()
            self._closed = True
            raise

    def _connect(self) -> sqlite3.Connection:
        if self._closed:
            raise ProgramStoreError("program_store:closed")
        conn = self._root.connect()
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure(self) -> None:
        try:
            conn = self._connect()
            try:
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, COMPOSITION_VERSION):
                    raise ProgramStoreError("program_store:schema_version")
                if version == 0:
                    conn.executescript("""
                    CREATE TABLE records (
                        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                        attempt_id TEXT NOT NULL, kind TEXT NOT NULL,
                        record_digest TEXT NOT NULL, previous_digest TEXT NOT NULL,
                        record_json TEXT NOT NULL,
                        UNIQUE(attempt_id, record_digest));
                    """)
                    conn.execute("PRAGMA user_version=" + str(COMPOSITION_VERSION))
                conn.commit()
                os.chmod("state.sqlite3", 0o600, dir_fd=self._root._fd, follow_symlinks=False)
                self._root.verify_database(conn)
            finally:
                self._root.close_connection(conn)
        except (OSError, PolicyError, sqlite3.Error) as exc:
            raise ProgramStoreError("program_store:private_path") from exc

    def close(self) -> None:
        # Never close an admission descriptor beneath its own yield. Parent-
        # owned child roots use the still-live parent root as their fence;
        # standalone roots close after the final unlock in review_admission.
        with self._lock:
            owner = threading.get_ident()
            if self._closed and (self._root_owned_by_parent
                                 or self._admission_owner == owner):
                return
            if self._admission_owner not in (None, owner):
                raise ProgramStoreError("program:review_admission_fenced")
            retry_failed_release = (self._close_root_failed or self._closed) \
                and self._admission_users == 0 and self._root_owned_by_parent is False
        if retry_failed_release:
            # A logical close marker alone is not terminal for a standalone
            # root. Standalone same-owner nested close must remain a no-op,
            # but after its final admission unlock every public contender
            # joins this lock, even while another caller is in its root drain.
            # Recheck the actual root outcome only after acquiring it: either
            # the predecessor completed (terminal success), or it published a
            # retryable failure. No competing caller can drain the same raw
            # descriptors or return success before that outcome.
            with self._root._close_lock:
                with self._lock:
                    if self._closed and (self._root_owned_by_parent
                                         or self._root._closed):
                        return
                    if (self._admission_owner not in (None, owner)
                            or self._admission_users != 0 or self._root_owned_by_parent):
                        raise ProgramStoreError("program:review_admission_fenced")
                try:
                    self._root.close()
                except BaseException:
                    # Failure is still pending and retryable. Publish that
                    # outcome before releasing the next lifecycle contender.
                    with self._lock:
                        self._close_root_failed = True
                        self._closed = False
                    raise
                with self._lock:
                    self._close_root_failed = False
                    self._closed = True
            return
        with self.review_admission():
            if self._root_owned_by_parent and self._admission_depth == 1:
                self._root.close()
            with self._lock:
                self._closed = True

    def _admission_fd(self) -> int:
        """Revalidate a database/directory identity already pinned by its owner."""
        root = self._admission_root or self._root
        try:
            root._verify_directory()
            root.stat("state.sqlite3")
            return root._fd
        except (OSError, PolicyError) as exc:
            raise ProgramStoreError("program_store:private_path") from exc

    @contextmanager
    def review_admission(self):
        """Fence writers through an inode-stable pinned descriptor, never a pathname.

        The only cross-yield exclusion is nonblocking POSIX ``flock``. Shared
        per-instance owner/depth bookkeeping prevents two threads on the same
        open file description from both entering, and never holds a Python
        mutex across a parent call. Cross-store paths use distinct, equivalently
        pinned open file descriptions for genuine process-local exclusion.
        A normal NextGenStore supplies its verified parent state directory.
        Standalone sidecars own and defer their pinned root until users drain.
        """
        owner = threading.get_ident()
        with self._lock:
            if self._closed or self._close_root_failed:
                # A failed deferred drain still fences new writers until its
                # explicit lifecycle retry has completed. It may be logically
                # open for diagnostic purposes, but its root retains only the
                # failed descriptors and cannot admit another borrower.
                raise ProgramStoreError("program_store:closed")
            outermost = self._admission_owner is None
            nested = self._admission_owner == owner
            if not outermost and not nested:
                # flock may re-lock the same open file description in two
                # threads of a process. That is not admission mutual exclusion.
                raise ProgramStoreError("program:review_admission_fenced")
            if outermost:
                # Reserve ownership before the first descriptor inspection or
                # flock call.  Another thread sharing this open-file description
                # must see the owner even when flock itself would succeed.  The
                # bounded try/finally below releases this reservation on every
                # acquisition, validation, body, or unlock error path.
                self._admission_users += 1
                self._admission_owner = owner
                self._admission_depth = 1
            else:
                self._admission_depth += 1
        descriptor = None
        locked = False
        try:
            if outermost:
                descriptor = self._admission_fd()
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN):
                        raise ProgramStoreError("program_store:private_path") from exc
                    raise ProgramStoreError("program:review_admission_fenced") from exc
                locked = True
                self._admission_fd()
            # No bookkeeping/mutex is held across a parent call or this yield.
            yield
        finally:
            close_root = False
            with self._lock:
                if nested:
                    self._admission_depth -= 1
                else:
                    self._admission_users -= 1
                    if self._admission_owner == owner:
                        self._admission_owner = None
                        self._admission_depth = 0
                close_root = self._closed and self._admission_users == 0 \
                    and self._admission_root is None and not self._root_owned_by_parent
            if locked:
                # Drop the OS exclusion before the final close below; a waiting
                # reader sees this writer's release, never a stale path/lease.
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            if close_root:
                # The final drain contains no user yield. Keep one root owner
                # through both descriptor release and failed-state publication;
                # ordinary later retries are never poisoned by a closing flag.
                with self._root._close_lock:
                    try:
                        self._root.close()
                    except BaseException:
                        # A failed deferred drain must not be a future no-op.
                        with self._lock:
                            self._close_root_failed = True
                            self._closed = False
                        raise

    def append(self, lease: AttemptLease, kind: str, record: Any, *,
               fence: Callable[[AttemptLease], None] | None = None) -> str:
        if fence is None:
            fence = self._fence
        if fence is None:
            raise ProgramStoreError("program_store:fence_required")
        if not isinstance(lease, AttemptLease) or kind not in {
            "claimed", "process", "candidate", "review_reserved", "reviewed", "nonpass", "interrupted"
        }:
            raise ProgramStoreError("program_store:record_type")
        if hasattr(record, "to_dict"):
            value = record.to_dict()
        elif isinstance(record, Mapping):
            value = dict(record)
        else:
            raise ProgramStoreError("program_store:record")
        raw = canonical_json({"schema_version": COMPOSITION_VERSION, "lease": asdict(lease),
                              "kind": kind, "record": value})
        if len(raw) > 2 * 1024 * 1024:
            raise ProgramStoreError("program_store:record_bounded")
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        with self.review_admission(), self._lock:
            fence(lease)
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                fence(lease)
                previous = conn.execute("SELECT record_digest FROM records WHERE attempt_id=? "
                                        "ORDER BY sequence DESC LIMIT 1", (lease.attempt_id,)).fetchone()
                previous_digest = previous[0] if previous else "0" * 64
                duplicate = conn.execute("SELECT record_json,kind FROM records WHERE attempt_id=? AND record_digest=?",
                                         (lease.attempt_id, digest)).fetchone()
                if duplicate is not None:
                    if duplicate["record_json"] != raw or duplicate["kind"] != kind:
                        raise ProgramStoreError("program_store:duplicate_conflict")
                    raise ProgramStoreError("program_store:stale_or_duplicate")
                conn.execute("INSERT INTO records(attempt_id,kind,record_digest,previous_digest,record_json) VALUES(?,?,?,?,?)",
                             (lease.attempt_id, kind, digest, previous_digest, raw))
                conn.commit()
                return digest
            except (OSError, PolicyError, sqlite3.Error) as exc:
                if conn.in_transaction:
                    conn.rollback()
                raise ProgramStoreError("program_store:append_failed") from exc
            finally:
                self._root.close_connection(conn)

    def reserve_generation_review(self, lease: AttemptLease, reservation: ReviewStepReservation,
                                  execution: GenerationExecution, result: Any, allowed_steps: int) -> None:
        """Reserve before child launch; reuse only the exact fenced review request."""
        if type(reservation) is not ReviewStepReservation \
                or reservation.generation_id != execution.candidate.generation_id:
            raise ProgramStoreError("program:step_reservation_lineage")
        with self.review_admission(), self._lock:
            saved = self.records(lease, fence=self._fence)
            for item in saved:
                if item["kind"] != "review_reserved" \
                        or item["record"]["request_id"] != reservation.request_id:
                    continue
                if ReviewStepReservation.from_dict(item["record"]) != reservation:
                    raise ProgramStoreError("program:step_reservation_duplicate")
                # Replaying the same request does not prove capacity or admit
                # its result. The controller rechecks before spawning either
                # child, and closing admission rechecks the immutable ledger.
                return
            _step_bound(execution, result, [*saved, {"kind": "review_reserved",
                "record": reservation.to_dict()}], allowed_steps)
            self.append(lease, "review_reserved", reservation, fence=self._fence)

    def records(self, lease: AttemptLease, *, fence: Callable[[AttemptLease], None] | None = None) -> list[dict[str, Any]]:
        if not isinstance(lease, AttemptLease):
            raise ProgramStoreError("program_store:lease")
        fence = None if fence is None else fence
        if fence is not None:
            fence(lease)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM records WHERE attempt_id=? ORDER BY sequence", (lease.attempt_id,)).fetchall()
                result, previous = [], "0" * 64
                for row in rows:
                    raw = row["record_json"]
                    if row["previous_digest"] != previous \
                            or row["record_digest"] != hashlib.sha256(raw.encode()).hexdigest():
                        raise ProgramStoreError("program_store:chain")
                    value = load_json_object(raw)
                    stored_lease = AttemptLease(**_keys(value.get("lease"), AttemptLease, "lease"))
                    if value.get("schema_version") != COMPOSITION_VERSION or value.get("kind") != row["kind"] \
                            or (stored_lease.task_id, stored_lease.attempt_id) != (lease.task_id, lease.attempt_id):
                        raise ProgramStoreError("program_store:lineage")
                    result.append({"sequence": row["sequence"], "kind": row["kind"],
                                   "record_digest": row["record_digest"],
                                   "lease": asdict(stored_lease), "record": value["record"]})
                    previous = row["record_digest"]
                return result
            finally:
                self._root.close_connection(conn)
