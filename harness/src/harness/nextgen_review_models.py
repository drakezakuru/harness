"""Fail-closed data contracts for the NextGen builder/reviewer escalator.

No model response in this module grants an authorization.  A finding can request
repair or an owner decision; only :mod:`harness.review_pipeline` can combine
fresh reviewer opinions with trusted verification evidence.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

from .atomic_write import atomic_write_text, safe_open_read_bytes
from .stop import CancelToken

Status = Literal["accepted", "repair_required", "verification_required", "inconclusive", "blocked_owner", "rejected"]
OUTCOMES = frozenset({"accepted", "repair_required", "verification_required", "inconclusive", "blocked_owner", "rejected"})
SCHEMA = "nextgen.review.v1"
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,254}\Z")
# Byte bound for the complete persisted pipeline result; the narrowly scoped
# verification receipt is separately capped by review_pipeline at 1 MiB.
RESULT_MAX_BYTES = 32 * 1024 * 1024


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def safe_id(value: str, label: str = "id") -> str:
    if not isinstance(value, str) or not IDENTITY.fullmatch(value) or ".." in value or "/" in value or "\\" in value:
        raise ValueError(f"{label}:invalid")
    return value


class ReviewError(ValueError):
    """An invalid input, never a successful absence of evidence."""

    def __init__(self, code: str, *, status: Status = "inconclusive"):
        super().__init__(code)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Budget:
    """Wall-clock and model/work limits; tail budget is an upper bound only."""

    seconds: float = 30.0
    steps: int = 20
    cycles: int = 1

    def __post_init__(self) -> None:
        if type(self.seconds) not in (int, float) or not 0 < self.seconds <= 3600:
            raise ValueError("seconds:invalid")
        for name, value in (("steps", self.steps), ("cycles", self.cycles)):
            if type(value) is not int or not 1 <= value <= 100_000:
                raise ValueError(f"{name}:invalid")


@dataclass(frozen=True)
class BudgetObservation:
    allocated_seconds: float
    remaining_seconds: float
    allocated_cycles: int
    remaining_cycles: int
    steps_reported: int = 0
    remaining_steps: int = 0
    stop_reason: str = ""

    def __post_init__(self) -> None:
        if self.remaining_seconds < 0 or self.remaining_cycles < 0 or self.steps_reported < 0 or self.remaining_steps < 0:
            raise ValueError("budget:negative")


@dataclass(frozen=True)
class RouteIdentity:
    """Observed adapter route, separately from a model's untrusted prose."""

    provider_identity: str
    model_identity: str

    def __post_init__(self) -> None:
        for name, value in (("provider_identity", self.provider_identity), ("model_identity", self.model_identity)):
            if not isinstance(value, str) or not value.strip() or IDENTITY.fullmatch(value) is None:
                raise ReviewError("route_identity_invalid")

    def as_dict(self) -> dict[str, str]:
        return {"provider_identity": self.provider_identity, "model_identity": self.model_identity}

    @classmethod
    def parse(cls, value: Any) -> RouteIdentity:
        obj = mapping(value, {"provider_identity", "model_identity"}, "route_identity")
        return cls(**obj)


@dataclass(frozen=True)
class ReviewerProfile:
    """Configured identity, not evidence of an independent provider or thread."""

    profile_id: str
    view: Literal["technical", "client"]
    provider_identity: str
    model_identity: str
    credential_config_ref: str = ""
    fallback_routes: tuple[RouteIdentity, ...] = ()

    def __post_init__(self) -> None:
        safe_id(self.profile_id, "profile_id")
        if self.view not in ("technical", "client"):
            raise ValueError("view:invalid")
        for name, value in (("provider_identity", self.provider_identity), ("model_identity", self.model_identity)):
            if not isinstance(value, str) or not value.strip() or IDENTITY.fullmatch(value) is None:
                raise ValueError(f"{name}:invalid")
        if not isinstance(self.credential_config_ref, str):
            raise ValueError("credential_config_ref:invalid")
        if type(self.fallback_routes) is not tuple or any(type(item) is not RouteIdentity for item in self.fallback_routes):
            raise ReviewError("fallback_route_configuration_invalid")
        primary = RouteIdentity(self.provider_identity, self.model_identity)
        if len(set(self.fallback_routes)) != len(self.fallback_routes) or primary in self.fallback_routes:
            raise ReviewError("fallback_route_configuration_invalid")

    @property
    def routes(self) -> tuple[RouteIdentity, ...]:
        return (RouteIdentity(self.provider_identity, self.model_identity), *self.fallback_routes)

    def as_dict(self) -> dict[str, Any]:
        return {"profile_id": self.profile_id, "view": self.view, "provider_identity": self.provider_identity,
                "model_identity": self.model_identity, "credential_config_ref": self.credential_config_ref,
                "fallback_routes": [item.as_dict() for item in self.fallback_routes]}

    @classmethod
    def parse(cls, value: Any) -> ReviewerProfile:
        obj = mapping(value, {"profile_id", "view", "provider_identity", "model_identity", "credential_config_ref",
                              "fallback_routes"}, "reviewer_profile")
        if not isinstance(obj["fallback_routes"], list):
            raise ReviewError("fallback_route_configuration_invalid")
        return cls(obj["profile_id"], obj["view"], obj["provider_identity"], obj["model_identity"],
                   obj["credential_config_ref"], tuple(RouteIdentity.parse(item) for item in obj["fallback_routes"]))


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: Literal["info", "repair", "owner"]
    code: str
    evidence: tuple[str, ...] = ()
    repair_instruction: str = ""

    def __post_init__(self) -> None:
        if self.severity not in ("info", "repair", "owner"):
            raise ReviewError("finding_severity")
        if not isinstance(self.kind, str) or not self.kind.strip() or not isinstance(self.code, str) or not self.code.strip():
            raise ReviewError("finding_identity")
        if type(self.evidence) is not tuple or any(not isinstance(item, str) or not item.strip() for item in self.evidence):
            raise ReviewError("finding_evidence")
        if not isinstance(self.repair_instruction, str):
            raise ReviewError("finding_instruction")

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "evidence": list(self.evidence)}

    @classmethod
    def parse(cls, value: Any) -> Finding:
        obj = mapping(value, {"kind", "severity", "code", "evidence", "repair_instruction"}, "finding")
        refs = obj["evidence"]
        if not isinstance(refs, list):
            raise ReviewError("finding_evidence")
        return cls(kind=obj["kind"], severity=obj["severity"], code=obj["code"],
                   evidence=tuple(refs), repair_instruction=obj["repair_instruction"])


@dataclass(frozen=True)
class CheckObservation:
    check_id: str
    exit_code: int
    ok: bool
    status: str
    elapsed_s: float
    timed_out: bool = False
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.check_id, str) or not self.check_id.strip() or type(self.ok) is not bool:
            raise ReviewError("check_identity")
        if type(self.exit_code) is not int or self.status not in ("done", "timeout", "error", "skipped"):
            raise ReviewError("check_result")
        if type(self.timed_out) is not bool or not isinstance(self.elapsed_s, (int, float)) or self.elapsed_s < 0:
            raise ReviewError("check_execution")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def parse(cls, value: Any) -> CheckObservation:
        keys = {"check_id", "exit_code", "ok", "status", "elapsed_s", "timed_out", "detail"}
        return cls(**mapping(value, keys, "check"))


@dataclass(frozen=True)
class ReviewDecision:
    """A typed reviewer opinion; the pipeline still independently verifies its evidence."""

    schema: str
    review_id: str
    session_id: str
    parent_correlation_id: str
    candidate_sha: str
    input_sha256: str
    body_sha256: str
    tail_sha256: str
    view: Literal["technical", "client"]
    provider_identity: str
    model_identity: str
    fallback_identities: tuple[RouteIdentity, ...]
    verdict: Literal["pass", "fail", "needs-info"]
    whole_body_read: bool
    tail_read: bool
    checks_run: tuple[str, ...]
    checks: tuple[CheckObservation, ...]
    findings: tuple[Finding, ...]
    observed_at: float = 0.0

    def __post_init__(self) -> None:
        if self.schema != SCHEMA:
            raise ReviewError("decision_schema")
        for value in (self.review_id, self.session_id, self.parent_correlation_id):
            safe_id(value, "decision_identity")
        if SHA.fullmatch(self.candidate_sha) is None or SHA256.fullmatch(self.input_sha256) is None \
                or SHA256.fullmatch(self.body_sha256) is None or SHA256.fullmatch(self.tail_sha256) is None:
            raise ReviewError("decision_hash")
        if self.view not in ("technical", "client") or self.verdict not in ("pass", "fail", "needs-info") \
                or type(self.whole_body_read) is not bool or type(self.tail_read) is not bool:
            raise ReviewError("decision_view")
        if type(self.checks_run) is not tuple or type(self.checks) is not tuple or type(self.findings) is not tuple:
            raise ReviewError("decision_types")
        if type(self.observed_at) not in (float, int) or not math.isfinite(self.observed_at) \
                or self.observed_at <= 0:
            raise ReviewError("decision_timestamp_missing")
        if len(set(self.checks_run)) != len(self.checks_run) or {item.check_id for item in self.checks} != set(self.checks_run):
            raise ReviewError("decision_checks")
        if len({item.check_id for item in self.checks}) != len(self.checks):
            raise ReviewError("decision_checks")
        if type(self.fallback_identities) is not tuple or any(type(item) is not RouteIdentity for item in self.fallback_identities):
            raise ReviewError("decision_model_identity")
        if not self.provider_identity.strip() or not self.model_identity.strip():
            raise ReviewError("decision_model_identity")

    @property
    def rejected(self) -> bool:
        return self.verdict == "fail" or any(item.severity == "repair" for item in self.findings)

    @property
    def owner_required(self) -> bool:
        return any(item.severity == "owner" for item in self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {"schema": self.schema, "review_id": self.review_id, "session_id": self.session_id,
                "parent_correlation_id": self.parent_correlation_id, "candidate_sha": self.candidate_sha,
                "input_sha256": self.input_sha256, "body_sha256": self.body_sha256, "tail_sha256": self.tail_sha256,
                "view": self.view, "provider_identity": self.provider_identity, "model_identity": self.model_identity,
                "verdict": self.verdict,
                "fallback_identities": [item.as_dict() for item in self.fallback_identities], "whole_body_read": self.whole_body_read,
                "tail_read": self.tail_read, "checks_run": list(self.checks_run),
                "checks": [item.as_dict() for item in self.checks], "findings": [item.as_dict() for item in self.findings],
                "observed_at": self.observed_at}

    @classmethod
    def parse(cls, value: Any) -> ReviewDecision:
        keys = {"schema", "review_id", "session_id", "parent_correlation_id", "candidate_sha", "input_sha256",
                "body_sha256", "tail_sha256", "view", "provider_identity", "model_identity", "fallback_identities",
                "whole_body_read", "tail_read", "checks_run", "checks", "findings", "observed_at", "verdict"}
        obj = mapping(value, keys, "decision")
        for name in ("fallback_identities", "checks_run", "checks", "findings"):
            if not isinstance(obj[name], list):
                raise ReviewError("decision_types")
        return cls(schema=obj["schema"], review_id=obj["review_id"], session_id=obj["session_id"],
                   parent_correlation_id=obj["parent_correlation_id"], candidate_sha=obj["candidate_sha"],
                   input_sha256=obj["input_sha256"], body_sha256=obj["body_sha256"], tail_sha256=obj["tail_sha256"],
                   view=obj["view"], provider_identity=obj["provider_identity"], model_identity=obj["model_identity"],
                   fallback_identities=tuple(RouteIdentity.parse(item) for item in obj["fallback_identities"]), whole_body_read=obj["whole_body_read"],
                   tail_read=obj["tail_read"], checks_run=tuple(obj["checks_run"]), verdict=obj["verdict"],
                   checks=tuple(CheckObservation.parse(item) for item in obj["checks"]),
                   findings=tuple(Finding.parse(item) for item in obj["findings"]), observed_at=obj["observed_at"])


@dataclass(frozen=True)
class ReviewAttempt:
    candidate_sha: str
    input_sha256: str
    technical: ReviewDecision | None
    client: ReviewDecision | None
    body_sha256: str
    tail_sha256: str
    observed_checks: tuple[CheckObservation, ...]
    required_checks: tuple[str, ...]
    reasons: tuple[str, ...] = ()
    verification_receipt: str = ""
    verification_receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if SHA.fullmatch(self.candidate_sha) is None or SHA256.fullmatch(self.input_sha256) is None \
                or SHA256.fullmatch(self.body_sha256) is None or SHA256.fullmatch(self.tail_sha256) is None:
            raise ReviewError("attempt_hash")
        expected_input = hashlib.sha256((self.body_sha256 + ":" + self.tail_sha256).encode("ascii")).hexdigest()
        if self.input_sha256 != expected_input:
            raise ReviewError("attempt_input_binding")
        for view, decision in (("technical", self.technical), ("client", self.client)):
            if decision is None:
                continue
            if decision.view != view or decision.candidate_sha != self.candidate_sha \
                    or decision.input_sha256 != self.input_sha256 \
                    or decision.body_sha256 != self.body_sha256 or decision.tail_sha256 != self.tail_sha256 \
                    or not decision.whole_body_read \
                    or decision.tail_read != (self.tail_sha256 != hashlib.sha256(b"").hexdigest()):
                raise ReviewError("decision_artifact_binding")
            if decision.checks_run != self.required_checks:
                raise ReviewError("decision_checks")

    def as_dict(self) -> dict[str, Any]:
        return {"candidate_sha": self.candidate_sha, "input_sha256": self.input_sha256,
                "body_sha256": self.body_sha256, "tail_sha256": self.tail_sha256,
                "technical": None if self.technical is None else self.technical.as_dict(),
                "client": None if self.client is None else self.client.as_dict(),
                "observed_checks": [item.as_dict() for item in self.observed_checks],
                "required_checks": list(self.required_checks), "reasons": list(self.reasons),
                "verification_receipt": self.verification_receipt, "verification_receipt_sha256": self.verification_receipt_sha256}

    @classmethod
    def parse(cls, value: Any) -> ReviewAttempt:
        obj = mapping(value, {"candidate_sha", "input_sha256", "body_sha256", "tail_sha256", "technical", "client", "observed_checks", "required_checks", "reasons",
                              "verification_receipt", "verification_receipt_sha256"}, "attempt")
        if not isinstance(obj["required_checks"], list) or not isinstance(obj["observed_checks"], list):
            raise ReviewError("attempt_types")
        technical = None if obj["technical"] is None else ReviewDecision.parse(obj["technical"])
        client = None if obj["client"] is None else ReviewDecision.parse(obj["client"])
        return cls(candidate_sha=obj["candidate_sha"], input_sha256=obj["input_sha256"], body_sha256=obj["body_sha256"], tail_sha256=obj["tail_sha256"], technical=technical,
                   client=client, observed_checks=tuple(CheckObservation.parse(item) for item in obj["observed_checks"]),
                   required_checks=tuple(obj["required_checks"]), reasons=tuple(str(item) for item in obj["reasons"]),
                   verification_receipt=obj["verification_receipt"], verification_receipt_sha256=obj["verification_receipt_sha256"])


@dataclass(frozen=True)
class PipelineResult:
    request_id: str
    status: Status
    candidate_sha: str
    input_sha256: str
    reasons: tuple[str, ...]
    attempts: tuple[ReviewAttempt, ...] = ()
    artifact_ref: str = ""
    budget: BudgetObservation | None = None
    evidence: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.status not in OUTCOMES:
            raise ReviewError("outcome")
        if self.status == "accepted":
            if not self.attempts or not self.attempts[-1].technical or not self.attempts[-1].client:
                raise ReviewError("accepted_evidence_missing")
            final = self.attempts[-1]
            for expected_view, decision in (("technical", final.technical), ("client", final.client)):
                assert decision is not None
                if decision.rejected or decision.owner_required or decision.verdict != "pass" \
                        or decision.view != expected_view or decision.input_sha256 != self.input_sha256 \
                        or decision.candidate_sha != self.candidate_sha or not decision.whole_body_read:
                    raise ReviewError("accepted_decision_invalid")
                if set(decision.checks_run) != set(final.required_checks) \
                        or {item.check_id: item for item in decision.checks} != {
                            item.check_id: item for item in final.observed_checks}:
                    raise ReviewError("accepted_decision_verification_mismatch")
            if not self.artifact_ref or final.technical.session_id == final.client.session_id:
                raise ReviewError("accepted_session_or_artifact_missing")
            if not final.required_checks or set(final.required_checks) != {item.check_id for item in final.observed_checks} \
                    or any(not item.ok or item.timed_out for item in final.observed_checks):
                raise ReviewError("accepted_verification_missing")
            if not final.verification_receipt or SHA256.fullmatch(final.verification_receipt_sha256) is None:
                raise ReviewError("accepted_verification_receipt_missing")
            self.bind_artifact(self.evidence)

    def bind_artifact(self, artifact: Any) -> None:
        """One verifier for accepted construction, replay, and integration."""
        from .nextgen_review_artifact import ReviewArtifact
        if type(artifact) is not ReviewArtifact:
            raise ReviewError("accepted_reopened_artifact_required", status="rejected")
        view = artifact.validated_read()
        if self.status != "accepted" or not self.attempts:
            raise ReviewError("accepted_evidence_missing", status="rejected")
        if str(artifact.path) != self.artifact_ref or view.candidate.candidate_sha != self.candidate_sha \
                or view.input_sha256 != self.input_sha256:
            raise ReviewError("decision_artifact_binding", status="rejected")
        for attempt in self.attempts:
            if attempt.body_sha256 != view.body_sha256:
                raise ReviewError("decision_artifact_binding", status="rejected")
        final = self.attempts[-1]
        if (final.candidate_sha, final.input_sha256, final.tail_sha256) != (
                view.candidate.candidate_sha, view.input_sha256, view.tail_sha256):
            raise ReviewError("decision_artifact_binding", status="rejected")

    @property
    def mountable(self) -> bool:
        # Integrator must still revalidate the git object, hashes, owner and route.
        return self.status == "accepted" and bool(self.artifact_ref) and bool(self.input_sha256)

    def as_dict(self) -> dict[str, Any]:
        return {"format": "nextgen.pipeline-result.v1", "request_id": self.request_id, "status": self.status,
                "candidate_sha": self.candidate_sha, "input_sha256": self.input_sha256,
                "reasons": list(self.reasons), "attempts": [item.as_dict() for item in self.attempts],
                "artifact_ref": self.artifact_ref,
                "budget": None if self.budget is None else asdict(self.budget)}

    @classmethod
    def parse(cls, value: Any, *, artifact: Any = None) -> PipelineResult:
        obj = mapping(value, {"format", "request_id", "status", "candidate_sha", "input_sha256", "reasons",
                              "attempts", "artifact_ref", "budget"}, "pipeline_result")
        if obj["format"] != "nextgen.pipeline-result.v1" or not isinstance(obj["attempts"], list) \
                or not isinstance(obj["reasons"], list) or not isinstance(obj["artifact_ref"], str):
            raise ReviewError("result_format")
        return cls(request_id=obj["request_id"], status=obj["status"], candidate_sha=obj["candidate_sha"],
                   input_sha256=obj["input_sha256"], reasons=tuple(obj["reasons"]),
                   attempts=tuple(ReviewAttempt.parse(item) for item in obj["attempts"]),
                   artifact_ref=obj["artifact_ref"], budget=None if obj["budget"] is None else BudgetObservation(**obj["budget"]),
                   evidence=artifact)


def mapping(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys or any(not isinstance(key, str) for key in value):
        raise ReviewError(f"{label}_schema")
    return dict(value)


def persist_result(root: Path, result: PipelineResult) -> Path:
    """Atomic durable terminal result; no in-memory caller cancellation side effects."""
    path = root / f"{safe_id(result.request_id, 'request_id')}.json"
    atomic_write_text(path, canonical(result.as_dict()).decode("utf-8"), encoding="utf-8")
    return path


def read_result(path: Path, artifact: Any = None) -> PipelineResult:
    def reject_constant(_value: str) -> None:
        raise ReviewError("result_unreadable")

    try:
        # Bound raw bytes before strict UTF-8/JSON parsing and schema validation.
        raw, _digest, _info = safe_open_read_bytes(path.parent, path.name, max_bytes=RESULT_MAX_BYTES)
        return PipelineResult.parse(json.loads(raw.decode("utf-8", errors="strict"), parse_constant=reject_constant),
                                   artifact=artifact)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReviewError("result_unreadable") from exc
    except ReviewError:
        raise
    except Exception as exc:
        # A syntactically valid but malformed/replayed DTO is unreadable evidence,
        # never a transport error that escapes the durable typed outcome.
        raise ReviewError("result_unreadable") from exc


def new_session_id() -> str:
    return str(uuid.uuid4())


__all__ = ["Budget", "BudgetObservation", "CheckObservation", "Finding", "OUTCOMES", "PipelineResult", "ReviewAttempt",
           "ReviewDecision", "ReviewError", "ReviewerProfile", "RouteIdentity", "SCHEMA", "Status", "canonical", "mapping",
           "new_session_id", "persist_result", "read_result", "safe_id"]
