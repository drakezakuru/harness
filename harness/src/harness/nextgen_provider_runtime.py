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
import stat
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import Config, ConfigError, ModelConfig, load, parse, read_secret_file
from .model import FallbackModel, HttpModel, ModelDeadline, ModelError, ModelUnavailable
from .nextgen_review_artifact import assert_reviewable_text
from .nextgen_review_models import Budget, ReviewError, ReviewerProfile, RouteIdentity, canonical
from .nextgen_work import WorkIntent, canonical_json, validate_paths
from .review_pipeline import ReviewSpec, RouteReply, TrustedCheck

PROVIDER_BUILDER_ADAPTER = "sqwidix.nextgen_provider_runtime:configured_provider_builder"
PROVIDER_ACTION = "provider.detached_build"
PROVIDER_TOOL = "provider.openai-compatible"
PROVIDER_IDENTITY = "openai-compatible"
CONFIG_FORMAT = "nextgen.provider-composition.v1"
ACK_FORMAT = "nextgen.provider-live-ack.v1"
DEFAULT_HARNESS_CONFIG = "/home/ubuntu/.config/sqwidix/harness.toml"


class ProviderConfigError(ValueError):
    """Stable, non-secret trusted-configuration failures."""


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

    def __post_init__(self) -> None:
        source = Path(self.source_repository)
        if not source.is_absolute() or source.resolve(strict=False) != source:
            raise ProviderConfigError("provider:source_path")
        for name, value in (("branch", self.branch), ("program_id", self.program_id), ("task_id", self.task_id),
                            ("decision_ref", self.decision_ref)):
            if not isinstance(value, str) or not value or len(value) > 300 or any(ord(char) < 32 for char in value):
                raise ProviderConfigError("provider:" + name)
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

    @property
    def offline(self) -> bool:
        return self.decision_ref.startswith("offline:loopback-mock:")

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
        return Budget(seconds=self.seconds, steps=4, cycles=1)

    def selected_input(self) -> dict[str, str]:
        return {"target": self.target, "content": self.content}

    def validate_intent(self, binding, intent: WorkIntent) -> None:
        if binding.fixture or intent.fixture or intent.program_id != self.program_id \
                or intent.task_id != self.task_id or intent.branch != self.branch \
                or intent.parent_base_sha != self.base_sha or intent.grant.decision_ref != self.decision_ref \
                or intent.owned_paths != (self.target,) or intent.evidence_paths != (self.target,) \
                or intent.budget.steps != 4 or intent.budget.cycles != 1 \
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
            "limits": {"steps": 2, "seconds": self.seconds, "cycles": 1},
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
                             (sys.executable, "-I", "-c", script, self.target, self.content),
                             min(5.0, budget.seconds))
        return ReviewSpec(request_id, correlation_id, state_root,
                          *self.profiles(), (check,), budget)

    def reviewer_gateway(self, runtime_config_ref: str) -> ProviderReviewerGateway:
        payload = self.reviewer_payload()
        return ProviderReviewerGateway(
            self.primary, self.fallback,
            runtime_config_ref=runtime_config_ref,
            runtime_config_sha256=hashlib.sha256(canonical(payload)).hexdigest(),
        )


class ProviderReviewerGateway:
    """Fresh normal model routes plus honest observed primary/fallback identity."""

    def __init__(self, primary: ProviderRoute, fallback: ProviderRoute | None = None, *,
                 runtime_config_ref: str, runtime_config_sha256: str):
        if type(primary) is not ProviderRoute or fallback is not None and type(fallback) is not ProviderRoute:
            raise ProviderConfigError("provider:routes")
        if not isinstance(runtime_config_ref, str) or not Path(runtime_config_ref).is_absolute() \
                or not isinstance(runtime_config_sha256, str) \
                or len(runtime_config_sha256) != 64 \
                or any(char not in "0123456789abcdef" for char in runtime_config_sha256):
            raise ProviderConfigError("provider:review_config_reference")
        self.primary, self.fallback = primary, fallback
        self.runtime_config_ref = runtime_config_ref
        self.runtime_config_sha256 = runtime_config_sha256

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
            cfg = self._config()
            model = _local_model(cfg)
            if isinstance(model, FallbackModel):
                reply = model.complete_step(messages, remaining=float(remaining_seconds),
                                            require_known_usage=False)
            elif isinstance(model, HttpModel):
                reply = model.complete_with_timeout(messages, float(remaining_seconds))
            else:
                raise ReviewError("provider_route_unavailable")
        except ReviewError:
            raise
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
        return RouteReply(reply, observed.provider_identity, observed.model_identity, fallbacks)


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
    cfg, deps = configured_builder(spec, candidate, state)
    if not isinstance(cfg, Config) or not isinstance(deps, Deps):
        raise ProviderConfigError("provider:builder_factory")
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
        repair_digest=None,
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
    return cfg, narrowed


__all__ = [
    "ACK_FORMAT", "CONFIG_FORMAT", "DEFAULT_HARNESS_CONFIG", "PROVIDER_ACTION", "PROVIDER_BUILDER_ADAPTER",
    "PROVIDER_IDENTITY", "PROVIDER_TOOL", "ProviderComposition", "ProviderConfigError", "ProviderReviewerGateway",
    "ProviderRoute", "configured_provider_builder", "load_provider_routes", "read_private_json",
]
