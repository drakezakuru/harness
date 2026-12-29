"""Trusted provider routes for the bounded NextGen detached composition.

Only normal ``Config``/``HttpModel``/``FallbackModel`` construction is used.
Offline mode is restricted to literal loopback HTTP endpoints; neither this
module nor its gateway performs catalog, readiness, or other speculative calls.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import sys
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .atomic_write import atomic_write_text, safe_open_read_bytes
from .config import Config, ConfigError, ModelConfig, load, parse, read_secret_file
from .model import (
    FallbackModel, HttpModel, ModelDeadline, ModelError, ModelUnavailable,
    ProviderCallBudget, ProviderCallEntitlement, ProviderCallLimit, validate_provider_call_receipt,
)
from .nextgen_program_store import CandidateRef, ComponentEvidence, read_composition_file
from .nextgen_review_artifact import assert_reviewable_text
from .nextgen_review_models import Budget, ReviewError, ReviewerProfile, RouteIdentity, canonical
from .nextgen_work import WorkIntent, WorkError, canonical_json, load_json_object, validate_paths
from .port import ToolError
from .review_pipeline import ReviewCall, ReviewSpec, RouteReply, TrustedCheck

PROVIDER_BUILDER_ADAPTER = "sqwidix.nextgen_provider_runtime:configured_provider_builder"
PROVIDER_ACTION = "provider.detached_build"
PROVIDER_TOOL = "provider.openai-compatible"
PROVIDER_IDENTITY = "openai-compatible"
CONFIG_FORMAT = "nextgen.provider-composition.v1"
TARGET_EDIT_FORMAT = "nextgen.provider-target-edit.v1"
PROVIDER_TARGET_EDIT_GOAL_PREFIX = "Bounded target edit nextgen.provider-target-edit.v1; source_sha256="
ACK_FORMAT = "nextgen.provider-live-ack.v1"
DECISION_REF_OFFLINE_PREFIX = "offline:loopback-mock:"
DECISION_REF_LIVE_PREFIX = "owner:one-time-live:"
ACK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z").fullmatch
DEFAULT_HARNESS_CONFIG = "/home/ubuntu/.config/sqwidix/harness.toml"
DEFAULT_PROVIDER_CALL_ENTITLEMENTS = (
    ProviderCallEntitlement("builder", 2),
    ProviderCallEntitlement("technical", 1),
    ProviderCallEntitlement("client", 1),
)


class ProviderConfigError(ValueError):
    """Stable, non-secret trusted-configuration failures."""


def require_decision_ref(value: Any) -> str:
    """Accept only exact bounded offline or owner-live decision references."""
    if not isinstance(value, str):
        raise ProviderConfigError("provider:decision_ref")
    if value.startswith(DECISION_REF_OFFLINE_PREFIX):
        suffix = value[len(DECISION_REF_OFFLINE_PREFIX):]
    elif value.startswith(DECISION_REF_LIVE_PREFIX):
        suffix = value[len(DECISION_REF_LIVE_PREFIX):]
    else:
        raise ProviderConfigError("provider:decision_ref")
    if ACK_ID_RE(suffix) is None:
        raise ProviderConfigError("provider:decision_ref")
    return value


def _read_private_bytes(path: str | Path, *, max_bytes: int = 2_000_000) -> tuple[Path, bytes]:
    reference = Path(path)
    try:
        if not reference.is_absolute() or reference.resolve(strict=True) != reference:
            raise ProviderConfigError("provider:config_path")
        before = reference.lstat()
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode) \
                or before.st_uid != os.getuid() or before.st_nlink != 1 \
                or stat.S_IMODE(before.st_mode) & 0o077 or not 0 < before.st_size <= max_bytes:
            raise ProviderConfigError("provider:private_config_required")
        descriptor = os.open(reference, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise ProviderConfigError("provider:config_changed")
            chunks = []
            remaining = max_bytes + 1
            while remaining:
                chunk = os.read(descriptor, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            after = reference.lstat()
            if len(raw) > max_bytes or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                    before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
                raise ProviderConfigError("provider:config_changed")
            return reference, raw
        finally:
            os.close(descriptor)
    except ProviderConfigError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ProviderConfigError("provider:config_unreadable") from exc


def read_private_json(path: str | Path) -> tuple[dict[str, Any], bytes, Path]:
    """Read strict, canonical, privately owned provider configuration bytes."""
    from .nextgen_work import load_json_object

    reference, raw = _read_private_bytes(path)
    try:
        assert_reviewable_text(raw.decode("utf-8"))
        value = load_json_object(raw)
        if raw.rstrip(b"\n") != canonical(value):
            raise ProviderConfigError("provider:canonical_config_required")
        return value, raw, reference
    except ProviderConfigError:
        raise
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ProviderConfigError("provider:config_invalid") from exc


def _finite(value: Any, label: str, *, minimum: float = 0.001, maximum: float = 300.0) -> float:
    if type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value) \
            or not minimum <= value <= maximum:
        raise ProviderConfigError("provider:" + label)
    return float(value)


def _url(value: Any, *, offline: bool) -> str:
    if not isinstance(value, str) or not value or any(char in value for char in "\r\n\x00"):
        raise ProviderConfigError("provider:route_url")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        _port = parsed.port
    except ValueError as exc:
        raise ProviderConfigError("provider:route_url") from exc
    if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None \
            or parsed.password is not None or parsed.query or parsed.fragment:
        raise ProviderConfigError("provider:route_url")
    if offline and (parsed.scheme != "http" or host not in {"127.0.0.1", "::1"}):
        raise ProviderConfigError("provider:offline_loopback_required")
    return value.rstrip("/")


def _check_secret_reference(reference: str) -> None:
    """Prove an owned, private, regular key file before normal secret loading."""
    path = Path(reference)
    try:
        if not path.is_absolute() or path.resolve(strict=True) != path:
            raise ProviderConfigError("provider:secret_file_path")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode) \
                or before.st_uid != os.getuid() or before.st_nlink != 1 \
                or stat.S_IMODE(before.st_mode) != 0o600 or not 0 < before.st_size <= 65536:
            raise ProviderConfigError("provider:private_secret_file_required")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise ProviderConfigError("provider:secret_file_changed")
        finally:
            os.close(descriptor)
    except ProviderConfigError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise ProviderConfigError("provider:secret_file_unreadable") from exc


@dataclass(frozen=True)
class ProviderRoute:
    base_url: str
    model: str
    key_file: str
    timeout: float
    input_usd_per_mtok: float = 0.0
    output_usd_per_mtok: float = 0.0
    offline: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "base_url", _url(self.base_url, offline=self.offline))
        if not isinstance(self.model, str) or not self.model.strip() or len(self.model) > 254 \
                or any(ord(char) < 33 or ord(char) > 126 for char in self.model):
            raise ProviderConfigError("provider:model_identity")
        if not isinstance(self.key_file, str) or not self.key_file or not Path(self.key_file).is_absolute() \
                or self.key_file.startswith(("env:", "!")) or any(char in self.key_file for char in "\r\n\x00"):
            raise ProviderConfigError("provider:secret_file_reference_required")
        if Path(self.key_file).resolve(strict=False) != Path(self.key_file):
            raise ProviderConfigError("provider:secret_file_path")
        _finite(self.timeout, "route_timeout")
        for value in (self.input_usd_per_mtok, self.output_usd_per_mtok):
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ProviderConfigError("provider:route_price")
        if type(self.offline) is not bool:
            raise ProviderConfigError("provider:offline_type")

    @classmethod
    def from_config(cls, value: ModelConfig, *, offline: bool) -> ProviderRoute:
        if value.stream or value.vision:
            raise ProviderConfigError("provider:route_feature_not_bounded")
        if not isinstance(value.key_file, str) or not value.key_file:
            raise ProviderConfigError("provider:secret_file_reference_required")
        if value.timeout is None:
            raise ProviderConfigError("provider:route_timeout")
        return cls(value.base_url, value.model, value.key_file, value.timeout,
                   value.input_usd_per_mtok, value.output_usd_per_mtok, offline)

    def as_dict(self) -> dict[str, Any]:
        return {"base_url": self.base_url, "model": self.model, "key_file": self.key_file,
                "timeout": self.timeout, "input_usd_per_mtok": self.input_usd_per_mtok,
                "output_usd_per_mtok": self.output_usd_per_mtok,
                # No response budget can silently refill or remove caller seconds.
                "retry_max": 0, "retry_base_s": 0.01, "empty_retries": 0,
                "stream": False, "vision": False}

    def model_config(self) -> ModelConfig:
        return ModelConfig(**self.as_dict())

    def identity(self) -> RouteIdentity:
        return RouteIdentity(PROVIDER_IDENTITY, self.model)


def load_provider_routes(path: str | Path, *, offline: bool) -> tuple[ProviderRoute, ProviderRoute | None]:
    """Load only the two supported routes from trusted normal Harness config."""
    _read_private_bytes(path)
    try:
        cfg = load(path)
    except (ConfigError, OSError, ValueError) as exc:
        raise ProviderConfigError("provider:harness_config_invalid") from exc
    if cfg.mini_model is not None or cfg.architect_model is not None or cfg.editor_model is not None \
            or cfg.model_profiles or cfg.notify is not None:
        raise ProviderConfigError("provider:extra_routes_disabled")
    primary = ProviderRoute.from_config(cfg.model, offline=offline)
    fallback = ProviderRoute.from_config(cfg.fallback_model, offline=offline) \
        if cfg.fallback_model is not None else None
    if fallback is not None and fallback.identity() == primary.identity():
        raise ProviderConfigError("provider:fallback_distinct_model_required")
    return primary, fallback


@dataclass(frozen=True)
class ProviderTargetEdit:
    """Explicit numeric and source-byte binding for one targeted edit."""

    format: str
    source_sha256: str
    steps: int
    cycles: int
    builder_calls: int
    technical_calls: int
    client_calls: int

    def __post_init__(self) -> None:
        if self.format != TARGET_EDIT_FORMAT \
                or not isinstance(self.source_sha256, str) \
                or re.fullmatch(r"[0-9a-f]{64}", self.source_sha256) is None:
            raise ProviderConfigError("provider:target_edit_binding")
        expected = (5, 1, 3, 1, 1)
        actual = (self.steps, self.cycles, self.builder_calls, self.technical_calls, self.client_calls)
        if any(type(value) is not int for value in actual) or actual != expected:
            raise ProviderConfigError("provider:target_edit_budget")

    @classmethod
    def from_dict(cls, value: Any) -> ProviderTargetEdit:
        if not isinstance(value, dict) or set(value) != {
                "format", "source_sha256", "steps", "cycles", "builder_calls",
                "technical_calls", "client_calls"}:
            raise ProviderConfigError("provider:target_edit_schema")
        try:
            return cls(**value)
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ProviderConfigError):
                raise
            raise ProviderConfigError("provider:target_edit_schema") from exc


@dataclass(frozen=True)
class ProviderComposition:
    """Typed trusted parent configuration; never deserialized from candidate intake."""

    source_repository: str
    branch: str
    base_sha: str
    base_tree: str
    program_id: str
    task_id: str
    target: str
    content: str
    seconds: float
    decision_ref: str
    config_digest: str
    primary: ProviderRoute
    fallback: ProviderRoute | None = None
    call_entitlements: tuple[ProviderCallEntitlement, ...] | None = None
    target_edit: ProviderTargetEdit | None = None

    def __post_init__(self) -> None:
        source = Path(self.source_repository)
        if not source.is_absolute() or source.resolve(strict=False) != source:
            raise ProviderConfigError("provider:source_path")
        for name, value in (("branch", self.branch), ("program_id", self.program_id), ("task_id", self.task_id)):
            if not isinstance(value, str) or not value or len(value) > 300 or any(ord(char) < 32 for char in value):
                raise ProviderConfigError("provider:" + name)
        require_decision_ref(self.decision_ref)
        for name, value, size in (("base_sha", self.base_sha, 40), ("base_tree", self.base_tree, 40),
                                  ("config_digest", self.config_digest.removeprefix("sha256:"), 64)):
            if not isinstance(value, str) or len(value) != size or any(char not in "0123456789abcdef" for char in value):
                raise ProviderConfigError("provider:" + name)
        validate_paths((self.target,))
        if not isinstance(self.content, str) or not self.content or len(self.content.encode("utf-8")) > 1024:
            raise ProviderConfigError("provider:content")
        assert_reviewable_text(self.content)
        _finite(self.seconds, "seconds")
        if type(self.primary) is not ProviderRoute or self.fallback is not None \
                and type(self.fallback) is not ProviderRoute:
            raise ProviderConfigError("provider:routes")
        if self.primary.offline != self.offline or self.fallback is not None \
                and self.fallback.offline != self.offline:
            raise ProviderConfigError("provider:route_mode")
        if self.fallback is not None and self.fallback.identity() == self.primary.identity():
            raise ProviderConfigError("provider:fallback_distinct_model_required")
        if not self.offline and self.fallback is not None:
            # This trusted construction fence precedes acknowledgement handling,
            # model construction and every credential/secret resolver.
            raise ProviderConfigError("provider:live_fallback_not_bounded")
        if self.target_edit is not None and type(self.target_edit) is not ProviderTargetEdit:
            raise ProviderConfigError("provider:target_edit_binding")
        if self.call_entitlements is None:
            object.__setattr__(self, "call_entitlements", DEFAULT_PROVIDER_CALL_ENTITLEMENTS
                               if self.target_edit is None else (
                                   ProviderCallEntitlement("builder", 3),
                                   ProviderCallEntitlement("technical", 1),
                                   ProviderCallEntitlement("client", 1),
                               ))
        if type(self.call_entitlements) is not tuple \
                or tuple(item.role if type(item) is ProviderCallEntitlement else "" for item in self.call_entitlements) \
                != ("builder", "technical", "client"):
            raise ProviderConfigError("provider:call_entitlements")
        if self.target_edit is not None:
            if tuple(item.limit for item in self.call_entitlements) != (3, 1, 1):
                raise ProviderConfigError("provider:target_edit_budget")
        elif self.call_entitlements[0].limit > 2 \
                or any(item.limit > 1 for item in self.call_entitlements[1:]) \
                or sum(item.limit for item in self.call_entitlements) > 4:
            raise ProviderConfigError("provider:call_entitlements")

    def call_entitlement(self, role: str) -> ProviderCallEntitlement:
        return next(item for item in self.call_entitlements if item.role == role)

    @property
    def offline(self) -> bool:
        return self.decision_ref.startswith(DECISION_REF_OFFLINE_PREFIX)

    @property
    def builder_provider_identity(self) -> str:
        # Builder fallback is deliberately disabled in this bounded phase.
        return PROVIDER_IDENTITY

    @property
    def route_digest(self) -> str:
        routes = {"primary": self.primary.as_dict(), "fallback": None if self.fallback is None else self.fallback.as_dict()}
        return hashlib.sha256(canonical(routes)).hexdigest()

    @property
    def budget(self) -> Budget:
        if self.target_edit is not None:
            return Budget(seconds=self.seconds, steps=self.target_edit.steps, cycles=self.target_edit.cycles)
        return Budget(seconds=self.seconds, steps=4, cycles=1)

    def validate_source_target(self, source: Path) -> None:
        if self.target_edit is not None:
            _read_parent_target(source, self.base_sha, self.target,
                                expected_sha256=self.target_edit.source_sha256)

    def target_edit_goal(self) -> str:
        if self.target_edit is None:
            raise ProviderConfigError("provider:target_edit_binding")
        return (
            PROVIDER_TARGET_EDIT_GOAL_PREFIX + self.target_edit.source_sha256
            + "; Read only " + self.target
            + " first, then replace only that same existing UTF-8 target with the exact content below and return finish. "
            + "Do not read or write any other path or call shell. Exact content JSON: "
            + json.dumps(self.content, ensure_ascii=True)
        )

    def selected_input(self) -> dict[str, str]:
        return {"target": self.target, "content": self.content}

    def validate_intent(self, binding, intent: WorkIntent) -> None:
        if binding.fixture or intent.fixture or intent.program_id != self.program_id \
                or intent.task_id != self.task_id or intent.branch != self.branch \
                or intent.parent_base_sha != self.base_sha or intent.grant.decision_ref != self.decision_ref \
                or intent.owned_paths != (self.target,) or intent.evidence_paths != (self.target,) \
                or intent.budget.steps != self.budget.steps or intent.budget.cycles != self.budget.cycles \
                or intent.budget.seconds != self.seconds or intent.retry.max_attempts != 1:
            raise ProviderConfigError("provider:intent_binding")
        try:
            selected = json.loads(intent.selected_input_json)
        except (ValueError, TypeError) as exc:
            raise ProviderConfigError("provider:intent_input") from exc
        if selected != self.selected_input() or canonical_json(selected) != intent.selected_input_json:
            raise ProviderConfigError("provider:intent_input")

    def assert_credentials(self) -> None:
        """Resolve-only validation; returned secret values are immediately discarded."""
        refs = {self.primary.key_file}
        if self.fallback is not None:
            refs.add(self.fallback.key_file)
        try:
            for reference in sorted(refs):
                _check_secret_reference(reference)
                read_secret_file(reference, required_key="SQWIDIX_API_KEY")
        except (ConfigError, OSError, UnicodeError, ValueError) as exc:
            raise ProviderConfigError("provider:credentials_unavailable") from exc

    def executor_payload(self) -> dict[str, Any]:
        # Builder primary is the only configured builder route. This avoids
        # claiming an observed builder fallback that the executor cannot prove.
        model = self.primary.as_dict()
        return {
            "model": model,
            "instructions": {"enabled": False},
            "workspace": {"root": "."},
            "session": {"dir": "sessions", "checkpoint_every": 1},
            "git": {"auto_commit": "per_task", "message": "auto", "trailer": False},
            "limits": {"steps": 3 if self.target_edit is not None else 2,
                       "seconds": self.seconds, "cycles": 1},
            "network": {"mode": "deny", "allowed_hosts": []},
            "skills": {"enabled": False},
            "heartbeat": {"interval_s": "off"},
        }

    def reviewer_payload(self) -> dict[str, Any]:
        value = self.executor_payload()
        if self.fallback is not None:
            value["model"]["fallback"] = self.fallback.as_dict()
        return value

    def profiles(self) -> tuple[ReviewerProfile, ReviewerProfile]:
        fallbacks = () if self.fallback is None else (self.fallback.identity(),)
        return (
            ReviewerProfile("provider-technical", "technical", PROVIDER_IDENTITY,
                            self.primary.model, fallback_routes=fallbacks),
            ReviewerProfile("provider-client", "client", PROVIDER_IDENTITY,
                            self.primary.model, fallback_routes=fallbacks),
        )

    def review_spec(self, request_id: str, correlation_id: str,
                    state_root: Path, budget: Budget) -> ReviewSpec:
        script = "import sys;from pathlib import Path;assert Path(sys.argv[1]).read_text()==sys.argv[2]"
        check = TrustedCheck("provider-content",
                             (sys.executable, "-I", "-B", "-c", script, self.target, self.content),
                             min(5.0, budget.seconds))
        return ReviewSpec(request_id, correlation_id, state_root,
                          *self.profiles(), (check,), budget)

    def reviewer_gateway(self, runtime_config_ref: str) -> ProviderReviewerGateway:
        payload = self.reviewer_payload()
        return ProviderReviewerGateway(
            self.primary, self.fallback,
            runtime_config_ref=runtime_config_ref,
            runtime_config_sha256=hashlib.sha256(canonical(payload)).hexdigest(),
            call_entitlements=self.call_entitlements[1:],
        )


PROVIDER_CALL_LINEAGE_FORMAT = "nextgen.provider-call-lineage.v1"


class ProviderCallAdmissionError(ValueError):
    """A missing, changed, replayed or non-clean child usage proof."""

    def __init__(self):
        super().__init__("provider:call_admission_mismatch")


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw.rstrip(b"\n")).hexdigest()


def _lineage_name(value: str) -> str:
    if not isinstance(value, str) or not value or Path(value).name != value \
            or value in {".", ".."} or len(value) > 300:
        raise ProviderCallAdmissionError()
    return value


def _seal_provider_call_lineage(budget: ProviderCallBudget, root: Path, *,
                                receipt_name: str, lineage_name: str,
                                source: dict[str, Any]) -> None:
    """Bind an actual child budget receipt to trusted call-intent lineage.

    This runs in the child after transport accounting, never in model output.
    The parent later reopens both files beneath its own composition root.
    """
    try:
        receipt_name = _lineage_name(receipt_name)
        lineage_name = _lineage_name(lineage_name)
        if type(budget) is not ProviderCallBudget or not root.is_absolute() \
                or root.resolve(strict=True) != root or type(source) is not dict or not source:
            raise ProviderCallAdmissionError()
        receipt_path = root / receipt_name
        if getattr(budget, "_receipt_path", None) != receipt_path:
            raise ProviderCallAdmissionError()
        raw, _digest, _info = read_composition_file(root, Path(receipt_name))
        value = load_json_object(raw)
        if raw.rstrip(b"\n") != canonical(value):
            raise ProviderCallAdmissionError()
        receipt = validate_provider_call_receipt(value)
        if budget.receipt() != receipt:
            raise ProviderCallAdmissionError()
        if os.path.lexists(root / lineage_name):
            raise ProviderCallAdmissionError()
        proof = {
            "format": PROVIDER_CALL_LINEAGE_FORMAT,
            "receipt_path": receipt_name,
            "receipt_sha256": _sha256(raw),
            "source": source,
            "source_sha256": hashlib.sha256(canonical(source)).hexdigest(),
            "receipt": receipt,
        }
        atomic_write_text(root / lineage_name, canonical(proof).decode("utf-8"), mode=0o600)
    except ProviderCallAdmissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
        raise ProviderCallAdmissionError() from exc


def _review_call_source(profile: ReviewerProfile, *, view: str, session_id: str,
                        parent_correlation_id: str, correlation_id: str, candidate_sha: str,
                        input_sha256: str, body_sha256: str, tail_sha256: str,
                        required_checks, runtime_config_sha256: str) -> dict[str, Any]:
    return {
        "profile": profile.as_dict(),
        "view": view,
        "session_id": session_id,
        "parent_correlation_id": parent_correlation_id,
        "correlation_id": correlation_id,
        "candidate": {
            "candidate_sha": candidate_sha,
            "input_sha256": input_sha256,
            "body_sha256": body_sha256,
            "tail_sha256": tail_sha256,
        },
        "required_checks": list(required_checks),
        "runtime_config_sha256": runtime_config_sha256,
    }


@dataclass(frozen=True)
class ProviderCallAdmission:
    """Parent-opened, ephemeral snapshot bound before detached admission."""

    role: str
    request_id: str
    session_id: str
    receipt_path: str
    receipt_sha256: str
    lineage_path: str
    lineage_sha256: str
    source_sha256: str
    receipt: dict[str, Any]

    def __post_init__(self):
        if self.role not in {"builder", "technical", "client"} \
                or not isinstance(self.request_id, str) or not self.request_id \
                or type(self.session_id) is not str \
                or bool(self.session_id) != (self.role != "builder"):
            raise ProviderCallAdmissionError()
        for value in (self.receipt_sha256, self.lineage_sha256, self.source_sha256):
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ProviderCallAdmissionError()
        for value in (self.receipt_path, self.lineage_path):
            path = Path(value)
            if not isinstance(value, str) or path.is_absolute() or path.as_posix() != value \
                    or any(part in {"", ".", ".."} for part in path.parts):
                raise ProviderCallAdmissionError()
        receipt = validate_provider_call_receipt(self.receipt, expected_role=self.role)
        if receipt != self.receipt:
            raise ProviderCallAdmissionError()


def _read_provider_call_admission(root: Path, *, role: str, request_id: str,
                                  session_id: str, receipt_relative: Path,
                                  lineage_relative: Path, source: dict[str, Any]) -> ProviderCallAdmission:
    try:
        lineage_raw, _digest, _info = read_composition_file(root, lineage_relative)
        receipt_raw, _digest, _info = read_composition_file(root, receipt_relative)
        lineage = load_json_object(lineage_raw)
        value = load_json_object(receipt_raw)
        if lineage_raw.rstrip(b"\n") != canonical(lineage) \
                or receipt_raw.rstrip(b"\n") != canonical(value):
            raise ProviderCallAdmissionError()
        if set(lineage) != {"format", "receipt_path", "receipt_sha256", "source",
                            "source_sha256", "receipt"} \
                or lineage.get("format") != PROVIDER_CALL_LINEAGE_FORMAT \
                or lineage.get("receipt_path") != receipt_relative.name \
                or lineage.get("receipt_sha256") != _sha256(receipt_raw) \
                or lineage.get("source") != source \
                or lineage.get("source_sha256") != hashlib.sha256(canonical(source)).hexdigest():
            raise ProviderCallAdmissionError()
        receipt = validate_provider_call_receipt(value, expected_role=role)
        if lineage.get("receipt") != receipt:
            raise ProviderCallAdmissionError()
        return ProviderCallAdmission(
            role, request_id, session_id, receipt_relative.as_posix(), _sha256(receipt_raw),
            lineage_relative.as_posix(), _sha256(lineage_raw), lineage["source_sha256"], receipt,
        )
    except ProviderCallAdmissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
        raise ProviderCallAdmissionError() from exc


def _clean_component(processes: tuple[ComponentEvidence, ...], *, component: str,
                     request_id: str, generation_id: str, correlation_id: str) -> ComponentEvidence:
    matches = [item for item in processes if type(item) is ComponentEvidence
               and item.observation.component == component
               and item.observation.request_id == request_id]
    if len(matches) != 1:
        raise ProviderCallAdmissionError()
    item = matches[0]
    if item.observation.generation_id != generation_id \
            or item.observation.correlation_id != correlation_id \
            or not item.evidence.waiter_observed_exit or not item.evidence.group_reaped \
            or item.evidence.exit_code != 0:
        raise ProviderCallAdmissionError()
    return item


def read_provider_call_admissions(root: Path, composition: ProviderComposition, *,
                                  attempt_id: str, candidate: CandidateRef, spec: ReviewSpec,
                                  review_sessions: dict[str, str],
                                  processes: tuple[ComponentEvidence, ...]) -> tuple[ProviderCallAdmission, ...]:
    """Reopen and bind exactly one clean child receipt for each admitted role."""
    try:
        from .nextgen_executor import ExecutorSpec

        if type(composition) is not ProviderComposition or type(candidate) is not CandidateRef \
                or type(spec) is not ReviewSpec or type(processes) is not tuple \
                or set(review_sessions) != {"technical", "client"}:
            raise ProviderCallAdmissionError()
        request_id = "gen-" + attempt_id
        if candidate.attempt_id != attempt_id or candidate.intent_digest == "":
            raise ProviderCallAdmissionError()
        builder_relative = Path("executor") / request_id / request_id
        request_relative = builder_relative / "executor-request.json"
        request_raw, _digest, _info = read_composition_file(root, request_relative)
        builder_spec = ExecutorSpec.parse(load_json_object(request_raw))
        if request_raw.rstrip(b"\n") != canonical(builder_spec.as_dict()) \
                or builder_spec.request_id != request_id \
                or builder_spec.parent_sha != candidate.parent_base_sha \
                or builder_spec.provider_call_entitlement != composition.call_entitlement("builder"):
            raise ProviderCallAdmissionError()
        _clean_component(processes, component="builder", request_id=request_id,
                         generation_id=candidate.generation_id, correlation_id="generation:" + attempt_id)
        runtime = root / builder_relative / "runtime"
        expected_builder_names = {"provider-call-receipt.json", "provider-call-lineage.json"}
        actual_builder_names = {path.name for path in runtime.iterdir()
                                if path.name.startswith("provider-call-")}
        if actual_builder_names != expected_builder_names:
            raise ProviderCallAdmissionError()
        observations = [_read_provider_call_admission(
            root, role="builder", request_id=request_id, session_id="",
            receipt_relative=builder_relative / "runtime" / "provider-call-receipt.json",
            lineage_relative=builder_relative / "runtime" / "provider-call-lineage.json",
            source={"executor_request": builder_spec.as_dict()},
        )]
        review_root = Path("inputs") / (request_id + ".json.review.provider-calls")
        expected_review_names = set()
        runtime_config_sha256 = hashlib.sha256(canonical(composition.reviewer_payload())).hexdigest()
        for role in ("technical", "client"):
            session_id = review_sessions[role]
            if not isinstance(session_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", session_id) is None:
                raise ProviderCallAdmissionError()
            profile = spec.technical if role == "technical" else spec.client
            if profile.view != role:
                raise ProviderCallAdmissionError()
            _clean_component(processes, component=role, request_id=session_id,
                             generation_id=candidate.generation_id,
                             correlation_id=spec.parent_correlation_id)
            receipt_name = role + "-" + session_id + ".json"
            lineage_name = role + "-" + session_id + ".lineage.json"
            expected_review_names.update((receipt_name, lineage_name))
            source = _review_call_source(
                profile, view=role, session_id=session_id,
                parent_correlation_id=spec.parent_correlation_id,
                correlation_id=spec.parent_correlation_id, candidate_sha=candidate.candidate_sha,
                input_sha256=candidate.input_sha256, body_sha256=candidate.body_sha256,
                tail_sha256=candidate.tail_sha256,
                required_checks=tuple(item.check_id for item in spec.required_checks),
                runtime_config_sha256=runtime_config_sha256,
            )
            observations.append(_read_provider_call_admission(
                root, role=role, request_id=spec.request_id, session_id=session_id,
                receipt_relative=review_root / receipt_name,
                lineage_relative=review_root / lineage_name, source=source,
            ))
        actual_review_names = {path.name for path in (root / review_root).iterdir()}
        if actual_review_names != expected_review_names:
            raise ProviderCallAdmissionError()
        expected = {"builder": 3 if composition.target_edit is not None else 2,
                    "technical": 1, "client": 1}
        for item in observations:
            count = expected[item.role]
            receipt = item.receipt
            if receipt["limit"] != composition.call_entitlement(item.role).limit \
                    or receipt["limit"] != count \
                    or receipt["reserved_attempts"] != count \
                    or receipt["transport_started"] != count \
                    or receipt["transport_completed"] != count \
                    or receipt["transport_incomplete"] != 0 \
                    or receipt["blocked_attempts"] != 0 or receipt["exhaustion_count"] != 0 \
                    or receipt["remaining_allocation"] != 0:
                raise ProviderCallAdmissionError()
        return tuple(observations)
    except ProviderCallAdmissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, WorkError) as exc:
        raise ProviderCallAdmissionError() from exc


class ProviderReviewerGateway:
    """Fresh normal model routes plus honest observed primary/fallback identity."""

    def __init__(self, primary: ProviderRoute, fallback: ProviderRoute | None = None, *,
                 runtime_config_ref: str, runtime_config_sha256: str,
                 call_entitlements: tuple[ProviderCallEntitlement, ...] | None = None):
        if type(primary) is not ProviderRoute or fallback is not None and type(fallback) is not ProviderRoute:
            raise ProviderConfigError("provider:routes")
        if fallback is not None and (not primary.offline or not fallback.offline):
            raise ProviderConfigError("provider:live_fallback_not_bounded")
        if not isinstance(runtime_config_ref, str) or not Path(runtime_config_ref).is_absolute() \
                or not isinstance(runtime_config_sha256, str) \
                or len(runtime_config_sha256) != 64 \
                or any(char not in "0123456789abcdef" for char in runtime_config_sha256):
            raise ProviderConfigError("provider:review_config_reference")
        self.primary, self.fallback = primary, fallback
        self.runtime_config_ref = runtime_config_ref
        self.runtime_config_sha256 = runtime_config_sha256
        entitlements = DEFAULT_PROVIDER_CALL_ENTITLEMENTS[1:] if call_entitlements is None else call_entitlements
        if type(entitlements) is not tuple \
                or tuple(item.role if type(item) is ProviderCallEntitlement else "" for item in entitlements) \
                != ("technical", "client") or any(item.limit > 1 for item in entitlements):
            raise ProviderConfigError("provider:reviewer_call_entitlements")
        self.call_entitlements = entitlements
        reference = Path(runtime_config_ref)
        self._receipt_root = reference.with_name(reference.name + ".provider-calls")
        self._receipt_id = uuid.uuid4().hex
        self._budgets = {}
        self._review_call_source = None

    def __getstate__(self):
        if self._budgets or self._review_call_source is not None:
            # A gateway that has already bound/spent a reviewer call cannot be
            # cloned as a fresh reviewer. Trusted composition pickles it first.
            raise ProviderConfigError("provider:reviewer_budget_already_active")
        state = dict(self.__dict__)
        state["_budgets"] = {}
        state["_review_call_source"] = None
        return state

    def bind_review_call(self, call: ReviewCall) -> None:
        """Bind this fresh child clone to the parent's exact review session."""
        if type(call) is not ReviewCall or self._review_call_source is not None \
                or not self._matches(call.profile) or call.view != call.profile.view \
                or call.view not in {"technical", "client"} \
                or call.correlation_id != call.parent_correlation_id \
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", call.session_id) is None:
            raise ProviderConfigError("provider:review_call_binding")
        source = _review_call_source(
            call.profile, view=call.view, session_id=call.session_id,
            parent_correlation_id=call.parent_correlation_id, correlation_id=call.correlation_id,
            candidate_sha=call.read.candidate.candidate_sha, input_sha256=call.read.input_sha256,
            body_sha256=call.read.body_sha256, tail_sha256=call.read.tail_sha256,
            required_checks=call.required_checks,
            runtime_config_sha256=self.runtime_config_sha256,
        )
        self._review_call_source = source

    def _receipt_name(self, profile: ReviewerProfile) -> str:
        if self._review_call_source is None:
            return profile.view + "-" + self._receipt_id + ".json"
        if profile.view != self._review_call_source["view"] \
                or profile.as_dict() != self._review_call_source["profile"]:
            raise ReviewError("provider_call_receipt_binding")
        return profile.view + "-" + self._review_call_source["session_id"] + ".json"

    def _budget(self, profile: ReviewerProfile):
        existing = self._budgets.get(profile.view)
        if existing is not None:
            return existing
        entitlement = next(item for item in self.call_entitlements if item.role == profile.view)
        path = self._receipt_root / self._receipt_name(profile)
        budget = entitlement.create(receipt_path=path)
        self._budgets[profile.view] = budget
        return budget

    def _config(self) -> Config:
        try:
            value, raw, _path = read_private_json(self.runtime_config_ref)
            if hashlib.sha256(raw.rstrip(b"\n")).hexdigest() != self.runtime_config_sha256:
                raise ReviewError("provider_config_mismatch")
            cfg = parse(value)
        except ReviewError:
            raise
        except (ConfigError, ProviderConfigError, OSError, ValueError, TypeError):
            raise ReviewError("provider_config_invalid") from None
        expected_fallback = None if self.fallback is None else self.fallback.model_config()
        if cfg.model != self.primary.model_config() or cfg.fallback_model != expected_fallback:
            raise ReviewError("provider_config_mismatch")
        try:
            _check_secret_reference(cfg.model.key_file or "")
            if cfg.fallback_model is not None:
                _check_secret_reference(cfg.fallback_model.key_file or "")
        except ProviderConfigError:
            raise ReviewError("provider_credentials_unavailable") from None
        return cfg

    def _matches(self, profile: ReviewerProfile) -> bool:
        if type(profile) is not ReviewerProfile or profile.provider_identity != PROVIDER_IDENTITY \
                or profile.model_identity != self.primary.model or profile.credential_config_ref:
            return False
        expected = () if self.fallback is None else (self.fallback.identity(),)
        return profile.fallback_routes == expected

    def available(self, profile: ReviewerProfile) -> bool:
        # Availability is configuration-only, never a GET /models side effect.
        return self._matches(profile)

    def complete(self, profile: ReviewerProfile, messages: list[dict[str, str]], *,
                 remaining_seconds: float) -> RouteReply:
        if not self._matches(profile):
            raise ReviewError("model_identity_mismatch")
        if type(remaining_seconds) not in (float, int) or isinstance(remaining_seconds, bool) \
                or not math.isfinite(remaining_seconds) or remaining_seconds <= 0:
            raise ReviewError("review_timeout")
        try:
            from .cli import _local_model
            budget = self._budget(profile)
            # Deny a catch-up call before another config/secret resolution or a
            # fresh route object can make the reviewer allocation appear new.
            budget.ensure_available()
            cfg = self._config()
            model = _local_model(cfg, provider_call_budget=budget)
            if isinstance(model, FallbackModel):
                reply = model.complete_step(messages, remaining=float(remaining_seconds),
                                            require_known_usage=False)
            elif isinstance(model, HttpModel):
                reply = model.complete_with_timeout(messages, float(remaining_seconds))
            else:
                raise ReviewError("provider_route_unavailable")
        except ReviewError:
            raise
        except ProviderCallLimit:
            raise ReviewError("provider_call_limit") from None
        except ModelUnavailable as exc:
            if exc.kind == "access_denied":
                raise ReviewError("provider_authentication_failed") from None
            if exc.kind == "timeout":
                raise ReviewError("review_timeout") from None
            raise ReviewError("provider_route_unavailable") from None
        except (ModelDeadline, TimeoutError):
            raise ReviewError("review_timeout") from None
        except ConfigError:
            raise ReviewError("provider_credentials_unavailable") from None
        except ModelError:
            raise ReviewError("provider_route_failed") from None
        used_fallback = bool(reply.used_fallback)
        if used_fallback and self.fallback is None:
            raise ReviewError("model_identity_mismatch")
        observed = self.fallback.identity() if used_fallback and self.fallback is not None else self.primary.identity()
        fallbacks = (observed,) if used_fallback else ()
        if self._review_call_source is not None:
            receipt_name = self._receipt_name(profile)
            lineage_name = receipt_name.removesuffix(".json") + ".lineage.json"
            _seal_provider_call_lineage(
                budget, self._receipt_root, receipt_name=receipt_name,
                lineage_name=lineage_name, source=self._review_call_source,
            )
        return RouteReply(reply, observed.provider_identity, observed.model_identity, fallbacks)


def _read_parent_target(root: Path, parent_sha: str, relative: str, *,
                        expected_sha256: str | None = None) -> tuple[bytes, str]:
    """Pin one UTF-8 target to its exact parent Git bytes before any model turn."""
    try:
        raw, digest, info = safe_open_read_bytes(root, relative, max_bytes=1024)
        if info.st_uid != os.getuid():
            raise ProviderConfigError("provider:target_edit_source_unreadable")
    except (OSError, ToolError) as exc:
        raise ProviderConfigError("provider:target_edit_source_unreadable") from exc
    try:
        text = raw.decode("utf-8")
        assert_reviewable_text(text)
    except (UnicodeError, ReviewError, ValueError) as exc:
        raise ProviderConfigError("provider:target_edit_utf8") from exc
    try:
        from .nextgen_review_artifact import _git

        tree = _git(root, "ls-tree", "-z", parent_sha, "--", relative)
        suffix = b"\t" + relative.encode("utf-8") + b"\0"
        if not tree.startswith(b"100644 blob ") or not tree.endswith(suffix) \
                or len(tree) != len("100644 blob " + "0" * 40) + len(suffix):
            raise ProviderConfigError("provider:target_edit_parent")
        base = _git(root, "show", parent_sha + ":" + relative)
    except ProviderConfigError:
        raise
    except (OSError, ReviewError, ValueError, UnicodeError) as exc:
        raise ProviderConfigError("provider:target_edit_parent") from exc
    if len(base) > 1024 or raw != base:
        raise ProviderConfigError("provider:target_edit_parent")
    if expected_sha256 is not None and (len(expected_sha256) != 64 \
            or any(char not in "0123456789abcdef" for char in expected_sha256) \
            or digest != expected_sha256):
        raise ProviderConfigError("provider:target_edit_source_sha256")
    return raw, digest


def _target_edit_port_factories(cfg: Config, deps, candidate: Path, relative: str):
    """Use ordinary LocalPort mechanics but allow reads/writes on one path only."""
    from .code_search import ReadTracker
    from .session import Session
    from .tools import LocalPort

    if deps.port_factory is not None:
        raise ProviderConfigError("provider:target_edit_port_factory")
    holder = {}
    read_tracker = ReadTracker()

    def session_factory(base: Path, session_id: str):
        session = (deps.session_factory or Session)(base, session_id)
        holder["session"] = session
        return session

    def port_factory(children):
        session = holder.get("session")
        if session is None:
            raise ProviderConfigError("provider:target_edit_session")

        class BoundedTargetPort(LocalPort):
            def _read_allowed(self, path: str) -> str:
                root, rel = self._to_rel_and_root(path, allow_artifacts=False, allow_skills=False)
                if root != self._ws or rel != relative:
                    raise ToolError("provider:target_read_forbidden")
                return rel

            def _mark_successful_read(self, rel: str, *, offset: int = 0, limit: int | None = None,
                                      start_line: int | None = None, end_line: int | None = None) -> None:
                # This full-slice check is not itself authorization. It runs only
                # after the ordinary target read completed successfully, retains
                # no bytes, and never imports the parent's preimage check as proof.
                raw, _digest, _info = safe_open_read_bytes(self._ws, rel, max_bytes=1024)
                text = raw.decode("utf-8")
                if start_line is not None or end_line is not None:
                    lines = text.splitlines(keepends=True)
                    chunk = "".join(lines[(start_line or 1) - 1:end_line])
                else:
                    start = max(offset, 0)
                    end = None if limit is None else start + limit
                    chunk = text[start:end]
                if chunk == text:
                    self._provider_target_read = True

            def read(self, path: str, offset: int = 0, limit: int | None = None, *,
                     start_line: int | None = None, end_line: int | None = None) -> str:
                rel = self._read_allowed(path)
                result = super().read(path, offset=offset, limit=limit,
                                    start_line=start_line, end_line=end_line)
                self._mark_successful_read(rel, offset=offset, limit=limit,
                                           start_line=start_line, end_line=end_line)
                return result

            def read_hashlines(self, path: str, *,
                               start_line: int | None = None, end_line: int | None = None) -> str:
                rel = self._read_allowed(path)
                result = super().read_hashlines(path, start_line=start_line, end_line=end_line)
                self._mark_successful_read(rel, start_line=start_line, end_line=end_line)
                return result

            def write_path(self, path: str) -> str:
                rel = super().write_path(path)
                if rel != relative:
                    raise ToolError("provider:target_write_forbidden")
                return rel

            def _write(self, path, content, expected, expect_missing, transaction=None):
                if not self._provider_target_read:
                    raise ToolError("provider:target_read_required")
                if not isinstance(content, str) or len(content.encode("utf-8")) > 1024:
                    raise ToolError("provider:target_write_size")
                assert_reviewable_text(content)
                return super()._write(path, content, expected, expect_missing, transaction)

        port = BoundedTargetPort(
            candidate, session, browser=None, web=None, children=children,
            protected=(session.dir,), read_tracker=read_tracker,
            vision=bool(getattr(cfg.model, "vision", False)),
            file_claims=deps.file_claims, worker_id=f"{session.id}.root",
            tab_id=session.id, skill_roots=(),
        )
        port._provider_target_read = False
        return port

    return session_factory, port_factory


def _goal_target_edit_digest(goal: str) -> str | None:
    if not goal.startswith(PROVIDER_TARGET_EDIT_GOAL_PREFIX):
        return None
    digest, separator, instructions = goal[len(PROVIDER_TARGET_EDIT_GOAL_PREFIX):].partition(";")
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None or not separator \
            or not instructions.startswith(" Read only ") or " Exact content JSON: " not in instructions:
        raise ProviderConfigError("provider:target_edit_goal")
    return digest


def configured_provider_builder(spec, candidate: Path, state: Path):
    """Use the existing configured factory, then narrow tools to one file only."""
    from .nextgen_executor import configured_builder
    from .loop import Deps

    value, raw, _path = read_private_json(spec.config_ref)
    target, _raw, _target_path = read_private_json(spec.config_ref + ".target")
    if target.get("format") != "nextgen.provider-target.v1" or set(target) != {"format", "target", "config_sha256"} \
            or target.get("config_sha256") != hashlib.sha256(raw.rstrip(b"\n")).hexdigest():
        raise ProviderConfigError("provider:target")
    relative = target["target"]
    validate_paths((relative,))
    edit_digest = _goal_target_edit_digest(spec.goal)
    if edit_digest is not None:
        entitlement = getattr(spec, "provider_call_entitlement", None)
        if type(entitlement) is not ProviderCallEntitlement or entitlement.role != "builder" \
                or entitlement.limit != 3 or spec.budget.steps != 5 or spec.budget.cycles != 1:
            raise ProviderConfigError("provider:target_edit_budget")
        repair_digest = _read_parent_target(
            candidate, spec.parent_sha, relative, expected_sha256=edit_digest,
        )[1]
    else:
        repair_digest = None
    cfg, deps = configured_builder(spec, candidate, state)
    if not isinstance(cfg, Config) or not isinstance(deps, Deps):
        raise ProviderConfigError("provider:builder_factory")
    entitlement = getattr(spec, "provider_call_entitlement", None)
    if type(entitlement) is not ProviderCallEntitlement or entitlement.role != "builder" \
            or edit_digest is None and entitlement.limit > 2:
        raise ProviderConfigError("provider:builder_call_entitlement")
    if edit_digest is not None and (cfg.limits.steps != 3 or cfg.limits.cycles != 1):
        raise ProviderConfigError("provider:target_edit_budget")
    if cfg.fallback_model is not None or cfg.mini_model is not None \
            or cfg.architect_model is not None or cfg.editor_model is not None or cfg.model_profiles:
        raise ProviderConfigError("provider:extra_routes_disabled")
    if getattr(deps.model, "_provider_call_budget", None) is None \
            or deps.model._provider_call_budget.entitlement != entitlement \
            or deps.mini_model is not None:
        raise ProviderConfigError("provider:builder_call_entitlement")
    _check_secret_reference(cfg.model.key_file or "")
    if cfg.model.model != spec.expected_model_identity:
        raise ProviderConfigError("provider:builder_model_mismatch")
    narrowed = replace(
        deps,
        approval_mode="ultra",
        confirm=lambda _label, _subject: "reject",
        confirm_action=lambda _action, _label, _subject: "reject",
        non_interactive=True,
        allowed_tools=frozenset({"write", "read", "finish"}),
        repair_target=relative,
        repair_digest=repair_digest,
        route_model_factory=None,
        mini_model=None,
        llm_switch=None,
        mcp_call=None,
        web=None,
        browser=None,
        children=None,
        children_factory=None,
        steer=None,
        skills_index=None,
        project_memory=None,
        project_commands=None,
        memory=None,
        hooks=None,
        plan_gate=None,
        autonomous=False,
        workspace_trusted=True,
    )
    if edit_digest is not None:
        session_factory, port_factory = _target_edit_port_factories(cfg, deps, candidate, relative)
        narrowed = replace(narrowed, session_factory=session_factory, port_factory=port_factory)
    return cfg, narrowed


__all__ = [
    "ACK_FORMAT", "CONFIG_FORMAT", "DEFAULT_HARNESS_CONFIG", "PROVIDER_ACTION", "PROVIDER_BUILDER_ADAPTER",
    "PROVIDER_IDENTITY", "PROVIDER_TOOL", "ProviderComposition", "ProviderConfigError", "ProviderReviewerGateway",
    "ProviderRoute", "ProviderTargetEdit", "TARGET_EDIT_FORMAT", "configured_provider_builder", "load_provider_routes",
    "read_private_json",
]
