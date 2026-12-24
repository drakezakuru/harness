"""Typed NextGenSqX work contracts and explicit time/step/cycle bounds.

The records in this module are deliberately independent from an executor or model
implementation.  A queued task is an owner-accepted intent, not a model proposal
that has approved itself.  ``reviewed`` means candidate evidence was reviewed; it
never means committed, integrated, deployed, or released (the integrator is a
separate component).

All time limits are seconds, all timestamps ending in ``wall_seconds`` are Unix
time, and monotonic values are never used as durable wall-clock timestamps.
Only the Python standard library is used.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, fields
from enum import Enum
from typing import Any, ClassVar, Mapping

JsonValue = None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
JsonObject = dict[str, JsonValue]
SCHEMA_VERSION = 1
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REASON = re.compile(r"[a-z][a-z0-9_.:-]{0,160}\Z")
_FORBIDDEN_BUDGET_KEYS = frozenset({
    "max_tokens", "max_output_tokens", "token_budget", "tokens", "token_limit",
    "usd", "usd_budget", "budget_usd", "cost_limit_usd", "dollar_budget",
})


class WorkError(ValueError):
    """A fail-closed contract error, identified by a stable short code."""


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    REVIEW_WAIT = "review_wait"
    RETRY_WAIT = "retry_wait"
    PAUSED = "paused"
    REVIEWED = "reviewed"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


TERMINAL_TASK_STATES = frozenset({
    TaskStatus.REVIEWED, TaskStatus.REJECTED, TaskStatus.BLOCKED, TaskStatus.CANCELLED,
})


class AttemptStatus(str, Enum):
    PREPARED = "prepared"
    IMPLEMENTING = "implementing"
    VERIFYING = "verifying"
    WHOLE_BODY_REVIEW = "whole_body_review"
    TAIL_REREVIEW = "tail_rereview"
    REVIEWED = "reviewed"
    RETRY_WAIT = "retry_wait"
    INTERRUPTED = "interrupted"
    EXPIRED = "expired"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    STALE = "stale"


class RunStatus(str, Enum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    STOP_ALREADY_ACTIVE = "stop_already_active"


class WaitKind(str, Enum):
    NONE = "none"
    PROVIDER = "provider"
    VERIFICATION = "verification"
    REVIEW = "review"
    INTEGRATION = "integration"
    BACKOFF = "backoff"


class Phase(str, Enum):
    """Persistent lifecycle checkpoints; not a claim that later phases ran."""

    RECOVER = "recover"
    VALIDATE_INTENT = "validate_intent"
    SELECT = "select"
    ACCEPT = "accept"
    LEASE = "lease"
    IMPLEMENT = "implement"
    VERIFY = "verify"
    WHOLE_BODY_REVIEW = "whole_body_review"
    REPAIR = "repair"
    TAIL_REREVIEW = "tail_rereview"
    INTEGRATE = "integrate"
    ROLLBACK = "rollback"
    RECOVERY = "recovery"
    WAITING_OWNER = "waiting_owner"
    NEXT = "next"


def _identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise WorkError(f"{field}:invalid")
    return value


def _text(value: str, field: str, *, max_length: int = 512) -> str:
    if (not isinstance(value, str) or not value or len(value) > max_length
            or any(ord(char) < 32 for char in value)):
        raise WorkError(f"{field}:invalid")
    return value


def _reason(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or not _REASON.fullmatch(value)):
        raise WorkError("reason:invalid")
    return value


def _finite_seconds(value: float, field: str, *, zero: bool = False) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise WorkError(f"{field}:invalid")
    value = float(value)
    if value < 0 or (value == 0 and not zero):
        raise WorkError(f"{field}:invalid")
    return value


def _integer(value: int, field: str, *, minimum: int = 0, maximum: int = 1_000_000) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise WorkError(f"{field}:invalid")
    return value


def _keys(data: Mapping[str, Any], cls: type) -> None:
    if not isinstance(data, Mapping):
        raise WorkError("record:not_object")
    expected = {item.name for item in fields(cls) if not item.name.startswith("_")}
    if set(data) != expected:
        raise WorkError("record:keys")


def _object_no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise WorkError("json:duplicate_key")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise WorkError(f"json:non_finite:{value}")


def load_json_object(raw: str | bytes, *, max_bytes: int = 2_000_000) -> JsonObject:
    """Strict storage/config input: duplicates, NaN and non-object roots fail."""

    if not isinstance(raw, (str, bytes)) or len(raw) > max_bytes:
        raise WorkError("json:size")
    try:
        value = json.loads(raw, object_pairs_hook=_object_no_duplicates, parse_constant=_constant)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise WorkError("json:malformed") from exc
    if not isinstance(value, dict):
        raise WorkError("json:root")
    return value


def canonical_json(value: Any, *, max_bytes: int = 2_000_000) -> str:
    """Canonical bounded JSON for identity/hashing and private durable records."""

    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")
    if len(encoded) > max_bytes:
        raise WorkError("json:size")
    text = encoded.decode("utf-8")
    # Reject parser extensions and duplicate keys even for programmatic records.
    return json.dumps(
        load_json_object(text) if text.startswith("{") else json.loads(text),
        ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True,
    )


def digest_json(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def evidence_tail_digest(attempt_id: str, candidate_digest: str,
                         observations: Mapping[str, str]) -> str:
    """Identify one attempt's candidate and freshly observed content hashes.

    This is a keyed evidence witness, not a review verdict. Volatile process
    timestamps are intentionally excluded so an independent reviewer can commit
    to the witness before the store performs its fresh comparison.
    """
    if not isinstance(observations, Mapping) or not observations:
        raise WorkError("tail:observations")
    for path, value in observations.items():
        if not isinstance(path, str) or not isinstance(value, str) \
                or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise WorkError("tail:observation_hash")
    return digest_json({"attempt_id": attempt_id, "candidate_digest": candidate_digest,
                        "observations": dict(observations)})


def validate_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    if not paths or len(paths) > 1024 or len(set(paths)) != len(paths):
        raise WorkError("paths:invalid")
    for path in paths:
        if (not isinstance(path, str) or not path or path.startswith(("/", "\\"))
                or "\\" in path or "\x00" in path or len(path) > 2048):
            raise WorkError("path:invalid")
        parts = path.split("/")
        if any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts):
            raise WorkError("path:invalid")
        if any(ord(char) < 32 for char in path):
            raise WorkError("path:invalid")
    return tuple(paths)


def reject_budget_aliases(value: Any) -> None:
    """Reject old token/dollar controls rather than silently ignoring them."""

    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise WorkError("json:key")
            normalized = key.strip().casefold().replace("-", "_")
            if normalized in _FORBIDDEN_BUDGET_KEYS or "token" in normalized \
                    or "dollar" in normalized or normalized.startswith("cost_") \
                    or normalized.endswith("_cost") or normalized.startswith("usd") \
                    or normalized.endswith("_usd"):
                raise WorkError("budget:only_seconds_steps_cycles")
            reject_budget_aliases(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            reject_budget_aliases(child)


@dataclass(frozen=True)
class AttemptBudget:
    seconds: float
    steps: int
    cycles: int

    def __post_init__(self) -> None:
        _finite_seconds(self.seconds, "budget.seconds")
        _integer(self.steps, "budget.steps", minimum=1, maximum=100_000)
        _integer(self.cycles, "budget.cycles", minimum=1, maximum=100_000)

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AttemptBudget":
        reject_budget_aliases(data)
        _keys(data, cls)
        return cls(seconds=data["seconds"], steps=data["steps"], cycles=data["cycles"])


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    backoff_seconds: float = 1.0

    def __post_init__(self) -> None:
        _integer(self.max_attempts, "retry.max_attempts", minimum=1, maximum=64)
        _finite_seconds(self.backoff_seconds, "retry.backoff_seconds", zero=True)
        if self.backoff_seconds > 3600:
            raise WorkError("retry.backoff_seconds:too_large")

    def delay(self, completed_attempts: int) -> float:
        _integer(completed_attempts, "attempts", maximum=64)
        # Bounded exponential delay, never a zero-delay hot retry loop.
        return min(3600.0, self.backoff_seconds * (2 ** min(completed_attempts - 1, 12)))

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RetryPolicy":
        reject_budget_aliases(data)
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class OwnerGrant:
    """An out-of-band owner decision snapshot; content is authority, not advice."""

    program_id: str
    grant_id: str
    decision_epoch: int
    decision_ref: str
    actions: tuple[str, ...]
    tools: tuple[str, ...]
    owned_paths: tuple[str, ...]

    def __post_init__(self) -> None:
        _identifier(self.program_id, "program_id")
        _identifier(self.grant_id, "grant_id")
        _integer(self.decision_epoch, "decision_epoch", minimum=1, maximum=2**63 - 1)
        _text(self.decision_ref, "decision_ref")
        if not self.actions or not self.tools or not self.owned_paths:
            raise WorkError("grant:empty")
        for value, field in ((self.actions, "grant.action"), (self.tools, "grant.tool")):
            if len(value) != len(set(value)):
                raise WorkError(f"{field}:duplicate")
            for item in value:
                _text(item, field, max_length=200)
        validate_paths(self.owned_paths)

    @property
    def digest(self) -> str:
        return digest_json(asdict(self))

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "OwnerGrant":
        _keys(data, cls)
        return cls(
            program_id=data["program_id"], grant_id=data["grant_id"],
            decision_epoch=data["decision_epoch"], decision_ref=data["decision_ref"],
            actions=tuple(data["actions"]) if isinstance(data["actions"], list) else data["actions"],
            tools=tuple(data["tools"]) if isinstance(data["tools"], list) else data["tools"],
            owned_paths=(tuple(data["owned_paths"]) if isinstance(data["owned_paths"], list)
                         else data["owned_paths"]),
        )


@dataclass(frozen=True)
class StopSemantics:
    cancel_grace_seconds: float = 2.0
    pause_between_attempts: bool = True

    def __post_init__(self) -> None:
        _finite_seconds(self.cancel_grace_seconds, "stop.cancel_grace_seconds", zero=True)
        if self.cancel_grace_seconds > 30:
            raise WorkError("stop.cancel_grace_seconds:too_large")
        if type(self.pause_between_attempts) is not bool:
            raise WorkError("stop.pause_between_attempts:invalid")

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StopSemantics":
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class WorkIntent:
    """Immutable accepted intent persisted before any attempt or process starts."""

    program_id: str
    task_id: str
    stable_task_key: str
    title: str
    source_ref: str
    parent_id: str | None
    parent_attempt_id: str | None
    branch: str
    worktree: str
    session_id: str
    grant: OwnerGrant
    owner_id: str
    selected_action: str
    selected_input_json: str
    owned_paths: tuple[str, ...]
    tools: tuple[str, ...]
    parent_base_sha: str
    evidence_paths: tuple[str, ...]
    budget: AttemptBudget
    retry: RetryPolicy
    stop: StopSemantics
    accepted_intent: bool = False
    fixture: bool = False
    supersedes: str | None = None
    priority: int = 100

    def __post_init__(self) -> None:
        for value, field in (
            (self.program_id, "program_id"), (self.task_id, "task_id"),
            (self.stable_task_key, "stable_task_key"), (self.session_id, "session_id"),
        ):
            _identifier(value, field)
        if self.parent_id is not None:
            _identifier(self.parent_id, "parent_id")
        if self.parent_attempt_id is not None:
            _identifier(self.parent_attempt_id, "parent_attempt_id")
        if self.supersedes is not None:
            _identifier(self.supersedes, "supersedes")
        _text(self.title, "title", max_length=2000)
        _text(self.source_ref, "source_ref")
        _text(self.branch, "branch", max_length=300)
        if (self.branch.startswith(("/", "-")) or self.branch.endswith(("/", "."))
                or ".." in self.branch or "@{" in self.branch or "\\" in self.branch
                or any(ord(char) < 32 for char in self.branch)):
            raise WorkError("branch:invalid")
        if self.worktree != ".":
            validate_paths((self.worktree,))
        _text(self.selected_action, "selected_action", max_length=200)
        _integer(self.priority, "priority", minimum=0, maximum=10000)
        if not self.tools or len(self.tools) != len(set(self.tools)):
            raise WorkError("tools:invalid")
        for tool in self.tools:
            _text(tool, "tool", max_length=200)
        validate_paths(self.owned_paths)
        validate_paths(self.evidence_paths)
        if not isinstance(self.parent_base_sha, str) or not _SHA.fullmatch(self.parent_base_sha):
            raise WorkError("parent_base_sha:invalid")
        if not isinstance(self.budget, AttemptBudget) or not isinstance(self.retry, RetryPolicy):
            raise WorkError("attempt_bounds:invalid")
        if not isinstance(self.stop, StopSemantics) or not isinstance(self.grant, OwnerGrant):
            raise WorkError("authority_or_stop:invalid")
        if self.program_id != self.grant.program_id:
            raise WorkError("authority:program_mismatch")
        _identifier(self.owner_id, "owner_id")
        selection = load_json_object(self.selected_input_json)
        reject_budget_aliases(selection)
        if canonical_json(selection) != self.selected_input_json:
            raise WorkError("selected_input_json:not_canonical")
        if type(self.accepted_intent) is not bool or type(self.fixture) is not bool:
            raise WorkError("intent_flags:invalid")

    @property
    def input_digest(self) -> str:
        return digest_json({
            "action": self.selected_action, "input": load_json_object(self.selected_input_json),
            "parent_base_sha": self.parent_base_sha, "branch": self.branch,
            "worktree": self.worktree, "session_id": self.session_id,
        })

    @property
    def intent_digest(self) -> str:
        return digest_json(asdict(self))

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorkIntent":
        _keys(data, cls)
        reject_budget_aliases(data)
        for field_name in ("owned_paths", "tools", "evidence_paths"):
            value = data[field_name]
            if not isinstance(value, (list, tuple)):
                raise WorkError(f"{field_name}:invalid")
        values = dict(data)
        values["grant"] = OwnerGrant.from_dict(data["grant"])
        values["budget"] = AttemptBudget.from_dict(data["budget"])
        values["retry"] = RetryPolicy.from_dict(data["retry"])
        values["stop"] = StopSemantics.from_dict(data["stop"])
        for field_name in ("owned_paths", "tools", "evidence_paths"):
            values[field_name] = tuple(data[field_name])
        values["selected_input_json"] = canonical_json(load_json_object(data["selected_input_json"]))
        return cls(**values)


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_identity: str

    def __post_init__(self) -> None:
        _integer(self.pid, "pid", minimum=1, maximum=2**63 - 1)
        _text(self.start_identity, "start_identity", max_length=160)

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProcessIdentity":
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class FileEffect:
    path: str
    before_sha256: str | None
    after_sha256: str | None
    after_bytes: int | None

    def __post_init__(self) -> None:
        validate_paths((self.path,))
        for value in (self.before_sha256, self.after_sha256):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)):
                raise WorkError("file_effect:digest")
        if self.before_sha256 == self.after_sha256:
            raise WorkError("file_effect:unchanged")
        if self.after_bytes is not None:
            _integer(self.after_bytes, "file_effect.bytes", maximum=2**63 - 1)
        if self.after_sha256 is None and self.after_bytes is not None:
            raise WorkError("file_effect:bytes_without_content")

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "FileEffect":
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class ProcessEvidence:
    identity: ProcessIdentity
    argv_sha256: str
    started_wall_seconds: float
    ended_wall_seconds: float
    started_monotonic: float
    ended_monotonic: float
    exit_code: int
    waiter_observed_exit: bool
    edits: tuple[FileEffect, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, ProcessIdentity):
            raise WorkError("process.identity:invalid")
        if not isinstance(self.argv_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.argv_sha256):
            raise WorkError("process.argv_sha256:invalid")
        for value, field in ((self.started_wall_seconds, "start_wall"), (self.ended_wall_seconds, "end_wall"),
                             (self.started_monotonic, "start_monotonic"), (self.ended_monotonic, "end_monotonic")):
            _finite_seconds(value, field, zero=True)
        if self.ended_wall_seconds < self.started_wall_seconds or self.ended_monotonic < self.started_monotonic:
            raise WorkError("process.time_order")
        if type(self.exit_code) is not int or type(self.waiter_observed_exit) is not bool:
            raise WorkError("process.outcome")
        if not self.edits or len({item.path for item in self.edits}) != len(self.edits):
            raise WorkError("process.effects")
        if not all(isinstance(item, FileEffect) for item in self.edits):
            raise WorkError("process.effect_type")

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ProcessEvidence":
        _keys(data, cls)
        values = dict(data)
        values["identity"] = ProcessIdentity.from_dict(data["identity"])
        values["edits"] = tuple(FileEffect.from_dict(item) for item in data["edits"])
        return cls(**values)


@dataclass(frozen=True)
class ExecutionResult:
    """Worker observation; ``candidate_ready`` is not autonomous acceptance."""

    status: str
    attempt_id: str
    run_id: str
    lease_epoch: int
    steps_used: int
    cycles_used: int
    evidence: ProcessEvidence | None
    reason: str | None = None
    failure_fingerprint: str | None = None

    VALID: ClassVar = frozenset({
        "candidate_ready", "repair_required", "verification_required", "inconclusive", "blocked_owner", "unknown",
    })

    def __post_init__(self) -> None:
        if self.status not in self.VALID:
            raise WorkError("execution.status")
        _identifier(self.attempt_id, "attempt_id")
        _identifier(self.run_id, "run_id")
        _integer(self.lease_epoch, "lease_epoch", minimum=1, maximum=2**63 - 1)
        _integer(self.steps_used, "steps_used", maximum=100_000)
        _integer(self.cycles_used, "cycles_used", maximum=100_000)
        _reason(self.reason)
        if self.evidence is not None and not isinstance(self.evidence, ProcessEvidence):
            raise WorkError("execution.evidence")
        if self.status == "candidate_ready" and self.evidence is None:
            raise WorkError("execution.missing_evidence")
        if self.status != "candidate_ready" and self.evidence is not None:
            raise WorkError("execution:unexpected_evidence")
        if self.failure_fingerprint is not None:
            if (not isinstance(self.failure_fingerprint, str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.failure_fingerprint)):
                raise WorkError("execution.fingerprint")

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ExecutionResult":
        _keys(data, cls)
        values = dict(data)
        values["evidence"] = ProcessEvidence.from_dict(data["evidence"]) if data["evidence"] is not None else None
        return cls(**values)


@dataclass(frozen=True)
class ReviewVerdict:
    """Typed advice from an injected independent reviewer; never an owner grant."""

    status: str
    reviewed_candidate_digest: str
    reviewer_id: str
    provider_identity: str
    whole_body_sha256: str
    tail_sha256: str
    reason: str | None = None

    VALID: ClassVar = frozenset({
        "accepted", "repair_required", "verification_required", "rejected", "inconclusive",
    })

    def __post_init__(self) -> None:
        if self.status not in self.VALID:
            raise WorkError("review.status")
        for value, field in ((self.reviewed_candidate_digest, "review.candidate"),
                             (self.whole_body_sha256, "review.whole_body"), (self.tail_sha256, "review.tail")):
            if not isinstance(value, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64,72}", value):
                raise WorkError(f"{field}:invalid")
        for value, field in ((self.reviewer_id, "review.reviewer"), (self.provider_identity, "review.provider")):
            _text(value, field, max_length=300)
        _reason(self.reason)

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReviewVerdict":
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class TaskRecord:
    intent: WorkIntent
    revision: int
    status: TaskStatus
    priority: int
    attempts: int
    active_attempt_id: str | None
    lease_epoch: int
    run_id: str | None
    run_epoch: int | None
    wait_kind: WaitKind
    not_before_wall_seconds: float
    updated_wall_seconds: float
    reason: str | None
    repeated_fingerprint: str | None
    repeated_count: int
    candidate_digest: str | None

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @property
    def task_id(self) -> str:
        return self.intent.task_id

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "TaskRecord":
        try:
            record = cls(
                intent=WorkIntent.from_dict(load_json_object(row["intent_json"])),
                revision=_integer(row["revision"], "revision", minimum=1, maximum=2**63 - 1),
                status=TaskStatus(row["status"]), priority=_integer(row["priority"], "priority", maximum=10000),
                attempts=_integer(row["attempts"], "attempts", maximum=64),
                active_attempt_id=row["active_attempt_id"], lease_epoch=_integer(
                    row["lease_epoch"], "lease_epoch", maximum=2**63 - 1),
                run_id=row["run_id"], run_epoch=row["run_epoch"], wait_kind=WaitKind(row["wait_kind"]),
                not_before_wall_seconds=row["not_before_wall_seconds"],
                updated_wall_seconds=row["updated_wall_seconds"],
                reason=_reason(row["reason"]), repeated_fingerprint=row["repeated_fingerprint"],
                repeated_count=_integer(row["repeated_count"], "repeated_count", maximum=64),
                candidate_digest=row["candidate_digest"],
            )
        except (ValueError, TypeError, KeyError) as exc:
            raise WorkError("stored_task:invalid") from exc
        if record.active_attempt_id is not None:
            _identifier(record.active_attempt_id, "active_attempt_id")
        if record.run_id is not None:
            _identifier(record.run_id, "run_id")
        if record.run_epoch is not None:
            _integer(record.run_epoch, "run_epoch", minimum=1, maximum=2**63 - 1)
        _finite_seconds(record.not_before_wall_seconds, "not_before_wall_seconds", zero=True)
        _finite_seconds(record.updated_wall_seconds, "updated_wall_seconds", zero=True)
        if record.candidate_digest is not None and (
            not isinstance(record.candidate_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", record.candidate_digest)
        ):
            raise WorkError("stored_task:candidate")
        if record.status not in {TaskStatus.RUNNING, TaskStatus.REVIEW_WAIT, TaskStatus.PAUSED}:
            if record.active_attempt_id is not None:
                raise WorkError("stored_task:attempt_binding")
        if _integer(record.priority, "priority", maximum=10000) != record.intent.priority:
            raise WorkError("stored_task:priority")
        return record


@dataclass(frozen=True)
class ReviewTransmission:
    """Durable request identity, never a completed review verdict."""
    attempt_id: str
    correlation_id: str
    candidate_digest: str
    run_id: str
    run_epoch: int
    lease_epoch: int
    status: str = "pending"

    def __post_init__(self) -> None:
        _identifier(self.attempt_id, "review_pending.attempt_id")
        if self.status != "pending":
            raise WorkError("review_pending.status")
        _text(self.correlation_id, "review_pending.correlation_id", max_length=200)
        _identifier(self.run_id, "review_pending.run")
        _integer(self.run_epoch, "review_pending.run_epoch", minimum=1, maximum=2**63 - 1)
        _integer(self.lease_epoch, "review_pending.lease_epoch", minimum=1, maximum=2**63 - 1)
        if not isinstance(self.candidate_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.candidate_digest):
            raise WorkError("review_pending.candidate")

    def to_dict(self) -> JsonObject:
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        _keys(data, cls)
        return cls(**data)


@dataclass(frozen=True)
class AttemptRecord:
    attempt_id: str
    task_id: str
    parent_attempt_id: str | None
    number: int
    status: AttemptStatus
    intent_json: str
    lease_epoch: int
    run_id: str
    run_epoch: int
    task_revision: int
    owner: ProcessIdentity
    worker: ProcessIdentity | None
    started_wall_seconds: float
    ended_wall_seconds: float | None
    result_json: str | None
    review_json: str | None
    reason: str | None
    phase: Phase
    before_json: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "AttemptRecord":
        try:
            record = cls(
                attempt_id=_identifier(row["attempt_id"], "attempt_id"), task_id=_identifier(row["task_id"], "task_id"),
                parent_attempt_id=row["parent_attempt_id"], number=_integer(row["number"], "attempt.number", minimum=1, maximum=64),
                status=AttemptStatus(row["status"]), intent_json=row["intent_json"],
                lease_epoch=_integer(row["lease_epoch"], "lease_epoch", minimum=1, maximum=2**63 - 1),
                run_id=_identifier(row["run_id"], "run_id"), run_epoch=_integer(
                    row["run_epoch"], "run_epoch", minimum=1, maximum=2**63 - 1),
                task_revision=_integer(row["task_revision"], "task_revision", minimum=1, maximum=2**63 - 1),
                owner=ProcessIdentity.from_dict(load_json_object(row["owner_json"])),
                worker=(ProcessIdentity.from_dict(load_json_object(row["worker_json"]))
                        if row["worker_json"] not in (None, "null") else None),
                started_wall_seconds=float(row["started_wall_seconds"]),
                ended_wall_seconds=(float(row["ended_wall_seconds"]) if row["ended_wall_seconds"] is not None else None),
                result_json=row["result_json"], review_json=row["review_json"],
                reason=_reason(row["reason"]), phase=Phase(row["phase"]),
                before_json=row.get("before_json"),
            )
            loaded_intent = WorkIntent.from_dict(load_json_object(record.intent_json))
            if loaded_intent.task_id != record.task_id:
                raise WorkError("stored_attempt:intent_binding")
        except (ValueError, TypeError, KeyError) as exc:
            raise WorkError("stored_attempt:invalid") from exc
        if record.parent_attempt_id is not None:
            _identifier(record.parent_attempt_id, "parent_attempt_id")
        _finite_seconds(record.started_wall_seconds, "started_wall_seconds", zero=True)
        if record.ended_wall_seconds is not None:
            _finite_seconds(record.ended_wall_seconds, "ended_wall_seconds", zero=True)
        if record.before_json is not None:
            before = load_json_object(record.before_json)
            if (tuple(before) != loaded_intent.evidence_paths or any(
                    value is not None and (not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value))
                    for value in before.values())):
                raise WorkError("stored_attempt:before_invalid")
        if record.result_json is not None:
            result = ExecutionResult.from_dict(load_json_object(record.result_json))
            if (result.attempt_id, result.run_id, result.lease_epoch) != (
                    record.attempt_id, record.run_id, record.lease_epoch):
                raise WorkError("stored_attempt:result_binding")
        if record.review_json is not None:
            payload = load_json_object(record.review_json)
            if payload.get("status") == "pending":
                transmission = ReviewTransmission.from_dict(payload)
                if record.phase is not Phase.WHOLE_BODY_REVIEW or record.attempt_id != transmission.attempt_id:
                    raise WorkError("stored_attempt:review_pending_binding")
            else:
                ReviewVerdict.from_dict(payload)
        return record


@dataclass(frozen=True)
class AttemptLease:
    task_id: str
    attempt_id: str
    epoch: int
    run_id: str
    run_epoch: int
    task_revision: int

    def __post_init__(self) -> None:
        _identifier(self.task_id, "task_id")
        _identifier(self.attempt_id, "attempt_id")
        _integer(self.epoch, "lease_epoch", minimum=1, maximum=2**63 - 1)
        _identifier(self.run_id, "run_id")
        _integer(self.run_epoch, "run_epoch", minimum=1, maximum=2**63 - 1)
        _integer(self.task_revision, "task_revision", minimum=1, maximum=2**63 - 1)


@dataclass(frozen=True)
class RunLease:
    run_id: str
    epoch: int
    owner: ProcessIdentity
    expires_wall_seconds: float

    def __post_init__(self) -> None:
        _identifier(self.run_id, "run_id")
        _integer(self.epoch, "run_epoch", minimum=1, maximum=2**63 - 1)
        _finite_seconds(self.expires_wall_seconds, "run.expires", zero=True)


@dataclass(frozen=True)
class OutboxDelivery:
    delivery_id: str
    task_id: str
    attempt_id: str
    kind: str
    payload: JsonObject
    payload_digest: str
    status: str
    send_attempts: int
    not_before_wall_seconds: float
    reason: str | None

    VALID: ClassVar = frozenset({"pending", "sending", "sent", "unknown", "dead_letter"})

    def __post_init__(self) -> None:
        for value, field in ((self.delivery_id, "delivery_id"), (self.task_id, "task_id"),
                             (self.attempt_id, "attempt_id"), (self.kind, "outbox.kind")):
            _identifier(value, field)
        if self.status not in self.VALID:
            raise WorkError("outbox.status")
        if self.payload_digest != digest_json(self.payload):
            raise WorkError("outbox.payload_digest")
        _integer(self.send_attempts, "outbox.send_attempts", maximum=32)
        _finite_seconds(self.not_before_wall_seconds, "outbox.not_before", zero=True)
        _reason(self.reason)

    @property
    def idempotency_key(self) -> str:
        """The same stable recipient correlation is used for every UNKNOWN retry."""
        return "nextgen:" + self.delivery_id

    def to_dict(self) -> JsonObject:
        return asdict(self)


__all__ = [
    "AttemptBudget", "AttemptLease", "AttemptRecord", "AttemptStatus", "ExecutionResult", "FileEffect",
    "JsonObject", "OutboxDelivery", "OwnerGrant", "Phase", "ProcessEvidence", "ProcessIdentity",
    "RetryPolicy", "ReviewTransmission", "ReviewVerdict", "RunLease", "RunStatus", "SCHEMA_VERSION", "StopSemantics",
    "TaskRecord", "TaskStatus", "TERMINAL_TASK_STATES", "WaitKind", "WorkError", "WorkIntent",
    "canonical_json", "digest_json", "load_json_object", "reject_budget_aliases", "validate_paths",
]
