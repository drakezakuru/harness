"""Optional parent-owned composition of a detached builder and paired review.

The fixture model/routes are explicit local deterministic factories, not
providers. Child processes, git commits, immutable artifacts and verification
checks are real. No operation applies a detached commit to the parent tree.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import parse as parse_config
from .loop import CancelToken, Deps
from .model import ModelReply
from .nextgen_executor import ExecutorSpec, NextGenExecutor
from .nextgen_policy import RootBinding
from .nextgen_program_store import (
    CandidateProcessEvidence, CandidateRef, COMPOSITION_VERSION,
    ComponentEvidence, ComponentObservation, GenerationExecution, GenerationNonpass, GenerationReview,
    ProgramReview, read_composition_file,
)
from .nextgen_provider_runtime import (
    ProviderCallAdmission, ProviderCallAdmissionError, read_provider_call_admissions,
)
from .nextgen_review_artifact import ReviewArtifact
from .nextgen_review_models import (
    Budget, CheckObservation, ReviewerProfile, ReviewAttempt, ReviewDecision, ReviewError,
    RouteIdentity, canonical, read_result,
)
from .nextgen_work import AttemptLease, ProcessIdentity, ReviewVerdict, WorkError, digest_json
from .review_pipeline import (
    ReviewCall, ReviewPipeline, ReviewProcess, ReviewSpec, RouteReply,
    SessionReviewer, TrustedCheck, _read_process_receipt, _review_spec_binding,
)

FIXTURE_MODE = "local-deterministic-program-v1"
FIXTURE_ADAPTER = "sqwidix.nextgen_program_adapter:fixture_builder"
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z").fullmatch
_MODES = frozenset({"pass", "reject", "fallback", "secret", "timeout", "truncate", "unavailable"})


class NextGenProgramError(WorkError):
    """Unavailable or UNKNOWN evidence is never candidate success."""


def _private_directory(path: Path) -> Path:
    if not path.is_absolute() or path.is_symlink():
        raise NextGenProgramError("program:owner_state_required")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
        raise NextGenProgramError("program:private_state_required")
    return path.resolve(strict=True)


def _read_json(path: Path) -> tuple[dict[str, Any], bytes]:
    if not path.is_absolute() or path.is_symlink() or not path.is_file() \
            or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077 \
            or not 0 < path.stat().st_size <= 1024 * 1024:
        raise NextGenProgramError("program:private_result_required")
    raw = path.read_bytes()
    value = json.loads(raw.rstrip(b"\n"))
    if not isinstance(value, dict) or raw.rstrip(b"\n") != canonical(value):
        raise NextGenProgramError("program:result_not_canonical")
    return value, raw


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw.rstrip(b"\n")).hexdigest()


@dataclass(frozen=True)
class ParentResponseObservation:
    """A bounded raw result bound to the real child observed by this parent.

    These are in-memory observations, not durable proof supplied by a child.
    Final admission reopens the same files and requires these exact observations.
    """

    observation: ComponentObservation
    request_sha256: str
    whole_input_sha256: str
    process_receipt_sha256: str
    child_result_sha256: str
    decision_sha256: str

    def __post_init__(self):
        if type(self.observation) is not ComponentObservation or any(
                not isinstance(value, str) or len(value) != 64
                or any(char not in "0123456789abcdef" for char in value)
                for value in (self.request_sha256, self.whole_input_sha256,
                              self.process_receipt_sha256, self.child_result_sha256, self.decision_sha256)):
            raise NextGenProgramError("program:parent_observation_contract")


@dataclass(frozen=True)
class ParentReviewAdmission:
    """One-use trusted-parent channel; deliberately never serialized to disk."""

    _owner: Any = field(repr=False, compare=False)
    lease: AttemptLease
    candidate: CandidateRef
    correlation_id: str
    spec: dict[str, Any]
    result_sha256: str
    verification_sha256: str
    processes: tuple[ComponentEvidence, ...]
    responses: tuple[ParentResponseObservation, ...]
    provider_calls: tuple[ProviderCallAdmission, ...] = ()

    def __post_init__(self):
        if type(self.lease) is not AttemptLease or type(self.candidate) is not CandidateRef \
                or type(self.processes) is not tuple or type(self.responses) is not tuple \
                or len(self.responses) != 2 or any(type(item) is not ParentResponseObservation for item in self.responses) \
                or {item.observation.component for item in self.responses} != {"technical", "client"} \
                or self.correlation_id != self.spec.get("parent_correlation_id") \
                or type(self.provider_calls) is not tuple:
            raise NextGenProgramError("program:parent_admission_contract")
        provider = getattr(self._owner, "provider", None)
        if provider is None:
            if self.provider_calls:
                raise NextGenProgramError("program:parent_admission_contract")
        else:
            if len(self.provider_calls) != 3 \
                    or any(type(item) is not ProviderCallAdmission for item in self.provider_calls) \
                    or {item.role for item in self.provider_calls} != {"builder", "technical", "client"}:
                raise NextGenProgramError("program:parent_admission_contract")
            for item in self.provider_calls:
                if item.role == "builder":
                    if item.request_id != "gen-" + self.lease.attempt_id:
                        raise NextGenProgramError("program:parent_admission_contract")
                elif item.request_id != self.spec.get("request_id") \
                        or item.session_id not in {process.observation.request_id for process in self.processes
                                                  if process.observation.component == item.role}:
                    raise NextGenProgramError("program:parent_admission_contract")
        for value in (self.result_sha256, self.verification_sha256):
            if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
                raise NextGenProgramError("program:parent_admission_contract")
        for response in self.responses:
            if response.observation.correlation_id != self.correlation_id \
                    or response.observation.generation_id != self.candidate.generation_id:
                raise NextGenProgramError("program:parent_response_lineage")



def _read_bounded_verification(spec: ReviewSpec, attempt: ReviewAttempt, view):
    """The frozen verifier's checks, with its unsafe path read closed at this boundary."""
    from .verification import compute_allowlist_sha256
    try:
        digest = attempt.verification_receipt_sha256
        if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise NextGenProgramError("program:verification_path_required")
        # Only this derived path is read. The absolute DTO string is a claim to
        # compare, never a filesystem location trusted by the parent.
        expected = spec.state_root / spec.request_id / "verification" / (digest + ".json")
        if attempt.verification_receipt != str(expected):
            raise NextGenProgramError("program:verification_path_required")
        raw, actual, _info = read_composition_file(spec.state_root / spec.request_id,
                                                   Path("verification") / expected.name)
        if actual != digest:
            raise NextGenProgramError("program:verification_receipt_mismatch")
        proof = json.loads(raw)
        required = tuple(item.check_id for item in spec.required_checks)
        allowlist = {item.check_id: list(item.argv) for item in spec.required_checks}
        if raw != canonical(proof) or not isinstance(proof, dict) \
                or proof.get("format") != "nextgen.verification-evidence.v1" \
                or proof.get("request_id") != spec.request_id \
                or proof.get("candidate_sha") != view.candidate.candidate_sha \
                or proof.get("input_sha256") != view.input_sha256 \
                or proof.get("review_spec") != _review_spec_binding(spec) \
                or proof.get("allowlist") != allowlist \
                or proof.get("policy_sha256") != compute_allowlist_sha256({key: tuple(value) for key, value in allowlist.items()}) \
                or proof.get("tool") != "VerificationRunner.run" or attempt.required_checks != required \
                or len(attempt.observed_checks) != len(required) \
                or [CheckObservation.parse(item) for item in proof["checks"]] != list(attempt.observed_checks):
            raise NextGenProgramError("program:verification_receipt_mismatch")
        ReviewPipeline._verify_evidence_outcomes(proof, attempt.observed_checks)
        if not proof["outcomes"]:
            raise NextGenProgramError("program:missing_verification_evidence")
        return proof
    except NextGenProgramError:
        raise
    except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
        raise NextGenProgramError("program:verification_receipt_unreadable") from exc



def _read_parent_response(spec: ReviewSpec, view, observation: ComponentObservation, expected=None):
    """Read request->response bytes only beneath the derived private review root."""
    role = observation.component
    if role not in {"technical", "client"} or observation.request_id != getattr(expected, "session_id", observation.request_id):
        raise NextGenProgramError("program:parent_response_session")
    root = spec.state_root / spec.request_id
    relative = Path("processes") / observation.request_id
    try:
        request_bytes, request_sha, _ = read_composition_file(root, relative / "request.json")
        whole_bytes, whole_sha, _ = read_composition_file(root, relative / "whole-input.json")
        response_bytes, response_sha, _ = read_composition_file(root, relative / "child-result.json")
        receipt_bytes, receipt_sha, _ = read_composition_file(root, relative / "process-receipt.json")
        request, whole, response, receipt = map(json.loads, (request_bytes, whole_bytes, response_bytes, receipt_bytes))
        if expected is not None and type(expected) not in (ReviewDecision, ParentResponseObservation):
            raise NextGenProgramError("program:parent_response_expectation")
        _process_path, reopened_sha = _read_process_receipt(root / relative, view, kind="review",
            session_id=observation.request_id, require_result=True)
        if receipt.get("termination", {}).get("pid") != observation.identity.pid \
                or receipt_sha != reopened_sha or not isinstance(request, dict) \
                or request.get("format") != "nextgen.review-child.v1" or request.get("kind") != "review" \
                or request.get("whole_input") != whole or not isinstance(whole, dict) \
                or request_bytes != canonical(request) or whole_bytes != canonical(whole) \
                or receipt_bytes != canonical(receipt) \
                or json.loads(whole.get("input", "")).get("view") != role \
                or response_bytes != canonical(response) \
                or set(response) != {"format", "value"} or response.get("format") != "nextgen.review-child-return.v1" \
                or set(response["value"]) != {"format", "decision"} \
                or response["value"].get("format") != "nextgen.review-child-result.v1":
            raise NextGenProgramError("program:parent_response_receipt")
        decision = ReviewDecision.parse(response["value"]["decision"])
        profile = spec.technical if role == "technical" else spec.client
        route = RouteIdentity(decision.provider_identity, decision.model_identity)
        if (expected is not None and type(expected) is ReviewDecision and decision != expected) \
                or response["value"]["decision"] != decision.as_dict() \
                or decision.view != role or decision.session_id != observation.request_id \
                or decision.review_id != observation.request_id + "-decision" \
                or decision.parent_correlation_id != spec.parent_correlation_id \
                or decision.parent_correlation_id != observation.correlation_id \
                or decision.candidate_sha != view.candidate.candidate_sha \
                or decision.input_sha256 != view.input_sha256 or decision.body_sha256 != view.body_sha256 \
                or decision.tail_sha256 != view.tail_sha256 or not decision.whole_body_read \
                or decision.tail_read != (view.tail is not None) or decision.rejected \
                or decision.checks_run != tuple(item.check_id for item in spec.required_checks) \
                or (route != RouteIdentity(profile.provider_identity, profile.model_identity)
                    and route not in profile.fallback_routes):
            raise NextGenProgramError("program:parent_response_verdict")
        response_observation = ParentResponseObservation(
            observation, request_sha, whole_sha, receipt_sha, response_sha,
            _sha(canonical(decision.as_dict())))
        if type(expected) is ParentResponseObservation and response_observation != expected:
            raise NextGenProgramError("program:parent_response_mismatch")
        return response_observation
    except NextGenProgramError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, WorkError) as exc:
        raise NextGenProgramError("program:parent_response_unreadable") from exc


class _FixtureModel:
    """Scripted ordinary model replies; deliberately no network/provider access."""

    def __init__(self, steps: int, *, target: str, content: str):
        self._remaining, self._target, self._content = steps, target, content

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        if self._remaining <= 0:
            raise NextGenProgramError("program:fixture_steps_exhausted")
        self._remaining -= 1
        reply = ({"action": "write", "params": {"path": self._target, "content": self._content}}
                 if self._remaining else
                 {"action": "finish", "params": {"summary": "local fixture candidate",
                                                 "limitations": "deterministic fixture only"}})
        return ModelReply(json.dumps(reply))


def fixture_builder(spec: ExecutorSpec, candidate: Path, state: Path) -> tuple[Any, Deps]:
    """A real ``run_task`` child with a configured, scripted local model."""
    fixture, _ = _read_json(Path(spec.config_ref))
    target, content = fixture.get("target"), fixture.get("content")
    if fixture.get("format") != "nextgen.program-fixture.v1" or not isinstance(target, str) \
            or not isinstance(content, str) or not target or Path(target).is_absolute() \
            or any(part in {"", ".", ".."} for part in Path(target).parts) \
            or target.startswith(".git/") or len(content.encode()) > 65536:
        raise NextGenProgramError("program:fixture_input_invalid")
    config = parse_config({"workspace": {"root": str(candidate)}, "instructions": {"enabled": False},
        "model": {"model": "_FixtureModel"},
        "session": {"dir": str(state / "sessions")}, "git": {"auto_commit": "per_task"},
        "limits": {"steps": 2}})
    return config, Deps(model=_FixtureModel(2, target=target, content=content),
                        approval_mode="ultra", out=lambda _line: None)


class FixtureReviewerGateway:
    """Local sessions and configured fallback *identities*, not independent vendors."""

    def __init__(self, modes: Mapping[str, str] | None = None):
        self.modes = dict(modes or {})

    def available(self, profile: ReviewerProfile) -> bool:
        return self.modes.get(profile.view) != "unavailable"

    def complete(self, profile: ReviewerProfile, messages: list[dict[str, str]], *,
                 remaining_seconds: float) -> RouteReply:
        mode = self.modes.get(profile.view, "pass")
        if mode == "timeout" or remaining_seconds <= 0:
            raise TimeoutError("local fixture workflow deadline")
        if mode == "truncate":
            return RouteReply(ModelReply("{broken", finish_reason="length"),
                              profile.provider_identity, profile.model_identity)
        try:
            source = json.loads(messages[1]["content"])["review_input"]
        except (IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise NextGenProgramError("program:fixture_review_input") from exc
        findings = []
        if mode == "reject":
            findings.append({"finding_id": "fixture-defect", "severity": "high", "title": "Fixture defect",
                "reason": "candidate fixture differs", "evidence": "candidate:owned-fixture",
                "suggested_fix": "create a new candidate with the requested content"})
        primary = RouteIdentity(profile.provider_identity, profile.model_identity)
        fallback = profile.fallback_routes[0] if mode == "fallback" and profile.fallback_routes else primary
        raw = {"schema": "nextgen.review.v1", "schema_version": 1, "read_only": True,
           "candidate_sha": source["candidate_sha"], "input_sha256": source["input_sha256"],
           "body_sha256": source["body_sha256"], "tail_sha256": source["tail_sha256"],
           "whole_body_read": True, "tail_read": source["tail"] is not None,
           "checks_run": list(source["required_checks"]), "view": source["view"],
           "verdict": "fail" if mode == "reject" else "pass", "findings": findings,
           "summary": "sk-" + "Aa0" * 10 if mode == "secret" else "local deterministic review"}
        return RouteReply(ModelReply(json.dumps(raw)), fallback.provider_identity, fallback.model_identity,
                          (fallback,) if fallback != primary else ())


class _FreshReviewers:
    """A distinct ``ReviewerSession`` inside each child for every decision."""

    def __init__(self, gateway):
        self.gateway = gateway

    def __call__(self, call: ReviewCall):
        bind = getattr(self.gateway, "bind_review_call", None)
        if bind is not None:
            bind(call)
        return SessionReviewer(self.gateway)(call)


class _ObservedChild:
    """Transparent Popen facade; all wait/poll edges update parent evidence."""

    def __init__(self, owner, process, record):
        self.owner, self.process, self.record = owner, process, record

    def __getattr__(self, name):
        return getattr(self.process, name)

    @property
    def returncode(self):
        return self.process.returncode

    def poll(self):
        self.owner._cancel_active_executor()
        code = self.process.poll()
        self.owner.waited(self.record, code)
        return code

    def wait(self, *args, **kwargs):
        self.owner._cancel_active_executor()
        code = self.process.wait(*args, **kwargs)
        self.owner.waited(self.record, self.process.returncode)
        return code

    def communicate(self, *args, **kwargs):
        self.owner._cancel_active_executor()
        output = self.process.communicate(*args, **kwargs)
        self.owner.waited(self.record, self.process.returncode)
        return output


# Candidate ``ReviewSpec.profiles`` already binds its exact technical/client
# tuple. Preserve that verifier without modifying the frozen candidate bytes.


class _ParentReviewPipeline(ReviewPipeline):
    """Keep every immutable receipt read inside its derived private root."""

    def _read_verification_proof(self, attempt, view, spec):
        return _read_bounded_verification(spec, attempt, view)


class _DurableCancel(CancelToken):
    """A real token that mirrors the parent's read-only durable stop state."""

    def __init__(self, adapter):
        super().__init__()
        self.adapter = adapter

    @property
    def is_set(self):
        stopped = self.adapter.cancel.is_set
        if not stopped and self.adapter.parent is not None:
            stopped = self.adapter.parent.store.introspect()["control_action"] == "stop"
        if stopped and not super().is_set:
            self.request("interrupt", reason="parent_stop")
        return super().is_set


def _fixture_review_profiles():
    """Identities are compiled fixture configuration, never review DTO authority."""
    return (
        ReviewerProfile("local-technical", "technical", "local.fixture", "fixture.technical",
                        fallback_routes=(RouteIdentity("local.fixture-fallback", "fixture.technical-fallback"),)),
        ReviewerProfile("local-client", "client", "local.fixture", "fixture.client",
                        fallback_routes=(RouteIdentity("local.fixture-fallback", "fixture.fallback"),)),
    )


def fixture_composition_spec(intent, request_id: str, correlation_id: str,
                             state_root: Path, *, budget=None) -> ReviewSpec:
    """Derive every gate input from accepted intent, not a returned receipt.

    The fixture check actually reads the requested file in the detached commit.
    A candidate cannot substitute a no-op or a different executable by editing
    ``required_checks`` in a review result. Caller-provided check argv is not
    an implicit authority path.
    """
    from .nextgen_work import WorkIntent
    if type(intent) is not WorkIntent or not intent.fixture:
        raise NextGenProgramError("program:fixture_check_intent")
    selected = json.loads(intent.selected_input_json)
    if not isinstance(selected, dict) or set(selected) != {"target", "content"}:
        raise NextGenProgramError("program:fixture_check_intent")
    target, content = selected["target"], selected["content"]
    if target not in intent.owned_paths or not isinstance(target, str) \
            or not isinstance(content, str) or len(content.encode()) > 65536:
        raise NextGenProgramError("program:fixture_check_intent")
    script = "import sys;from pathlib import Path;assert Path(sys.argv[1]).read_text()==sys.argv[2]"
    check = TrustedCheck("fixture-content", (sys.executable, "-I", "-c", script, target, content), 5.0)
    if budget is None:
        budget = Budget(seconds=5.0, steps=2)
    return ReviewSpec(request_id, correlation_id, state_root,
                      *_fixture_review_profiles(), (check,), budget)


class NextGenProgramAdapter:
    """Malformed, unavailable, stale or cancel paths stay non-pass/handoff-blocked."""

    def __init__(self, binding: RootBinding, *, state_root=None, seconds=30.0,
                 builder=fixture_builder, gateway_factory=FixtureReviewerGateway,
                 gateway_modes=None, checks=None, cancel=None, provider=None,
                 pair_reviews=False):
        # ``checks`` is retained only as an explicitly rejected legacy argument.
        # No caller-provided command can establish fixture acceptance.
        provider_builder = None
        if provider is not None:
            from .nextgen_provider_runtime import ProviderComposition, configured_provider_builder
            provider_builder = configured_provider_builder
            if type(provider) is not ProviderComposition or binding.fixture or gateway_modes:
                raise NextGenProgramError("program:provider_adapter_configuration")
        if checks is not None:
            raise NextGenProgramError("program:trusted_checks_derived_from_intent")
        if type(binding) is not RootBinding or type(seconds) not in (float, int) \
                or not 0 < seconds <= 300 or not callable(gateway_factory) \
                or provider is None and builder is not fixture_builder \
                or provider is not None and builder is not provider_builder \
                or type(pair_reviews) is not bool:
            raise NextGenProgramError("program:adapter_configuration")
        self.binding, self.seconds = binding, float(seconds)
        self.state = _private_directory(Path(state_root).resolve(strict=False) if state_root is not None
                                       else binding.path.parent / ".nextgen-program")
        if self.state.is_relative_to(binding.path):
            raise NextGenProgramError("program:state_inside_source")
        self.builder, self.gateway_factory = builder, gateway_factory
        self.provider = provider
        self.pair_reviews = pair_reviews
        self.gateway_modes = dict(gateway_modes or {})
        if set(self.gateway_modes) - {"technical", "client"} \
                or set(self.gateway_modes.values()) - _MODES:
            raise NextGenProgramError("program:fixture_modes")
        self.checks = ()
        self.cancel = cancel or CancelToken()
        self._durable_cancel = _DurableCancel(self)
        self.parent = self.lease = self.records = None
        self.registry = []
        self._active_executor = None
        self._admissions = {}
        # Reap through the frozen executor, never through a second child owner.
        # Its cleanup calls the observed wrapper recursively, hence the guard.
        self._cancellation_guard = threading.local()

    def _cancel_active_executor(self):
        active = self._active_executor
        if active is None or getattr(self._cancellation_guard, "active", False) \
                or not self._durable_cancel.is_set:
            return
        executor, spec = active
        self._cancellation_guard.active = True
        try:
            reaped = executor.cancel(spec.request_id, spec.owner_id)
        finally:
            self._cancellation_guard.active = False
        if reaped:
            # This is the executor's own typed cancellation path. It persists
            # its real non-pass result; no successful candidate is synthesized.
            raise ReviewError("cancelled", status="cancelled")

    def _bind(self, parent, lease, correlation: str, base: str, candidate=None):
        self.binding.verify()
        if self.binding != parent.binding:
            raise NextGenProgramError("program:parent_binding_mismatch")
        parent.store.checkpoint(lease)
        task = parent.store.task(lease.task_id)
        if candidate is None:
            if task.intent.parent_base_sha != base:
                raise NextGenProgramError("program:stale_or_unpinned_request")
            intent_digest = task.intent.intent_digest
        else:
            if type(candidate) is not CandidateRef \
                    or candidate != parent.store.generation_candidate(lease) \
                    or candidate.intent_digest != task.intent.intent_digest \
                    or candidate.parent_base_sha != base:
                raise NextGenProgramError("program:stale_or_unpinned_request")
            intent_digest = candidate.intent_digest
        if (task.run_id, task.run_epoch, task.active_attempt_id) \
                != (lease.run_id, lease.run_epoch, lease.attempt_id):
            raise NextGenProgramError("program:stale_or_unpinned_request")
        if self.state != parent.store.directory.resolve(strict=True) / "composition":
            raise NextGenProgramError("program:state_binding_mismatch")
        self.parent, self.lease, self.correlation, self.parent_base_sha = parent, lease, correlation, base
        self.records = parent.store.program()
        identity_lease = candidate.candidate_attempt_lease(1) if candidate is not None else lease
        self.generation_id = digest_json({"run_id": identity_lease.run_id, "run_epoch": identity_lease.run_epoch,
            "attempt_id": identity_lease.attempt_id, "lease_epoch": identity_lease.epoch,
            "task_id": identity_lease.task_id, "intent_digest": intent_digest, "parent_base_sha": base})
        self.registry = []
        self._interrupt_recorded = False
        self._terminal_kinds = set()
        self._terminal_nonpass_recorded = False
        self._admissions.clear()

        current = next(item for item in parent.store.attempts(lease.task_id)
                       if item.attempt_id == lease.attempt_id)
        # One bound is shared by generation and paired review; no refill.
        elapsed = max(0.0, time.time() - current.started_wall_seconds)
        seconds = min(self.seconds, task.intent.budget.seconds - elapsed)
        if seconds <= 0:
            raise NextGenProgramError("program:deadline_exhausted")
        self.deadline = time.monotonic() + seconds
        self.allocation = Budget(seconds=seconds, steps=task.intent.budget.steps, cycles=1)

    def _remaining_steps(self, *, correlation_id=None):
        """Account for every earlier debit; exclude only this invocation's debit."""
        if correlation_id is None:
            return self.allocation.steps
        execution = self.parent.store._generation_execution(self.lease)
        result = self.parent.store._reopen_generation(execution)[1]
        used = self.parent.store._composition_step_usage(
            self.lease, execution, result, expected_correlation=correlation_id,
            exclude_current_reservation=True)
        return self.allocation.steps - used

    def _budget(self, *, correlation_id=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise NextGenProgramError("program:deadline_exhausted")
        remaining = self._remaining_steps(correlation_id=correlation_id)
        if remaining < 1 or correlation_id is not None and remaining < 2:
            raise NextGenProgramError("program:step_budget_exhausted")
        return Budget(seconds=left, steps=remaining, cycles=self.allocation.cycles)

    def _spawn(self, component, *args, **kwargs):
        command = args[0]
        if kwargs.get("start_new_session") is not True or not command or len(canonical(list(command))) > 65536:
            raise NextGenProgramError("program:unowned_process_group")
        if component == "review":
            request, _raw = _read_json(Path(command[-1]))
            rendered = request.get("whole_input", {}).get("input")
            try:
                source = json.loads(rendered) if isinstance(rendered, str) else None
            except json.JSONDecodeError as exc:
                raise NextGenProgramError("program:review_process_role") from exc
            view = source.get("view") if isinstance(source, dict) else None
            if request.get("format") != "nextgen.review-child.v1" or request.get("kind") != "review" \
                    or view not in {"technical", "client"} \
                    or any(source.get(key) != getattr(self.candidate, key) for key in (
                        "candidate_sha", "input_sha256", "body_sha256", "tail_sha256")):
                raise NextGenProgramError("program:review_process_role")
            component = view
        process = identity = None
        try:
            process = subprocess.Popen(*args, **kwargs)
            identity = self.parent.processes.child(process)
            session_id = Path(command[-1]).parent.name
            if component not in {"builder", "technical", "client", "repair-builder"} \
                    or not _ID(session_id) or (component == "builder" and not session_id.startswith("gen-")) \
                    or (component in {"technical", "client"} and session_id.startswith(("gen-", "repair-"))):
                raise NextGenProgramError("program:process_session")
            record = ComponentObservation(COMPOSITION_VERSION, self.generation_id, component,
                session_id, self.correlation, identity, identity.pid, hashlib.sha256(canonical(list(command))).hexdigest(),
                time.time(), time.monotonic())
            if any(item["record"].request_id == session_id for item in self.registry):
                raise NextGenProgramError("program:review_session_reused")
            self.parent.store.record_component_process(self.lease, identity,
                                                       component=component, correlation_id=self.correlation)
            self.records.append(self.lease, "process", record)
            self.registry.append({"record": record, "process": process, "exit": None, "evidence": None})
            return _ObservedChild(self, process, record)
        except Exception as exc:
            if process is not None:
                try:
                    self._close_process(identity, process, record=locals().get("record")) if identity is not None \
                        else self._stop_unregistered(process)
                except Exception as cleanup_error:
                    raise NextGenProgramError("program:process_cleanup_unknown") from cleanup_error
            raise NextGenProgramError("program:process_registration_failed") from exc

    @staticmethod
    def _stop_unregistered(process):
        """Own a child even when identity persistence itself fails."""
        try:
            if process.poll() is None:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.wait(timeout=1)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NextGenProgramError("program:unregistered_process_unknown") from exc

    def waited(self, record, code):
        for item in self.registry:
            if item["record"] == record and item["exit"] is None and code is not None:
                item.update(exit=code, ended=time.time(), ended_monotonic=time.monotonic())

    def _append_terminated(self, kind, record, process):
        """Append only exact, already-stopped builder failure bookkeeping.

        The ordinary lifecycle uses its strict fence. This scoped fence is
        used only after an exhausted *task wall* verdict (or its exact durable
        budget-blocked state), never for stale run/attempt/owner/policy
        failures. It cannot create work or a candidate.
        """
        from .nextgen_program_store import ComponentEvidence
        if type(process) is not ComponentEvidence \
                or process.observation.component != "builder" \
                or process.observation.request_id != "gen-" + self.lease.attempt_id \
                or process.observation.correlation_id != self.correlation \
                or process.observation.generation_id != self.generation_id \
                or not process.evidence.waiter_observed_exit \
                or not process.evidence.group_reaped \
                or process.evidence.identity != process.observation.identity \
                or process.evidence.argv_sha256 != process.observation.argv_sha256 \
                or process.evidence.started_wall_seconds != process.observation.started_wall_seconds \
                or process.evidence.started_monotonic != process.observation.started_monotonic:
            raise NextGenProgramError("program:terminal_stop_unconfirmed")
        if kind == "process":
            expected = {"observation": process.observation.to_dict(), "evidence": process.evidence.to_dict()}
            if record != expected:
                raise NextGenProgramError("program:terminal_record_payload")
        elif kind == "nonpass" and type(record) is GenerationNonpass:
            if record.processes != (process,):
                raise NextGenProgramError("program:terminal_record_payload")
        else:
            raise NextGenProgramError("program:terminal_record_type")
        if kind in self._terminal_kinds or len(self._terminal_kinds) >= 2:
            raise NextGenProgramError("program:terminal_record_duplicate")

        def fence(lease):
            if lease != self.lease:
                raise NextGenProgramError("program:terminal_record_lineage")
            history = self.records.records(lease)
            if any(item["kind"] == "candidate" for item in history):
                raise NextGenProgramError("program:terminal_candidate_conflict")
            exits = [item["record"] for item in history
                     if item["kind"] == "process" and "evidence" in item["record"]]
            nonpasses = [item["record"] for item in history if item["kind"] == "nonpass"]
            if nonpasses or kind == "process" and exits \
                    or kind == "nonpass" and exits != [process.to_dict()]:
                raise NextGenProgramError("program:terminal_record_order")
            # This repeats all non-time lineage/ownership checks. Only the
            # already-recorded matching builder and exact stop proof are in
            # scope; new/progress, review and candidate fences stay unchanged.
            self.parent.store._checkpoint_terminal_process(lease, process)

        digest = self.records.append(self.lease, kind, record, fence=fence)
        self._terminal_kinds.add(kind)
        if kind == "nonpass":
            self._terminal_nonpass_recorded = True
        return digest

    def _close_process(self, identity, process, *, record=None):
        handle = next((item for item in self.registry if item["record"].identity == identity), None)
        if handle is None and record is not None:
            handle = {"record": record, "process": process, "exit": process.poll(), "evidence": None}
        if handle is None:
            return False
        clean = self.parent.processes.cleanup({"owner": None, "workers": [identity]}, timeout_seconds=1.0)
        try:
            code = process.poll()
            if code is None:
                process.wait(timeout=1)
                code = process.wait(timeout=0)
            self.waited(handle["record"], code)
        except (OSError, subprocess.SubprocessError):
            code = None
        if handle.get("evidence") is None:
            handle["evidence"] = CandidateProcessEvidence(identity,
                handle["record"].argv_sha256,
                handle["record"].started_wall_seconds, handle.get("ended", time.time()),
                handle["record"].started_monotonic, handle.get("ended_monotonic", time.monotonic()),
                -1 if code is None else code, code is not None, clean, self.parent_base_sha)
            if record is not None:
                self.registry.append(handle)
            try:
                payload = {"observation": handle["record"].to_dict(), "evidence": handle["evidence"].to_dict()}
                component = ComponentEvidence(handle["record"], handle["evidence"])
                self.records.append(self.lease, "process", payload)
            except WorkError as exc:
                if str(exc) != "attempt:budget_exhausted":
                    return False
                try:
                    self._append_terminated("process", payload, component)
                except WorkError:
                    return False
        return clean

    def _processes(self):
        for item in tuple(self.registry):
            if item["evidence"] is None:
                if self._close_process(item["record"].identity, item["process"]) is False:
                    raise NextGenProgramError("program:process_disposition_unknown")
        return tuple(ComponentEvidence(item["record"], item["evidence"]) for item in self.registry)

    def interrupt(self):
        """Bounded cancellation uses only identities already durably registered."""
        result = True
        for item in tuple(self.registry):
            result = self._close_process(item["record"].identity, item["process"]) and result
        if self.parent is not None and self.lease is not None and not self._interrupt_recorded:
            if self._terminal_nonpass_recorded:
                # The exact exit and non-pass are already durable. Repeating
                # parent cleanup must not append another terminal outcome.
                self._interrupt_recorded = True
                return result
            try:
                self.records.append(self.lease, "interrupted", {"cleanup": "confirmed" if result else "unknown"})
                self._interrupt_recorded = True
            except (WorkError, OSError):
                result = False
        return result

    def _spec(self, request, *, parent_sha=None, repair=False):
        intent = request.task.intent
        parent_sha = intent.parent_base_sha if parent_sha is None else parent_sha
        if not _ID("gen-" + request.lease.attempt_id):
            raise NextGenProgramError("program:request_id")
        _private_directory(self.state / "work")
        # Frozen ``NextGenExecutor.run`` creates only the request directory with
        # mode 0700; missing *parents* would otherwise inherit the caller umask.
        # Establish this owned parent before invoking it, never repair unknown
        # group/world-accessible evidence with a blanket chmod.
        _private_directory(self.state / "executor")
        request_id = "gen-" + request.lease.attempt_id
        state = self.state / "executor" / request_id
        if state.exists() or state.is_symlink():
            raise NextGenProgramError("program:executor_state_preexisting")
        runtime_adapter = FIXTURE_ADAPTER
        expected_model = "_FixtureModel"
        if self.provider is not None:
            from .nextgen_provider_runtime import PROVIDER_BUILDER_ADAPTER
            runtime_adapter = PROVIDER_BUILDER_ADAPTER
            expected_model = self.provider.primary.model
        return ExecutorSpec(request_id, "program-composition", str(self.binding.path),
            parent_sha, intent.title, str(self.state / "work"),
            str(state), self._budget(),
            runtime_adapter=runtime_adapter,
            config_ref=str(self.state / "inputs" / ("gen-" + request.lease.attempt_id + ".json")),
            expected_model_identity=expected_model,
            provider_call_entitlement=None if self.provider is None else self.provider.call_entitlement("builder"))

    def composition_spec(self, intent, request_id: str, correlation_id: str,
                         state_root: Path, *, budget=None) -> ReviewSpec:
        """Reconstruct trusted checks/routes for this adapter's admission only."""
        if self.provider is None:
            return fixture_composition_spec(intent, request_id, correlation_id, state_root, budget=budget)
        self.provider.validate_intent(self.binding, intent)
        if budget is None:
            budget = Budget(seconds=min(5.0, self.seconds), steps=2, cycles=1)
        return self.provider.review_spec(request_id, correlation_id, state_root, budget)

    def generate(self, parent, claim):
        # This deterministic composition builder performs a write/finish pair;
        # both fresh reviewers together need another pair. Refuse before a
        # child or fixture artifact can consume a fundamentally short budget.
        if claim.task.intent.budget.steps < 4:
            raise NextGenProgramError("program:step_budget_exhausted")
        self._bind(parent, claim.lease, "generation:" + claim.lease.attempt_id,
                   claim.task.intent.parent_base_sha)
        selected = json.loads(claim.task.intent.selected_input_json)
        if not isinstance(selected, dict) or set(selected) != {"target", "content"}:
            raise NextGenProgramError("program:fixture_input_not_owned")
        target, content = selected.get("target"), selected.get("content")
        if target not in claim.task.intent.owned_paths \
                or not isinstance(target, str) or not isinstance(content, str) or len(content.encode()) > 65536:
            raise NextGenProgramError("program:fixture_input_not_owned")
        if self.provider is not None:
            self.provider.validate_intent(self.binding, claim.task.intent)
        spec = self._spec(claim)
        directory = _private_directory(self.state / "inputs")
        payload = ({"format": "nextgen.program-fixture.v1", "target": target, "content": content}
                   if self.provider is None else self.provider.executor_payload())
        fd = os.open(directory / (spec.request_id + ".json"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(canonical(payload).decode() + "\n")
        if self.provider is not None:
            target_payload = {"format": "nextgen.provider-target.v1", "target": target,
                              "config_sha256": hashlib.sha256(canonical(payload)).hexdigest()}
            fd = os.open(directory / (spec.request_id + ".json.target"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(canonical(target_payload).decode() + "\n")
            fd = os.open(directory / (spec.request_id + ".json.review"), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(canonical(self.provider.reviewer_payload()).decode() + "\n")
        executor = NextGenExecutor(spawn=lambda *a, **kw: self._spawn("builder", *a, **kw),
                                   cancel_check=lambda: self._durable_cancel.is_set)
        self._active_executor = (executor, spec)
        try:
            built = executor.run(spec)
        finally:
            self._active_executor = None
        self._candidate_sha = built.candidate_sha if built.status == "candidate_ready" else None
        evidence = self._processes()
        raw = {"format": "nextgen.execution-result.v1", **built.as_dict()}
        if built.status != "candidate_ready":
            if built.execution_result_path:
                result_path = Path(built.execution_result_path)
                persisted, raw_bytes = _read_json(result_path)
                if raw != persisted or built.artifact_path or built.candidate_sha:
                    raise NextGenProgramError("program:nonpass_result_mismatch")
                reference = {"result_path": str(result_path.resolve()), "result_sha256": _sha(raw_bytes)}
            else:
                # The frozen Phase3 executor intentionally does not persist the
                # rejected-before-start DTO. Preserve that fact, not a fake path.
                if built.artifact_path or built.candidate_sha or built.diagnostic_path:
                    raise NextGenProgramError("program:nonpass_start_result_mismatch")
                reference = {}
            status = "cancelled" if self._durable_cancel.is_set and built.reason in {"cancelled_before_start", "cancelled"} \
                else "rejected" if built.status == "rejected" else "unknown"
            reason = re.sub(r"[^a-z0-9_.-]+", ".", built.reason.lower()).strip(".")[:160] or "builder_nonpass"
            nonpass = GenerationNonpass(self.generation_id, status, reason, evidence, **reference)
            if "process" in self._terminal_kinds:
                # The first exhausted append has already produced the exact
                # budget-blocked parent state. Do not invoke its ordinary fence
                # again just to turn that known state into a different error.
                if len(evidence) != 1:
                    raise NextGenProgramError("program:terminal_stop_unconfirmed")
                self._append_terminated("nonpass", nonpass, evidence[0])
            else:
                try:
                    self.records.append(self.lease, "nonpass", nonpass)
                except WorkError as exc:
                    if str(exc) != "attempt:budget_exhausted":
                        raise
                    if len(evidence) != 1:
                        raise NextGenProgramError("program:terminal_stop_unconfirmed") from exc
                    self._append_terminated("nonpass", nonpass, evidence[0])
            return nonpass
        path = Path(built.execution_result_path)
        raw_bytes = path.read_bytes()
        if raw != _read_json(path)[0]:
            raise NextGenProgramError("program:generation_result_mismatch")
        artifact = ReviewArtifact(Path(built.artifact_path))
        view = artifact.validated_read()
        expected_provider = (_FixtureModel.__module__ + ":_FixtureModel") if self.provider is None \
            else self.provider.builder_provider_identity
        expected_model = "_FixtureModel" if self.provider is None else self.provider.primary.model
        if view.candidate.candidate_sha != built.candidate_sha \
                or view.candidate.parent_sha != self.parent_base_sha \
                or built.builder_model_identity != expected_model \
                or built.builder_provider_identity != expected_provider:
            raise NextGenProgramError("program:artifact_or_route_mismatch")
        if self.provider is not None:
            from .nextgen_review_artifact import _git
            changed_raw = _git(Path(view.candidate.candidate_path), "diff", "--name-only", "-z",
                               self.parent_base_sha, built.candidate_sha, "--")
            changed = sorted(item.decode("utf-8") for item in changed_raw.split(b"\0") if item)
            if changed != [self.provider.target]:
                raise NextGenProgramError("program:provider_candidate_scope")
        ref = CandidateRef.create(self.lease, claim.task.intent.intent_digest,
            self.parent_base_sha, candidate_sha=built.candidate_sha,
            artifact_path=str(artifact.path), artifact_sha256=_sha(artifact.path.read_bytes()),
            input_sha256=view.input_sha256, body_sha256=view.body_sha256,
            tail_sha256=view.tail_sha256)
        # Process observation predates immutable candidate capture, so its SHA
        # remains the observed parent base. CandidateRef binds the captured
        # descendant separately; never falsify a child-time observation.
        result = GenerationExecution(ref, evidence, hashlib.sha256(canonical(raw)).hexdigest(), str(path.resolve()))
        outcome = parent.store.observe_generation(self.lease, result)
        if type(outcome) is GenerationNonpass:
            if len(outcome.processes) != 1:
                raise NextGenProgramError("program:terminal_stop_unconfirmed")
            # The store has already committed the exact budget-blocked parent
            # in its own non-raising transaction. Append only the terminal
            # sidecar non-pass after that block; never admit the sealed result.
            self._append_terminated("nonpass", outcome, outcome.processes[0])
            return outcome
        if outcome is not None:
            raise NextGenProgramError("program:unexpected_generation_outcome")
        return result

    def review(self, parent, claim, candidate, *, correlation_id):
        expected = digest_json({"attempt": claim.lease.attempt_id, "run": claim.lease.run_id,
            "epoch": claim.lease.epoch, "task": claim.lease.task_id})
        if not isinstance(correlation_id, str) or correlation_id != expected:
            raise NextGenProgramError("program:review_correlation")
        self._bind(parent, claim.lease, correlation_id, candidate.parent_base_sha, candidate=candidate)
        history = self.records.records(self.lease, fence=parent.store.checkpoint)
        for item in history:
            if item["kind"] != "process" or "evidence" not in item["record"]:
                continue
            observation = ComponentObservation.from_dict(item["record"]["observation"])
            if observation.component in {"technical", "client"} \
                    and observation.correlation_id == correlation_id:
                raise NextGenProgramError("program:review_replay")
        self.candidate = candidate
        artifact = ReviewArtifact(Path(candidate.artifact_path))
        view = artifact.validated_read()
        if _sha(artifact.path.read_bytes()) != candidate.artifact_sha256 \
                or view.candidate.candidate_sha != candidate.candidate_sha \
                or view.candidate.parent_sha != candidate.parent_base_sha \
                or (view.input_sha256, view.body_sha256, view.tail_sha256) != (
                    candidate.input_sha256, candidate.body_sha256, candidate.tail_sha256):
            raise NextGenProgramError("program:review_artifact_binding")
        spec = self.composition_spec(claim.task.intent,
            "review-" + claim.lease.attempt_id + "-" + uuid.uuid4().hex,
            correlation_id, self.state / "review", budget=self._budget(correlation_id=correlation_id))
        gateway_input = self.gateway_modes
        if self.provider is not None:
            gateway_input = {"runtime_config_ref": str(self.state / "inputs" / (
                "gen-" + claim.lease.attempt_id + ".json.review"))}
        pipeline = _ParentReviewPipeline(_FreshReviewers(self.gateway_factory(gateway_input)),
            process=ReviewProcess(spawn=lambda *a, **kw: self._spawn("review", *a, **kw)),
            cancel=self._durable_cancel)
        result_path = pipeline._result_path(spec)
        if os.path.lexists(result_path):
            # Fresh generation/review cannot inherit an old accepted result.
            raise NextGenProgramError("program:review_replay")
        # The frozen review pipeline creates only the leaf process/session
        # directories with mode 0700. Establish each owned missing parent so
        # its ``parents=True`` calls cannot inherit a permissive caller umask.
        # Existing unsafe evidence still fails closed rather than being chmodded.
        _private_directory(spec.state_root)
        _private_directory(spec.state_root / spec.request_id)
        _private_directory(spec.state_root / spec.request_id / "processes")
        if self.pair_reviews:
            # Only the already-bound accepted lifecycle method is eligible.
            returned = pipeline.review(spec, artifact, pair_executor=pipeline._review_pair)
        else:
            returned = pipeline.review(spec, artifact)
        parsed, _ = _read_json(result_path)
        if parsed != returned.as_dict() \
                or returned.request_id != spec.request_id \
                or returned.status == "accepted" and (
                    returned.candidate_sha != candidate.candidate_sha
                    or returned.input_sha256 != candidate.input_sha256) \
                or returned.budget is None \
                or returned.budget.allocated_seconds != spec.budget.seconds \
                or returned.budget.steps_reported > spec.budget.steps \
                or returned.status == "accepted" and (
                    len(returned.attempts) != 1 or returned.budget.steps_reported != 2
                    or any(not check.ok or check.timed_out for check in returned.attempts[0].observed_checks)):
            raise NextGenProgramError("program:review_result_mismatch")
        for attempt in returned.attempts:
            if attempt.candidate_sha != candidate.candidate_sha or attempt.input_sha256 != candidate.input_sha256 \
                    or attempt.body_sha256 != candidate.body_sha256 or attempt.tail_sha256 != candidate.tail_sha256:
                raise NextGenProgramError("program:review_candidate_binding")
            sessions = set()
            for decision in (attempt.technical, attempt.client):
                if decision is None:
                    continue
                if decision.parent_correlation_id != correlation_id or decision.session_id in sessions:
                    raise NextGenProgramError("program:review_session_binding")
                sessions.add(decision.session_id)
            if returned.status == "accepted" and (
                    attempt.technical is None or attempt.client is None
                    or attempt.technical.session_id == attempt.client.session_id):
                raise NextGenProgramError("program:review_session_binding")
        process_evidence = self._processes()
        saved = self.records.records(self.lease, fence=parent.store.checkpoint)
        candidates = [GenerationExecution.from_dict(item["record"])
                      for item in saved if item["kind"] == "candidate"]
        if len(candidates) != 1 or candidates[0].candidate != candidate:
            raise NextGenProgramError("program:generation_lineage")
        generation = candidates[0]
        combined = GenerationExecution(candidate, generation.processes + process_evidence,
                                       generation.result_sha256, generation.result_path)
        status = {"accepted": "accepted", "rejected": "repair_required", "repair_required": "repair_required",
                  "verification_required": "verification_required", "blocked_owner": "inconclusive",
                  "inconclusive": "inconclusive", "cancelled": "cancelled"}.get(returned.status)
        if status is None:
            raise NextGenProgramError("program:review_status")
        final = returned.attempts[-1] if returned.attempts else None
        technical = final.technical.session_id if final is not None and final.technical is not None else "unobserved"
        client = final.client.session_id if final is not None and final.client is not None else "unobserved"
        diagnostic_reason = "/".join(returned.reasons)[:160] or returned.status
        reason = re.sub(r"[^a-z0-9_.-]+", ".", diagnostic_reason.lower()).strip(".")[:160] or returned.status
        review = GenerationReview(candidate, candidate.candidate_sha, status, reason,
                                  _sha(result_path.read_bytes()), technical, client,
                                  candidate.artifact_sha256, _review_spec_binding(spec), str(result_path.resolve()))
        tail_witness = digest_json({"candidate": candidate.candidate_sha,
            "input_sha256": candidate.input_sha256, "body_sha256": candidate.body_sha256,
            "tail_sha256": candidate.tail_sha256})
        verdict = ReviewVerdict(status, candidate.candidate_digest, "paired-fresh-sessions",
            "two-local-fixture-sessions" if self.provider is None else "paired-configured-provider-routes",
            "sha256:" + candidate.input_sha256, tail_witness, reason=reason)
        response_observations = ()
        admission = None
        if status == "accepted":
            valid_processes = tuple(item for item in process_evidence
                                    if item.observation.component in {"technical", "client"})
            if len(valid_processes) != 2 or {item.observation.component for item in valid_processes} != {"technical", "client"} \
                    or len({item.observation.request_id for item in valid_processes}) != 2 \
                    or any(not item.evidence.waiter_observed_exit or not item.evidence.group_reaped
                           or item.evidence.exit_code != 0 for item in valid_processes):
                raise NextGenProgramError("program:parent_response_process")
            pairs = []
            for role in ("technical", "client"):
                component = next(item for item in valid_processes if item.observation.component == role)
                decision = getattr(final, role)
                if component.observation.request_id != decision.session_id:
                    raise NextGenProgramError("program:parent_response_session")
                pairs.append(_read_parent_response(spec, view, component.observation, decision))
            response_observations = tuple(pairs)
            proof = _read_bounded_verification(spec, final, view)
            if proof["request_id"] != spec.request_id:
                raise NextGenProgramError("program:parent_response_verification")
            admission = ParentReviewAdmission(self, claim.lease, candidate, correlation_id,
                _review_spec_binding(spec), _sha(result_path.read_bytes()),
                final.verification_receipt_sha256, valid_processes, response_observations,
                provider_calls=self._provider_admissions(
                    attempt_id=claim.lease.attempt_id, candidate=candidate, spec=spec,
                    review_sessions={"technical": final.technical.session_id, "client": final.client.session_id},
                    processes=combined.processes,
                ))
            self._admissions[spec.request_id] = admission
        return ProgramReview(review, verdict, combined, admission)

    def _provider_admissions(self, *, attempt_id, candidate, spec, review_sessions, processes):
        if self.provider is None:
            return ()
        try:
            return read_provider_call_admissions(
                self.state, self.provider, attempt_id=attempt_id, candidate=candidate, spec=spec,
                review_sessions=review_sessions, processes=processes,
            )
        except ProviderCallAdmissionError as exc:
            raise NextGenProgramError("program:provider_call_admission") from exc

    def admission(self, observed):
        """Return only the capability issued by this exact in-memory invocation."""
        from .nextgen_program_store import ProgramReview
        if type(observed) is not ProgramReview or observed.review.verdict != "accepted":
            raise NextGenProgramError("program:parent_admission_required")
        token = observed.admission
        if type(token) is not ParentReviewAdmission or token._owner is not self \
                or self._admissions.get(token.spec.get("request_id")) is not token:
            raise NextGenProgramError("program:parent_admission_required")
        current = self._provider_admissions(
            attempt_id=token.lease.attempt_id, candidate=observed.review.candidate,
            spec=observed.review.pipeline_spec(self.state / "review"),
            review_sessions={"technical": observed.review.technical_session_id,
                             "client": observed.review.client_session_id},
            processes=observed.execution.processes,
        )
        if current != token.provider_calls:
            raise NextGenProgramError("program:provider_call_admission")
        return token

    def consume_admission(self, token, observed):
        """One-use commit hook, called after the store's closing stop fence."""
        try:
            if self.admission(observed) is not token:
                raise NextGenProgramError("program:parent_admission_required")
        except NextGenProgramError as exc:
            if str(exc) != "program:provider_call_admission":
                raise
            # The inner SQLite wrapper converts an untyped WorkError to a
            # terminal store error. Preserve the ordinary review-nonpass path
            # for this specific, already-audited provider usage rejection.
            from .nextgen_store import StoreError
            raise StoreError("program:provider_call_admission") from exc
        del self._admissions[token.spec["request_id"]]
