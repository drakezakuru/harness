"""Independent MIT/stdlib durable state store and delivery dispatcher for local cron (S138-09).

Provides:
- ``CronStore``: 0700 state directories (``claims/``, ``history/``, ``deliveries/``),
  0600 atomic JSON persistence (``O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW`` + ``fchmod`` +
  ``fsync`` + ``os.replace``), symlink rejection, default-off global & per-job flags,
  secret rejection in schedule definitions, path-traversal-safe ``job_id`` validation,
  at-most-once atomic occurrence claims, and bounded execution history.
- ``CronDeliveryDispatcher``: ``local`` structured 0600 delivery receipts (A20 metrics
  only, no secrets) + optional callback, and ``telegram`` delivery via ``.notify``
  with 0600 key files and fail-safe redacted error handling.
"""

from __future__ import annotations

import datetime as _dt
import errno
import hashlib
import json
import math
import os
import re
import stat
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .notify import Notifier, TelegramNotifier
from .proc_identity import (
    current_process_identity,
    is_pid_reused,
    is_same_process_alive,
)
from .safety import contains_secret, redact

JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
VALID_OCCURRENCE_STATUSES = frozenset(
    {
        "completed",
        "failed",
        "skipped_disabled",
        "skipped_check",
        "skipped_paused",
        "skipped_focus_wait",
        "alert",
        "recovered",
        "refused",
        "claim_lost",
    }
)
_ACTIVE_CLAIM_STATUSES = frozenset({"claimed", "running"})
VALID_DELIVERY_CHANNELS = frozenset({"local", "telegram", "both"})
VALID_L1_PRESETS = frozenset({"report_only", "draft_only", "watch_only"})
DEFAULT_MAX_HISTORY = 200

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_WRITE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

_SENSITIVE_FIELD_NAMES = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "client_secret",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "bot_token",
        "token",
        "private_key",
        "authorization",
        "auth_token",
        "session_string",
        "cookie",
        "set-cookie",
        "telegram_bot_token",
        "sqwidix_api_key",
        "harness_api_key",
    }
)
_FORBIDDEN_A20_KEYS = frozenset(
    {
        "tokens",
        "max_tokens",
        "max_completion_tokens",
        "max_input_tokens",
        "max_output_tokens",
        "provider_max_output_tokens",
        "token_limit",
        "token_budget",
        "context_tokens",
        "max_kb",
        "context_kb",
        "kb_limit",
    }
)
_FORBIDDEN_A20_COMPACT_KEYS = frozenset(key.replace("_", "") for key in _FORBIDDEN_A20_KEYS)
_ENV_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b(?:telegram_bot_token|sqwidix_api_key|harness_api_key|api_key|bot_token|secret|password)\b\s*[:=]\s*\S+"
)
_TG_URL_TOKEN_RE = re.compile(r"bot[A-Za-z0-9:_-]+")
_UNIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:home|Users|tmp|var|etc|opt|root|srv|mnt|private|run|proc|sys|dev)(?:/[^\s\"'<>|;,)]*)?"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>|;,)]*")
_WIN_ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|;,)]*")
_INTERNAL_META_KV_RE = re.compile(
    r"(?i)\b(?:execution_id|executionId|claim_id|owner_pid|owner_started_at|worker_id|session_id|turn_id)\b\s*[:=]\s*['\"]?[^\s,;\"'}\]]+['\"]?"
)
_INTERNAL_META_JSON_RE = re.compile(
    r'(?i)"(?:execution_id|executionId|claim_id|owner_pid|owner_started_at|worker_id|session_id|turn_id)"\s*:\s*(?:"[^"]*"|\d+)'
)
_DEAD_END_TAG_RE = re.compile(r"<dead-end-note\b[^>]*>.*?</dead-end-note>", re.DOTALL | re.IGNORECASE)
_INTERNAL_TAG_RE = re.compile(r"\[internal:[^\]]*\]", re.IGNORECASE)


class CronStoreError(ValueError):
    """Base validation, security, or persistence error for CronStore."""


class CronPresetViolationError(CronStoreError):
    """Raised when an unattended cron job attempts an action disallowed by its L1 preset."""


@dataclass(frozen=True)
class L1PresetPolicy:
    """Safe L1 unattended cron preset policy restricting allowed actions and effects (H08-S07-09)."""

    name: str
    allowed_actions: frozenset[str]
    allow_read: bool = True
    allow_draft: bool = False
    allow_write: bool = False
    allow_exec_mutating: bool = False
    allow_outbound: bool = False


L1_PRESET_POLICIES: dict[str, L1PresetPolicy] = {
    "report_only": L1PresetPolicy(
        name="report_only",
        allowed_actions=frozenset({"read", "inspect", "report", "summarize"}),
        allow_read=True,
        allow_draft=False,
        allow_write=False,
        allow_exec_mutating=False,
        allow_outbound=False,
    ),
    "draft_only": L1PresetPolicy(
        name="draft_only",
        allowed_actions=frozenset({"read", "inspect", "report", "summarize", "draft"}),
        allow_read=True,
        allow_draft=True,
        allow_write=False,
        allow_exec_mutating=False,
        allow_outbound=False,
    ),
    "watch_only": L1PresetPolicy(
        name="watch_only",
        allowed_actions=frozenset({"watch", "check", "inspect", "alert"}),
        allow_read=True,
        allow_draft=False,
        allow_write=False,
        allow_exec_mutating=False,
        allow_outbound=False,
    ),
}


def get_l1_preset_policy(preset: str) -> L1PresetPolicy:
    """Return the validated ``L1PresetPolicy`` for ``preset``."""
    if not isinstance(preset, str) or preset not in L1_PRESET_POLICIES:
        raise CronStoreError(f"unsupported L1 preset: {preset!r} (expected one of {sorted(VALID_L1_PRESETS)})")
    return L1_PRESET_POLICIES[preset]


def check_l1_preset_action(preset: str, action: str) -> tuple[bool, str]:
    """Check whether ``action`` is permitted under the L1 unattended cron ``preset``."""
    policy = get_l1_preset_policy(preset)
    norm_action = str(action or "").strip().lower()
    if not norm_action:
        return False, f"refused:preset_{policy.name}:empty_action"
    if norm_action in policy.allowed_actions:
        return True, "allowed"
    return False, f"refused:preset_{policy.name}:disallowed_action:{norm_action}"


def enforce_l1_preset_action(preset: str, action: str) -> None:
    """Raise ``CronPresetViolationError`` if ``action`` is disallowed by ``preset``."""
    ok, reason = check_l1_preset_action(preset, action)
    if not ok:
        raise CronPresetViolationError(reason)


@dataclass(frozen=True)
class TurnAccountingResult:
    """Idempotent A20 step/seconds accounting outcome keyed by ``turn_id`` (H08-S07-09)."""

    job_id: str
    turn_id: str
    duplicate: bool
    added_steps: int
    added_seconds: float
    total_steps: int
    total_seconds: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "turn_id": self.turn_id,
            "duplicate": self.duplicate,
            "added_steps": self.added_steps,
            "added_seconds": self.added_seconds,
            "total_steps": self.total_steps,
            "total_seconds": self.total_seconds,
        }


def public_safe_text(
    text: str,
    *,
    extra_literals: Sequence[str] = (),
    workspace_paths: Sequence[str | Path] = (),
) -> str:
    """Checkpoint filter redacting secrets, local absolute paths, and internal metadata (H08-S07-09)."""
    out = _scrub_text(
        redact(
            str(text or ""),
            extra_literals=tuple(str(x) for x in extra_literals if x),
        )
    )
    out = _DEAD_END_TAG_RE.sub("[internal-note redacted]", out)
    out = _INTERNAL_TAG_RE.sub("[internal redacted]", out)
    out = _INTERNAL_META_JSON_RE.sub('"<redacted-meta>": "<redacted>"', out)
    out = _INTERNAL_META_KV_RE.sub("<redacted-meta>", out)

    explicit_paths = sorted(
        {str(p) for p in workspace_paths if str(p)},
        key=len,
        reverse=True,
    )
    for raw_path in explicit_paths:
        out = out.replace(raw_path, "<path>")
        try:
            real_p = os.path.realpath(raw_path)
            if real_p and real_p != raw_path:
                out = out.replace(real_p, "<path>")
        except OSError:
            pass

    out = _UNIX_ABS_PATH_RE.sub("<path>", out)
    out = _TILDE_PATH_RE.sub("<path>", out)
    out = _WIN_ABS_PATH_RE.sub("<path>", out)
    return out


class CronSymlinkError(CronStoreError, OSError):
    """Raised when a symlink is encountered in cron storage or key paths."""


class CronSecretError(CronStoreError):
    """Raised when a secret or credential is supplied in schedule state."""


class CronJobNotFoundError(CronStoreError, KeyError):
    """Raised when referencing a job_id that is not registered."""


class CronClaimLostError(CronStoreError):
    """Raised when a stale or mismatched execution_id tries to renew/update/complete a claim."""

    reason: str = "claim-lost"


@dataclass(frozen=True)
class CronJob:
    """Persisted cron job definition (disabled by default, A20 budgets only)."""

    job_id: str
    enabled: bool = False
    paused: bool = False
    rrule: str = "FREQ=DAILY"
    timezone: str = "UTC"
    at: str | None = None
    catch_up: str = "none"
    catch_up_window_seconds: int | None = None
    prompt: str = ""
    command: str | None = None
    check_script: str | None = None
    check_timeout_seconds: float | None = None
    delivery: str = "local"
    telegram_key_file: str | None = None
    seconds: int | None = None
    steps: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at_utc: str = ""
    updated_at_utc: str = ""
    focus_wait: bool = False
    preset: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "enabled": self.enabled,
            "paused": self.paused,
            "rrule": self.rrule,
            "timezone": self.timezone,
            "at": self.at,
            "catch_up": self.catch_up,
            "prompt": self.prompt,
            "command": self.command,
            "delivery": self.delivery,
            "telegram_key_file": self.telegram_key_file,
            "seconds": self.seconds,
            "steps": self.steps,
            "metadata": dict(self.metadata),
            "created_at_utc": self.created_at_utc,
            "updated_at_utc": self.updated_at_utc,
        }
        if self.catch_up_window_seconds is not None:
            out["catch_up_window_seconds"] = self.catch_up_window_seconds
        if self.check_script is not None:
            out["check_script"] = self.check_script
        if self.check_timeout_seconds is not None:
            out["check_timeout_seconds"] = self.check_timeout_seconds
        if self.focus_wait:
            out["focus_wait"] = True
        if self.preset is not None:
            out["preset"] = self.preset
        return out


@dataclass(frozen=True)
class ClaimResult:
    """Result of an atomic at-most-once occurrence claim attempt."""

    claimed: bool
    job_id: str
    scheduled_at_utc: str
    claim_id: str
    claim_path: Path | None = None
    reason: str = ""
    execution_id: str | None = None
    owner_pid: int | None = None
    owner_started_at: int | None = None

    @property
    def executionId(self) -> str | None:
        return self.execution_id


@dataclass(frozen=True)
class CronHistoryEntry:
    """Persisted execution or skip record for one job occurrence."""

    job_id: str
    scheduled_at_utc: str
    status: str
    summary: str = ""
    error: str | None = None
    seconds: float | None = None
    steps: int | None = None
    claim_id: str | None = None
    delivery_status: str | None = None
    recorded_at_utc: str = ""
    turn_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "scheduled_at_utc": self.scheduled_at_utc,
            "status": self.status,
            "summary": self.summary,
            "error": self.error,
            "seconds": self.seconds,
            "steps": self.steps,
            "claim_id": self.claim_id,
            "delivery_status": self.delivery_status,
            "recorded_at_utc": self.recorded_at_utc,
        }
        if self.turn_id is not None:
            out["turn_id"] = self.turn_id
        return out


@dataclass(frozen=True)
class DeliveryResult:
    """Structured outcome of a cron delivery dispatch."""

    ok: bool
    channel: str
    job_id: str
    scheduled_at: str
    receipt_path: Path | None = None
    error: str | None = None


def validate_job_id(job_id: str) -> str:
    """Validate ``job_id`` against strict path-traversal-safe whitelist."""
    if not isinstance(job_id, str) or not JOB_ID_PATTERN.fullmatch(job_id):
        raise CronStoreError(
            "invalid job_id: expected [A-Za-z0-9][A-Za-z0-9_-]{0,63} without path separators"
        )
    return job_id


def normalize_utc_timestamp(value: str | _dt.datetime) -> str:
    """Normalize an aware datetime or ISO-8601 string into canonical UTC ISO format."""
    if isinstance(value, _dt.datetime):
        dt = value
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise CronStoreError("scheduled_at_utc must be a non-empty ISO-8601 timestamp")
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = _dt.datetime.fromisoformat(raw)
        except ValueError as exc:
            raise CronStoreError(f"invalid scheduled_at_utc timestamp: {value!r}") from exc
    else:
        raise CronStoreError(f"scheduled_at_utc must be str or datetime, got {type(value).__name__}")

    if dt.tzinfo is None or dt.utcoffset() is None:
        raise CronStoreError("scheduled_at_utc must be timezone-aware (UTC)")
    utc_dt = dt.astimezone(_dt.timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_utc_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_ts_slug(canonical_utc: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", canonical_utc)


def _slot_key(job_id: str, canonical_utc: str) -> tuple[str, str]:
    digest = hashlib.sha256(f"{job_id}\0{canonical_utc}".encode("utf-8")).hexdigest()[:24]
    filename = f"{job_id}__{_safe_ts_slug(canonical_utc)}__{digest}.json"
    return digest, filename


def _scrub_text(text: str) -> str:
    cleaned = redact(str(text))
    cleaned = _TG_URL_TOKEN_RE.sub(
        lambda m: "bot[секрет вырезан]" if ":" in m.group(0) else m.group(0),
        cleaned,
    )
    return cleaned


def _reject_secrets(value: Any, *, path: str = "$") -> None:
    """Reject any secret patterns or sensitive credential field names in schedule objects."""
    if isinstance(value, Mapping):
        for k, v in value.items():
            ks = str(k)
            lower_k = ks.lower()
            sub = f"{path}.{ks}"
            if lower_k in _SENSITIVE_FIELD_NAMES and v not in (None, ""):
                raise CronSecretError(f"refusing to store sensitive credential field {sub}")
            canonical_k = ks.casefold().replace("_", "").replace("-", "")
            if canonical_k in _FORBIDDEN_A20_COMPACT_KEYS:
                raise CronStoreError(f"A20 forbids token/KB budget field {sub}")
            _reject_secrets(v, path=sub)
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_secrets(item, path=f"{path}[{idx}]")
    elif isinstance(value, str):
        if contains_secret(value) or _ENV_ASSIGN_SECRET_RE.search(value):
            raise CronSecretError(f"refusing to store secret-like string at {path}")


def _validate_positive_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CronStoreError(f"A20 budget {name} must be a positive integer")
    return value


def _validate_non_negative_metric(value: Any, name: str, *, allow_float: bool) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise CronStoreError(f"metric {name} must not be bool")
    if allow_float:
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)) or float(value) < 0:
            raise CronStoreError(f"metric {name} must be a non-negative finite number")
        return float(value)
    if not isinstance(value, int) or value < 0:
        raise CronStoreError(f"metric {name} must be a non-negative integer")
    return int(value)


def _normalize_job_input(job: CronJob | Mapping[str, Any], *, existing: CronJob | None = None) -> CronJob:
    if isinstance(job, CronJob):
        raw = job.to_dict()
    elif isinstance(job, Mapping):
        raw = dict(job)
    else:
        raise CronStoreError(f"expected CronJob or mapping, got {type(job).__name__}")

    _reject_secrets(raw)

    job_id = validate_job_id(str(raw.get("job_id", "")))

    enabled_val = raw.get("enabled", False)
    if type(enabled_val) is not bool:
        raise CronStoreError("job 'enabled' must be a bool")

    paused_val = raw.get("paused", existing.paused if existing is not None else False)
    if type(paused_val) is not bool:
        raise CronStoreError("job 'paused' must be a bool")

    catch_up_window_raw = raw.get("catch_up_window_seconds")
    catch_up_window_seconds: int | None = None
    if catch_up_window_raw is not None:
        if isinstance(catch_up_window_raw, bool) or not isinstance(catch_up_window_raw, int) or catch_up_window_raw < 0:
            raise CronStoreError("catch_up_window_seconds must be a non-negative integer")
        catch_up_window_seconds = catch_up_window_raw

    check_script_raw = raw.get("check_script")
    check_script = str(check_script_raw) if check_script_raw is not None else None

    check_timeout_raw = raw.get("check_timeout_seconds")
    check_timeout_seconds: float | None = None
    if check_timeout_raw is not None:
        if isinstance(check_timeout_raw, bool) or not isinstance(check_timeout_raw, (int, float)):
            raise CronStoreError("check_timeout_seconds must be a positive number")
        val = float(check_timeout_raw)
        if not math.isfinite(val) or val <= 0:
            raise CronStoreError("check_timeout_seconds must be a positive finite number")
        check_timeout_seconds = val

    delivery = str(raw.get("delivery", "local"))
    if delivery not in VALID_DELIVERY_CHANNELS:
        raise CronStoreError(f"unsupported delivery channel: {delivery!r}")

    steps_raw = raw.get("steps")
    cycles_raw = raw.get("cycles")
    if steps_raw is not None and cycles_raw is not None:
        raise CronStoreError("A20: specify either 'steps' or 'cycles', not both")
    steps = _validate_positive_int(cycles_raw if steps_raw is None else steps_raw, "steps")
    seconds = _validate_positive_int(raw.get("seconds"), "seconds")

    metadata_raw = raw.get("metadata")
    if metadata_raw is None:
        metadata: dict[str, Any] = {}
    elif isinstance(metadata_raw, Mapping):
        metadata = dict(metadata_raw)
    else:
        raise CronStoreError("job 'metadata' must be a mapping")

    key_file = raw.get("telegram_key_file")
    if key_file is not None:
        key_file = str(key_file)

    focus_wait_val = raw.get("focus_wait", existing.focus_wait if existing is not None else False)
    if type(focus_wait_val) is not bool:
        raise CronStoreError("job 'focus_wait' must be a bool")

    preset_raw = raw.get("preset", existing.preset if existing is not None and "preset" not in raw else None)
    preset_val: str | None = None
    if preset_raw is not None:
        if not isinstance(preset_raw, str) or preset_raw not in VALID_L1_PRESETS:
            raise CronStoreError(
                f"unsupported L1 preset: {preset_raw!r} (expected one of {sorted(VALID_L1_PRESETS)})"
            )
        preset_val = preset_raw

    now = _now_utc_iso()
    created = str(raw.get("created_at_utc") or (existing.created_at_utc if existing else "") or now)
    updated = now

    return CronJob(
        job_id=job_id,
        enabled=enabled_val,
        paused=paused_val,
        rrule=str(raw.get("rrule", "FREQ=DAILY")),
        timezone=str(raw.get("timezone", "UTC")),
        at=str(raw["at"]) if raw.get("at") is not None else None,
        catch_up=str(raw.get("catch_up", "none")),
        catch_up_window_seconds=catch_up_window_seconds,
        prompt=str(raw.get("prompt", "")),
        command=str(raw["command"]) if raw.get("command") is not None else None,
        check_script=check_script,
        check_timeout_seconds=check_timeout_seconds,
        delivery=delivery,
        telegram_key_file=key_file,
        seconds=seconds,
        steps=steps,
        metadata=metadata,
        created_at_utc=created,
        updated_at_utc=updated,
        focus_wait=focus_wait_val,
        preset=preset_val,
    )


def _open_dir_nofollow(path: Path, *, create: bool = False, mode: int = 0o700) -> int:
    """Open ``path`` as a real directory (not a symlink) and enforce ``mode``."""
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink directory: {path}")
    if create and not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(path, mode)
        except FileExistsError:
            pass
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink directory: {path}")
    try:
        fd = os.open(path, _DIR_FLAGS)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CronSymlinkError(errno.ELOOP, f"refusing symlink directory: {path}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise CronStoreError(f"expected directory, found non-directory: {path}")
        if create:
            os.fchmod(fd, mode)
        return fd
    except Exception:
        os.close(fd)
        raise


def _ensure_subdir_nofollow(parent_fd: int, name: str, *, mode: int = 0o700) -> int:
    try:
        st = os.lstat(name, dir_fd=parent_fd)
    except FileNotFoundError:
        os.mkdir(name, mode, dir_fd=parent_fd)
    else:
        if stat.S_ISLNK(st.st_mode):
            raise CronSymlinkError(errno.ELOOP, f"refusing symlink subdirectory: {name}")
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CronSymlinkError(errno.ELOOP, f"refusing symlink subdirectory: {name}") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode):
            raise CronStoreError(f"expected directory for {name}")
        os.fchmod(fd, mode)
        return fd
    except Exception:
        os.close(fd)
        raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


def _atomic_write_json_in_dir(dir_fd: int, filename: str, payload: Any) -> None:
    """Atomically write JSON with O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW, 0600, fsync, replace."""
    try:
        existing = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise CronSymlinkError(errno.ELOOP, f"refusing to write through symlink: {filename}")
        if not stat.S_ISREG(existing.st_mode):
            raise CronStoreError(f"refusing to overwrite non-regular file: {filename}")

    data = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_name = f".{filename[:120]}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_fd = -1
    tmp_created = False
    try:
        tmp_fd = os.open(tmp_name, _WRITE_FLAGS, 0o600, dir_fd=dir_fd)
        tmp_created = True
        _write_all(tmp_fd, data)
        os.fchmod(tmp_fd, 0o600)
        os.fsync(tmp_fd)
        os.close(tmp_fd)
        tmp_fd = -1

        try:
            latest = os.lstat(filename, dir_fd=dir_fd)
        except FileNotFoundError:
            latest = None
        if latest is not None and stat.S_ISLNK(latest.st_mode):
            raise CronSymlinkError(errno.ELOOP, f"refusing to replace symlink: {filename}")

        os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_created = False
        os.fsync(dir_fd)
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _read_json_in_dir(dir_fd: int, filename: str) -> Any | None:
    """Read JSON from ``filename`` inside ``dir_fd``, rejecting symlinks and non-regular files."""
    try:
        st = os.lstat(filename, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink file: {filename}")
    if not stat.S_ISREG(st.st_mode):
        raise CronStoreError(f"refusing non-regular file: {filename}")

    try:
        fd = os.open(filename, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise CronSymlinkError(errno.ELOOP, f"refusing symlink file: {filename}") from exc
        raise
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise CronStoreError(f"refusing non-regular file: {filename}")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return json.loads(b"".join(chunks).decode("utf-8"))
    finally:
        os.close(fd)


class CronStore:
    """Durable 0700/0600 store for cron schedules, atomic claims, and bounded history."""

    def __init__(self, state_dir: str | Path, *, max_history: int = DEFAULT_MAX_HISTORY) -> None:
        if isinstance(max_history, bool) or not isinstance(max_history, int) or max_history < 1:
            raise CronStoreError("max_history must be a positive integer")
        self._state_dir = Path(state_dir)
        self.max_history = max_history
        self._lock = threading.RLock()
        self._ensure_layout()

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def claims_dir(self) -> Path:
        return self._state_dir / "claims"

    @property
    def history_dir(self) -> Path:
        return self._state_dir / "history"

    @property
    def deliveries_dir(self) -> Path:
        return self._state_dir / "deliveries"

    def _ensure_layout(self) -> None:
        root_fd = _open_dir_nofollow(self._state_dir, create=True, mode=0o700)
        try:
            for sub in ("claims", "history", "deliveries"):
                sub_fd = _ensure_subdir_nofollow(root_fd, sub, mode=0o700)
                os.close(sub_fd)
        finally:
            os.close(root_fd)

    def _open_root_fd(self) -> int:
        return _open_dir_nofollow(self._state_dir, create=False, mode=0o700)

    def _open_subdir_fd(self, name: str) -> int:
        root_fd = self._open_root_fd()
        try:
            return _ensure_subdir_nofollow(root_fd, name, mode=0o700)
        finally:
            os.close(root_fd)

    def is_scheduler_enabled(self) -> bool:
        """Return global scheduler flag (defaults to ``False``)."""
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                data = _read_json_in_dir(root_fd, "scheduler.json")
            finally:
                os.close(root_fd)
            if not isinstance(data, dict):
                return False
            return bool(data.get("scheduler_enabled", False))

    def set_scheduler_enabled(self, enabled: bool) -> bool:
        """Persist global scheduler enabled/disabled flag atomically (0600)."""
        if type(enabled) is not bool:
            raise CronStoreError("scheduler_enabled must be a bool")
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                _atomic_write_json_in_dir(
                    root_fd,
                    "scheduler.json",
                    {"scheduler_enabled": enabled, "updated_at_utc": _now_utc_iso()},
                )
            finally:
                os.close(root_fd)
            return enabled

    def _load_jobs_map_unlocked(self, root_fd: int) -> dict[str, dict[str, Any]]:
        data = _read_json_in_dir(root_fd, "jobs.json")
        if data is None:
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict):
            raise CronStoreError("corrupt jobs.json: expected object with 'jobs' mapping")
        return dict(data["jobs"])

    def _dict_to_job(self, raw: Mapping[str, Any]) -> CronJob:
        return CronJob(
            job_id=validate_job_id(str(raw["job_id"])),
            enabled=bool(raw.get("enabled", False)),
            paused=bool(raw.get("paused", False)),
            rrule=str(raw.get("rrule", "FREQ=DAILY")),
            timezone=str(raw.get("timezone", "UTC")),
            at=raw.get("at"),
            catch_up=str(raw.get("catch_up", "none")),
            catch_up_window_seconds=raw.get("catch_up_window_seconds"),
            prompt=str(raw.get("prompt", "")),
            command=raw.get("command"),
            check_script=raw.get("check_script"),
            check_timeout_seconds=raw.get("check_timeout_seconds"),
            delivery=str(raw.get("delivery", "local")),
            telegram_key_file=raw.get("telegram_key_file"),
            seconds=raw.get("seconds"),
            steps=raw.get("steps"),
            metadata=dict(raw.get("metadata") or {}),
            created_at_utc=str(raw.get("created_at_utc", "")),
            updated_at_utc=str(raw.get("updated_at_utc", "")),
            focus_wait=bool(raw.get("focus_wait", False)),
            preset=raw.get("preset"),
        )

    def save_job(self, job: CronJob | Mapping[str, Any]) -> CronJob:
        """Validate and atomically persist a cron job definition (rejecting secrets & A20 violations)."""
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
                candidate_id = job.job_id if isinstance(job, CronJob) else str(job.get("job_id", ""))
                existing_raw = jobs_map.get(candidate_id) if candidate_id in jobs_map else None
                existing = self._dict_to_job(existing_raw) if isinstance(existing_raw, Mapping) else None
                normalized = _normalize_job_input(job, existing=existing)
                jobs_map[normalized.job_id] = normalized.to_dict()
                _atomic_write_json_in_dir(root_fd, "jobs.json", {"version": 1, "jobs": jobs_map})
                return normalized
            finally:
                os.close(root_fd)

    def get_job(self, job_id: str) -> CronJob | None:
        """Fetch a persisted job by validated ``job_id``."""
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
            finally:
                os.close(root_fd)
            raw = jobs_map.get(valid_id)
            if not isinstance(raw, Mapping):
                return None
            return self._dict_to_job(raw)

    def list_jobs(self, *, enabled_only: bool = False) -> list[CronJob]:
        """List persisted jobs sorted by ``job_id``."""
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
            finally:
                os.close(root_fd)
            jobs = [self._dict_to_job(raw) for raw in jobs_map.values() if isinstance(raw, Mapping)]
            if enabled_only:
                jobs = [j for j in jobs if j.enabled]
            jobs.sort(key=lambda j: j.job_id)
            return jobs

    def set_job_enabled(self, job_id: str, enabled: bool) -> CronJob:
        """Enable or disable a registered job atomically (does not unpause a paused job)."""
        if type(enabled) is not bool:
            raise CronStoreError("enabled must be a bool")
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
                raw = jobs_map.get(valid_id)
                if not isinstance(raw, Mapping):
                    raise CronJobNotFoundError(f"cron job not found: {valid_id}")
                updated_dict = dict(raw)
                updated_dict["enabled"] = enabled
                updated_dict["updated_at_utc"] = _now_utc_iso()
                updated_job = _normalize_job_input(updated_dict, existing=self._dict_to_job(raw))
                jobs_map[valid_id] = updated_job.to_dict()
                _atomic_write_json_in_dir(root_fd, "jobs.json", {"version": 1, "jobs": jobs_map})
                return updated_job
            finally:
                os.close(root_fd)

    def pause_job(self, job_id: str) -> CronJob:
        """Pause a registered job atomically; paused jobs cannot execute until explicitly resumed."""
        return self._set_job_paused(job_id, True)

    def resume_job(self, job_id: str) -> CronJob:
        """Explicitly resume a paused job atomically."""
        return self._set_job_paused(job_id, False)

    def _set_job_paused(self, job_id: str, paused: bool) -> CronJob:
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
                raw = jobs_map.get(valid_id)
                if not isinstance(raw, Mapping):
                    raise CronJobNotFoundError(f"cron job not found: {valid_id}")
                updated_dict = dict(raw)
                updated_dict["paused"] = paused
                updated_dict["updated_at_utc"] = _now_utc_iso()
                updated_job = _normalize_job_input(updated_dict, existing=self._dict_to_job(raw))
                jobs_map[valid_id] = updated_job.to_dict()
                _atomic_write_json_in_dir(root_fd, "jobs.json", {"version": 1, "jobs": jobs_map})
                return updated_job
            finally:
                os.close(root_fd)

    def delete_job(self, job_id: str) -> bool:
        """Delete a job from the registry if present."""
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                jobs_map = self._load_jobs_map_unlocked(root_fd)
                if valid_id not in jobs_map:
                    return False
                del jobs_map[valid_id]
                _atomic_write_json_in_dir(root_fd, "jobs.json", {"version": 1, "jobs": jobs_map})
                return True
            finally:
                os.close(root_fd)

    def claim_occurrence(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
        *,
        worker_id: str | None = None,
        respect_enabled: bool = False,
        lease_seconds: int | None = None,
        reclaim_orphaned: bool = False,
        proc_root: str | Path = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> ClaimResult:
        """Atomically claim ``(job_id, scheduled_at_utc)`` via ``O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW``.

        Stores an ``execution_id`` / ``executionId`` lease-fencing token alongside
        ``owner_pid`` and ``owner_started_at`` (field 22 of ``/proc/<pid>/stat``)
        to guard against PID-reuse races. Paused jobs are always refused until
        explicitly resumed via ``resume_job``.
        """
        valid_id = validate_job_id(job_id)
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        norm_lease = _validate_positive_int(lease_seconds, "lease_seconds")
        claim_id, claim_filename = _slot_key(valid_id, canonical_ts)
        claim_path = self.claims_dir / claim_filename

        job = self.get_job(valid_id)
        if job is not None and job.paused:
            return ClaimResult(
                claimed=False,
                job_id=valid_id,
                scheduled_at_utc=canonical_ts,
                claim_id=claim_id,
                claim_path=None,
                reason="job_paused",
            )

        if respect_enabled:
            if not self.is_scheduler_enabled():
                return ClaimResult(
                    claimed=False,
                    job_id=valid_id,
                    scheduled_at_utc=canonical_ts,
                    claim_id=claim_id,
                    claim_path=None,
                    reason="scheduler_disabled",
                )
            if job is None:
                return ClaimResult(
                    claimed=False,
                    job_id=valid_id,
                    scheduled_at_utc=canonical_ts,
                    claim_id=claim_id,
                    claim_path=None,
                    reason="job_not_found",
                )
            if not job.enabled:
                return ClaimResult(
                    claimed=False,
                    job_id=valid_id,
                    scheduled_at_utc=canonical_ts,
                    claim_id=claim_id,
                    claim_path=None,
                    reason="job_disabled",
                )

        ident = current_process_identity(proc_root=proc_root)
        execution_id = uuid.uuid4().hex
        now_dt = _dt.datetime.now(_dt.timezone.utc)
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        lease_expires = (
            (now_dt + _dt.timedelta(seconds=norm_lease)).strftime("%Y-%m-%dT%H:%M:%SZ")
            if norm_lease is not None
            else None
        )

        claims_fd = self._open_subdir_fd("claims")
        fd = -1
        try:
            try:
                fd = os.open(claim_filename, _WRITE_FLAGS, 0o600, dir_fd=claims_fd)
            except FileExistsError:
                try:
                    st = os.lstat(claim_filename, dir_fd=claims_fd)
                except FileNotFoundError:
                    pass
                else:
                    if stat.S_ISLNK(st.st_mode):
                        raise CronSymlinkError(errno.ELOOP, f"refusing symlink claim: {claim_filename}")
                if reclaim_orphaned:
                    os.close(claims_fd)
                    claims_fd = -1
                    return self.reclaim_orphaned_claim(
                        valid_id,
                        canonical_ts,
                        worker_id=worker_id,
                        lease_seconds=norm_lease,
                        proc_root=proc_root,
                        pid_alive_fn=pid_alive_fn,
                    )
                return ClaimResult(
                    claimed=False,
                    job_id=valid_id,
                    scheduled_at_utc=canonical_ts,
                    claim_id=claim_id,
                    claim_path=claim_path,
                    reason="already_claimed",
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise CronSymlinkError(errno.ELOOP, f"refusing symlink claim: {claim_filename}") from exc
                raise

            payload: dict[str, Any] = {
                "claim_id": claim_id,
                "execution_id": execution_id,
                "executionId": execution_id,
                "job_id": valid_id,
                "scheduled_at_utc": canonical_ts,
                "claimed_at_utc": now_iso,
                "lease_updated_at_utc": now_iso,
                "lease_expires_at_utc": lease_expires,
                "owner_pid": ident.pid,
                "owner_started_at": ident.owner_started_at,
                "worker_id": _scrub_text(worker_id) if worker_id is not None else None,
                "status": "running",
            }
            encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            _write_all(fd, encoded)
            os.fchmod(fd, 0o600)
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.fsync(claims_fd)
            return ClaimResult(
                claimed=True,
                job_id=valid_id,
                scheduled_at_utc=canonical_ts,
                claim_id=claim_id,
                claim_path=claim_path,
                reason="claimed",
                execution_id=execution_id,
                owner_pid=ident.pid,
                owner_started_at=ident.owner_started_at,
            )
        finally:
            if fd >= 0:
                os.close(fd)
            if claims_fd >= 0:
                os.close(claims_fd)

    def read_claim(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
    ) -> dict[str, Any] | None:
        """Read persisted claim metadata for ``(job_id, scheduled_at_utc)`` if present."""
        valid_id = validate_job_id(job_id)
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        _, claim_filename = _slot_key(valid_id, canonical_ts)
        with self._lock:
            claims_fd = self._open_subdir_fd("claims")
            try:
                data = _read_json_in_dir(claims_fd, claim_filename)
            finally:
                os.close(claims_fd)
        return dict(data) if isinstance(data, dict) else None

    def reclaim_orphaned_claim(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
        *,
        worker_id: str | None = None,
        lease_seconds: int | None = None,
        proc_root: str | Path = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> ClaimResult:
        """Reclaim an orphaned active claim only if its owner process is dead or PID-reused."""
        valid_id = validate_job_id(job_id)
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        norm_lease = _validate_positive_int(lease_seconds, "lease_seconds")
        claim_id, claim_filename = _slot_key(valid_id, canonical_ts)
        claim_path = self.claims_dir / claim_filename

        with self._lock:
            claims_fd = self._open_subdir_fd("claims")
            try:
                existing = _read_json_in_dir(claims_fd, claim_filename)
                if not isinstance(existing, dict):
                    return ClaimResult(
                        claimed=False,
                        job_id=valid_id,
                        scheduled_at_utc=canonical_ts,
                        claim_id=claim_id,
                        claim_path=None,
                        reason="claim_not_found",
                    )
                if existing.get("status") not in _ACTIVE_CLAIM_STATUSES:
                    return ClaimResult(
                        claimed=False,
                        job_id=valid_id,
                        scheduled_at_utc=canonical_ts,
                        claim_id=claim_id,
                        claim_path=claim_path,
                        reason="already_terminal",
                    )
                owner_pid = existing.get("owner_pid")
                owner_started_at = existing.get("owner_started_at")
                if is_same_process_alive(
                    owner_pid,
                    owner_started_at,
                    proc_root=proc_root,
                    pid_alive_fn=pid_alive_fn,
                ):
                    return ClaimResult(
                        claimed=False,
                        job_id=valid_id,
                        scheduled_at_utc=canonical_ts,
                        claim_id=claim_id,
                        claim_path=claim_path,
                        reason="owner_alive",
                    )

                ident = current_process_identity(proc_root=proc_root)
                new_execution_id = uuid.uuid4().hex
                now_dt = _dt.datetime.now(_dt.timezone.utc)
                now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                lease_expires = (
                    (now_dt + _dt.timedelta(seconds=norm_lease)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    if norm_lease is not None
                    else None
                )
                reclaimed_payload = dict(existing)
                reclaimed_payload.update(
                    {
                        "execution_id": new_execution_id,
                        "executionId": new_execution_id,
                        "previous_execution_id": existing.get("execution_id"),
                        "reclaimed_from_pid": owner_pid,
                        "reclaimed_from_started_at": owner_started_at,
                        "reclaimed_pid_reused": is_pid_reused(
                            owner_pid,
                            owner_started_at,
                            proc_root=proc_root,
                            pid_alive_fn=pid_alive_fn,
                        ),
                        "reclaimed_at_utc": now_iso,
                        "lease_updated_at_utc": now_iso,
                        "lease_expires_at_utc": lease_expires,
                        "owner_pid": ident.pid,
                        "owner_started_at": ident.owner_started_at,
                        "worker_id": _scrub_text(worker_id) if worker_id is not None else existing.get("worker_id"),
                        "status": "running",
                    }
                )
                _atomic_write_json_in_dir(claims_fd, claim_filename, reclaimed_payload)
                return ClaimResult(
                    claimed=True,
                    job_id=valid_id,
                    scheduled_at_utc=canonical_ts,
                    claim_id=claim_id,
                    claim_path=claim_path,
                    reason="reclaimed",
                    execution_id=new_execution_id,
                    owner_pid=ident.pid,
                    owner_started_at=ident.owner_started_at,
                )
            finally:
                os.close(claims_fd)

    def _verify_active_execution_token(
        self,
        existing_claim: Any,
        execution_id: str,
    ) -> dict[str, Any]:
        if not isinstance(existing_claim, dict):
            raise CronClaimLostError("claim-lost: claim record not found")
        if existing_claim.get("status") not in _ACTIVE_CLAIM_STATUSES:
            raise CronClaimLostError(
                f"claim-lost: claim is no longer active (status={existing_claim.get('status')!r})"
            )
        current_token = existing_claim.get("execution_id") or existing_claim.get("executionId")
        if not execution_id or current_token != execution_id:
            raise CronClaimLostError("claim-lost: stale or mismatched execution_id")
        return existing_claim

    def renew_claim(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
        execution_id: str,
        *,
        lease_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Renew an active claim lease; raises ``CronClaimLostError`` on stale ``execution_id``."""
        valid_id = validate_job_id(job_id)
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        norm_lease = _validate_positive_int(lease_seconds, "lease_seconds")
        _, claim_filename = _slot_key(valid_id, canonical_ts)

        with self._lock:
            claims_fd = self._open_subdir_fd("claims")
            try:
                existing = _read_json_in_dir(claims_fd, claim_filename)
                claim = self._verify_active_execution_token(existing, execution_id)
                now_dt = _dt.datetime.now(_dt.timezone.utc)
                now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                updated = dict(claim)
                updated["lease_updated_at_utc"] = now_iso
                if norm_lease is not None:
                    updated["lease_expires_at_utc"] = (
                        now_dt + _dt.timedelta(seconds=norm_lease)
                    ).strftime("%Y-%m-%dT%H:%M:%SZ")
                _atomic_write_json_in_dir(claims_fd, claim_filename, updated)
                return updated
            finally:
                os.close(claims_fd)

    def update_claim(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
        execution_id: str,
        *,
        updates: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Update progress/metadata on an active claim; raises ``CronClaimLostError`` on stale token."""
        valid_id = validate_job_id(job_id)
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        _, claim_filename = _slot_key(valid_id, canonical_ts)

        merged: dict[str, Any] = {}
        if updates is not None:
            merged.update(updates)
        merged.update(kwargs)
        _reject_secrets(merged)
        protected = {"claim_id", "execution_id", "executionId", "job_id", "scheduled_at_utc", "status"}
        for key in protected:
            merged.pop(key, None)

        with self._lock:
            claims_fd = self._open_subdir_fd("claims")
            try:
                existing = _read_json_in_dir(claims_fd, claim_filename)
                claim = self._verify_active_execution_token(existing, execution_id)
                updated = dict(claim)
                updated.update(merged)
                updated["lease_updated_at_utc"] = _now_utc_iso()
                _atomic_write_json_in_dir(claims_fd, claim_filename, updated)
                return updated
            finally:
                os.close(claims_fd)

    def recover_running_claims(
        self,
        *,
        reason: str = "startup_recovery",
        proc_root: str | Path = "/proc",
        pid_alive_fn: Callable[[int], bool] | None = None,
        force: bool = False,
    ) -> list[CronHistoryEntry]:
        """Startup recovery pass: transition orphaned ``running`` claims to ``recovered`` without fake success."""
        recovered: list[CronHistoryEntry] = []
        with self._lock:
            claims_fd = self._open_subdir_fd("claims")
            try:
                filenames = sorted(
                    name for name in os.listdir(claims_fd) if name.endswith(".json") and not name.startswith(".")
                )
                for filename in filenames:
                    claim = _read_json_in_dir(claims_fd, filename)
                    if not isinstance(claim, dict):
                        continue
                    if claim.get("status") not in _ACTIVE_CLAIM_STATUSES:
                        continue
                    owner_pid = claim.get("owner_pid")
                    owner_started_at = claim.get("owner_started_at")
                    if not force and is_same_process_alive(
                        owner_pid,
                        owner_started_at,
                        proc_root=proc_root,
                        pid_alive_fn=pid_alive_fn,
                    ):
                        continue

                    job_id = str(claim.get("job_id", ""))
                    scheduled_at_utc = str(claim.get("scheduled_at_utc", ""))
                    claim_id = str(claim.get("claim_id") or "")
                    if not job_id or not scheduled_at_utc:
                        continue

                    now_iso = _now_utc_iso()
                    updated = dict(claim)
                    updated["previous_execution_id"] = claim.get("execution_id") or claim.get("executionId")
                    updated["execution_id"] = None
                    updated["executionId"] = None
                    updated["status"] = "recovered"
                    updated["recovered_at_utc"] = now_iso
                    updated["recovery_reason"] = _scrub_text(reason)
                    updated["recovered_pid_reused"] = is_pid_reused(
                        owner_pid,
                        owner_started_at,
                        proc_root=proc_root,
                        pid_alive_fn=pid_alive_fn,
                    )
                    _atomic_write_json_in_dir(claims_fd, filename, updated)

                    entry = self._append_history_unlocked(
                        CronHistoryEntry(
                            job_id=validate_job_id(job_id),
                            scheduled_at_utc=normalize_utc_timestamp(scheduled_at_utc),
                            status="recovered",
                            summary=_scrub_text(f"recovered interrupted task ({reason})"),
                            error="interrupted_recovered",
                            seconds=None,
                            steps=None,
                            claim_id=claim_id or None,
                            delivery_status=None,
                            recorded_at_utc=now_iso,
                        )
                    )
                    recovered.append(entry)
            finally:
                os.close(claims_fd)
        return recovered

    def _append_history_unlocked(self, entry: CronHistoryEntry) -> CronHistoryEntry:
        history_fd = self._open_subdir_fd("history")
        try:
            job_hist_file = f"{entry.job_id}.json"
            job_entries = self._read_history_list_unlocked(history_fd, job_hist_file)
            job_entries.append(entry.to_dict())
            job_entries = job_entries[-self.max_history :]
            _atomic_write_json_in_dir(history_fd, job_hist_file, {"version": 1, "entries": job_entries})

            index_entries = self._read_history_list_unlocked(history_fd, "index.json")
            index_entries.append(entry.to_dict())
            index_entries = index_entries[-self.max_history :]
            _atomic_write_json_in_dir(history_fd, "index.json", {"version": 1, "entries": index_entries})
        finally:
            os.close(history_fd)
        return entry

    def complete_occurrence(
        self,
        job_id: str,
        scheduled_at_utc: str | _dt.datetime,
        status: str,
        *,
        summary: str = "",
        error: str | None = None,
        seconds: float | int | None = None,
        steps: int | None = None,
        claim_id: str | None = None,
        execution_id: str | None = None,
        delivery_status: str | None = None,
        turn_id: str | None = None,
    ) -> CronHistoryEntry:
        """Record occurrence outcome and update bounded history (with optional ``execution_id`` fencing
        and idempotent ``turn_id`` A20 step/seconds accounting)."""
        valid_id = validate_job_id(job_id)
        if status not in VALID_OCCURRENCE_STATUSES:
            raise CronStoreError(f"invalid occurrence status: {status!r}")
        canonical_ts = normalize_utc_timestamp(scheduled_at_utc)
        norm_seconds = _validate_non_negative_metric(seconds, "seconds", allow_float=True)
        norm_steps = _validate_non_negative_metric(steps, "steps", allow_float=False)
        clean_turn_id: str | None = None
        if turn_id is not None:
            clean_turn_id = str(turn_id).strip()
            if not clean_turn_id:
                raise CronStoreError("turn_id must be a non-empty string when provided")

        slot_claim_id, claim_filename = _slot_key(valid_id, canonical_ts)
        effective_claim_id = claim_id or slot_claim_id
        clean_summary = _scrub_text(summary)
        clean_error = _scrub_text(error) if error is not None else None
        recorded_at = _now_utc_iso()

        with self._lock:
            counted_seconds = float(norm_seconds) if norm_seconds is not None else None
            counted_steps = int(norm_steps) if norm_steps is not None else None
            if clean_turn_id is not None:
                acct = self._record_turn_accounting_unlocked(
                    valid_id,
                    clean_turn_id,
                    steps=int(norm_steps or 0),
                    seconds=float(norm_seconds or 0.0),
                )
                if acct.duplicate:
                    counted_steps = 0
                    counted_seconds = 0.0

            entry = CronHistoryEntry(
                job_id=valid_id,
                scheduled_at_utc=canonical_ts,
                status=status,
                summary=clean_summary,
                error=clean_error,
                seconds=counted_seconds,
                steps=counted_steps,
                claim_id=effective_claim_id,
                delivery_status=str(delivery_status) if delivery_status is not None else None,
                recorded_at_utc=recorded_at,
                turn_id=clean_turn_id,
            )

            if status != "skipped_disabled":
                claims_fd = self._open_subdir_fd("claims")
                try:
                    existing_claim = _read_json_in_dir(claims_fd, claim_filename)
                    if execution_id is not None:
                        claim = self._verify_active_execution_token(existing_claim, execution_id)
                        claim = dict(claim)
                        claim["status"] = status
                        claim["finished_at_utc"] = recorded_at
                        _atomic_write_json_in_dir(claims_fd, claim_filename, claim)
                    elif isinstance(existing_claim, dict):
                        existing_claim["status"] = status
                        existing_claim["finished_at_utc"] = recorded_at
                        _atomic_write_json_in_dir(claims_fd, claim_filename, existing_claim)
                finally:
                    os.close(claims_fd)

            self._append_history_unlocked(entry)

        return entry

    def _record_turn_accounting_unlocked(
        self,
        job_id: str,
        turn_id: str,
        *,
        steps: int,
        seconds: float,
    ) -> TurnAccountingResult:
        root_fd = self._open_root_fd()
        try:
            raw = _read_json_in_dir(root_fd, "turn_accounting.json")
            if raw is None:
                doc: dict[str, Any] = {"version": 1, "jobs": {}}
            elif isinstance(raw, dict) and isinstance(raw.get("jobs"), dict):
                doc = {"version": 1, "jobs": dict(raw["jobs"])}
            else:
                raise CronStoreError("corrupt turn_accounting.json")

            job_rec_raw = doc["jobs"].get(job_id)
            if isinstance(job_rec_raw, Mapping):
                turns = dict(job_rec_raw.get("turns") or {})
                total_steps = int(job_rec_raw.get("total_steps") or 0)
                total_seconds = float(job_rec_raw.get("total_seconds") or 0.0)
            else:
                turns = {}
                total_steps = 0
                total_seconds = 0.0

            if turn_id in turns:
                return TurnAccountingResult(
                    job_id=job_id,
                    turn_id=turn_id,
                    duplicate=True,
                    added_steps=0,
                    added_seconds=0.0,
                    total_steps=total_steps,
                    total_seconds=total_seconds,
                )

            turns[turn_id] = {
                "steps": int(steps),
                "seconds": float(seconds),
                "recorded_at_utc": _now_utc_iso(),
            }
            total_steps += int(steps)
            total_seconds += float(seconds)
            doc["jobs"][job_id] = {
                "total_steps": total_steps,
                "total_seconds": total_seconds,
                "turns": turns,
            }
            _atomic_write_json_in_dir(root_fd, "turn_accounting.json", doc)
            return TurnAccountingResult(
                job_id=job_id,
                turn_id=turn_id,
                duplicate=False,
                added_steps=int(steps),
                added_seconds=float(seconds),
                total_steps=total_steps,
                total_seconds=total_seconds,
            )
        finally:
            os.close(root_fd)

    def record_turn_accounting(
        self,
        job_id: str,
        turn_id: str,
        *,
        steps: int = 0,
        seconds: float | int = 0.0,
    ) -> TurnAccountingResult:
        """Idempotently account A20 steps/seconds for `(job_id, turn_id)` so retries never double-count."""
        valid_id = validate_job_id(job_id)
        clean_turn_id = str(turn_id or "").strip()
        if not clean_turn_id:
            raise CronStoreError("turn_id must be a non-empty string")
        norm_steps = _validate_non_negative_metric(steps, "steps", allow_float=False)
        norm_seconds = _validate_non_negative_metric(seconds, "seconds", allow_float=True)
        with self._lock:
            return self._record_turn_accounting_unlocked(
                valid_id,
                clean_turn_id,
                steps=int(norm_steps or 0),
                seconds=float(norm_seconds or 0.0),
            )

    def get_turn_accounting(self, job_id: str) -> dict[str, Any]:
        """Return persisted idempotent A20 accounting totals and recorded `turn_id`s for `job_id`."""
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                raw = _read_json_in_dir(root_fd, "turn_accounting.json")
            finally:
                os.close(root_fd)
        jobs_map = raw.get("jobs") if isinstance(raw, dict) and isinstance(raw.get("jobs"), dict) else {}
        rec = jobs_map.get(valid_id)
        if not isinstance(rec, Mapping):
            return {"job_id": valid_id, "total_steps": 0, "total_seconds": 0.0, "turn_ids": []}
        turns = rec.get("turns") if isinstance(rec.get("turns"), Mapping) else {}
        return {
            "job_id": valid_id,
            "total_steps": int(rec.get("total_steps") or 0),
            "total_seconds": float(rec.get("total_seconds") or 0.0),
            "turn_ids": sorted(str(k) for k in turns),
        }

    def get_focus_watermark(self, job_id: str) -> str | None:
        """Return the last persisted `focus_wait` signal watermark for `job_id`, or `None`."""
        valid_id = validate_job_id(job_id)
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                raw = _read_json_in_dir(root_fd, "watermarks.json")
            finally:
                os.close(root_fd)
        if not isinstance(raw, dict) or not isinstance(raw.get("watermarks"), dict):
            return None
        val = raw["watermarks"].get(valid_id)
        return str(val) if val is not None else None

    def set_focus_watermark(self, job_id: str, watermark: str) -> str:
        """Atomically persist the `focus_wait` signal watermark for `job_id`."""
        valid_id = validate_job_id(job_id)
        clean_wm = str(watermark or "").strip()
        if not clean_wm:
            raise CronStoreError("watermark must be a non-empty string")
        _reject_secrets(clean_wm, path="$.watermark")
        with self._lock:
            root_fd = self._open_root_fd()
            try:
                raw = _read_json_in_dir(root_fd, "watermarks.json")
                if raw is None:
                    watermarks: dict[str, str] = {}
                elif isinstance(raw, dict) and isinstance(raw.get("watermarks"), dict):
                    watermarks = {str(k): str(v) for k, v in raw["watermarks"].items()}
                else:
                    raise CronStoreError("corrupt watermarks.json")
                watermarks[valid_id] = clean_wm
                _atomic_write_json_in_dir(
                    root_fd,
                    "watermarks.json",
                    {"version": 1, "watermarks": watermarks, "updated_at_utc": _now_utc_iso()},
                )
            finally:
                os.close(root_fd)
        return clean_wm

    def _read_history_list_unlocked(self, history_fd: int, filename: str) -> list[dict[str, Any]]:
        data = _read_json_in_dir(history_fd, filename)
        if data is None:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise CronStoreError(f"corrupt history file {filename}: expected object with 'entries' list")
        return [dict(item) for item in data["entries"] if isinstance(item, Mapping)]

    def _dict_to_history(self, raw: Mapping[str, Any]) -> CronHistoryEntry:
        return CronHistoryEntry(
            job_id=validate_job_id(str(raw["job_id"])),
            scheduled_at_utc=str(raw["scheduled_at_utc"]),
            status=str(raw["status"]),
            summary=str(raw.get("summary", "")),
            error=raw.get("error"),
            seconds=raw.get("seconds"),
            steps=raw.get("steps"),
            claim_id=raw.get("claim_id"),
            delivery_status=raw.get("delivery_status"),
            recorded_at_utc=str(raw.get("recorded_at_utc", "")),
            turn_id=raw.get("turn_id"),
        )

    def list_history(
        self,
        job_id: str | None = None,
        *,
        limit: int | None = None,
        newest_first: bool = True,
    ) -> list[CronHistoryEntry]:
        """Return bounded history entries (optionally filtered by ``job_id``)."""
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise CronStoreError("limit must be a non-negative integer")
        filename = f"{validate_job_id(job_id)}.json" if job_id is not None else "index.json"
        with self._lock:
            history_fd = self._open_subdir_fd("history")
            try:
                raw_entries = self._read_history_list_unlocked(history_fd, filename)
            finally:
                os.close(history_fd)
        entries = [self._dict_to_history(item) for item in raw_entries]
        if newest_first:
            entries.reverse()
        if limit is not None:
            entries = entries[:limit]
        return entries


def _build_telegram_notifier(key_file: str | os.PathLike[str]) -> TelegramNotifier:
    path = Path(key_file)
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink telegram key_file: {path}")
    return TelegramNotifier(str(path))


class CronDeliveryDispatcher:
    """Delivers cron execution results to ``local`` (0600 receipts + callback) and ``telegram``."""

    def __init__(
        self,
        store: CronStore,
        *,
        notifier: Notifier | None = None,
        telegram_key_file: str | os.PathLike[str] | None = None,
        local_handler: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.store = store
        self._local_handler = local_handler
        self._telegram_key_file = str(telegram_key_file) if telegram_key_file is not None else None
        if notifier is not None:
            self._notifier: Notifier | None = notifier
        elif self._telegram_key_file is not None:
            self._notifier = _build_telegram_notifier(self._telegram_key_file)
        else:
            self._notifier = None

    def dispatch(
        self,
        job_id: str,
        scheduled_at: str | _dt.datetime,
        status: str,
        *,
        summary: str = "",
        seconds: float | int | None = None,
        steps: int | None = None,
        channel: str | None = None,
        telegram_key_file: str | os.PathLike[str] | None = None,
    ) -> DeliveryResult:
        """Dispatch structured cron outcome to ``local``, ``telegram``, or ``both``."""
        valid_id = validate_job_id(job_id)
        if status not in VALID_OCCURRENCE_STATUSES:
            raise CronStoreError(f"invalid occurrence status: {status!r}")
        canonical_ts = normalize_utc_timestamp(scheduled_at)
        norm_seconds = _validate_non_negative_metric(seconds, "seconds", allow_float=True)
        norm_steps = _validate_non_negative_metric(steps, "steps", allow_float=False)
        clean_summary = _scrub_text(summary)

        job = self.store.get_job(valid_id)
        target_channel = channel if channel is not None else (job.delivery if job is not None else "local")
        if target_channel not in VALID_DELIVERY_CHANNELS:
            raise CronStoreError(f"unsupported delivery channel: {target_channel!r}")

        if target_channel == "local":
            return self._dispatch_local(valid_id, canonical_ts, status, clean_summary, norm_seconds, norm_steps)
        if target_channel == "telegram":
            key_path = telegram_key_file if telegram_key_file is not None else (
                job.telegram_key_file if job is not None else None
            )
            return self._dispatch_telegram(
                valid_id, canonical_ts, status, clean_summary, norm_seconds, norm_steps, key_file=key_path
            )

        local_res = self._dispatch_local(valid_id, canonical_ts, status, clean_summary, norm_seconds, norm_steps)
        key_path = telegram_key_file if telegram_key_file is not None else (
            job.telegram_key_file if job is not None else None
        )
        tg_res = self._dispatch_telegram(
            valid_id, canonical_ts, status, clean_summary, norm_seconds, norm_steps, key_file=key_path
        )
        errors = [err for err in (local_res.error, tg_res.error) if err]
        return DeliveryResult(
            ok=local_res.ok and tg_res.ok,
            channel="both",
            job_id=valid_id,
            scheduled_at=canonical_ts,
            receipt_path=local_res.receipt_path,
            error="; ".join(errors) if errors else None,
        )

    def _dispatch_local(
        self,
        job_id: str,
        scheduled_at: str,
        status: str,
        summary: str,
        seconds: float | int | None,
        steps: int | None,
    ) -> DeliveryResult:
        payload: dict[str, Any] = {
            "job_id": job_id,
            "scheduled_at": scheduled_at,
            "status": status,
            "summary": summary,
            "seconds": float(seconds) if seconds is not None else None,
            "steps": int(steps) if steps is not None else None,
        }
        _, receipt_filename = _slot_key(job_id, scheduled_at)
        receipt_path = self.store.deliveries_dir / receipt_filename
        deliveries_fd = self.store._open_subdir_fd("deliveries")
        try:
            _atomic_write_json_in_dir(deliveries_fd, receipt_filename, payload)
        finally:
            os.close(deliveries_fd)

        if self._local_handler is not None:
            try:
                self._local_handler(dict(payload))
            except Exception as exc:  # noqa: BLE001 — callback failure returns DeliveryResult(ok=False)
                return DeliveryResult(
                    ok=False,
                    channel="local",
                    job_id=job_id,
                    scheduled_at=scheduled_at,
                    receipt_path=receipt_path,
                    error=_scrub_text(f"{type(exc).__name__}: {exc}"),
                )

        return DeliveryResult(
            ok=True,
            channel="local",
            job_id=job_id,
            scheduled_at=scheduled_at,
            receipt_path=receipt_path,
            error=None,
        )

    def _dispatch_telegram(
        self,
        job_id: str,
        scheduled_at: str,
        status: str,
        summary: str,
        seconds: float | int | None,
        steps: int | None,
        *,
        key_file: str | os.PathLike[str] | None = None,
    ) -> DeliveryResult:
        notifier = self._notifier
        if notifier is None:
            resolved_key = key_file if key_file is not None else self._telegram_key_file
            if resolved_key is None:
                return DeliveryResult(
                    ok=False,
                    channel="telegram",
                    job_id=job_id,
                    scheduled_at=scheduled_at,
                    receipt_path=None,
                    error="telegram notifier is not configured",
                )
            try:
                notifier = _build_telegram_notifier(resolved_key)
            except Exception as exc:  # noqa: BLE001 — never expose token or crash dispatcher
                return DeliveryResult(
                    ok=False,
                    channel="telegram",
                    job_id=job_id,
                    scheduled_at=scheduled_at,
                    receipt_path=None,
                    error=_scrub_text(f"{type(exc).__name__}: {exc}"),
                )

        lines = [
            f"cron: {job_id}",
            f"scheduled_at: {scheduled_at}",
            f"status: {status}",
        ]
        if seconds is not None or steps is not None:
            lines.append(f"metrics: seconds={seconds}, steps={steps}")
        if summary:
            lines.append(f"summary: {public_safe_text(summary)}")
        message = _scrub_text("\n".join(lines))

        try:
            sent = bool(notifier.send(message))
        except Exception as exc:  # noqa: BLE001 — token could appear in transport exception; redact and return False
            return DeliveryResult(
                ok=False,
                channel="telegram",
                job_id=job_id,
                scheduled_at=scheduled_at,
                receipt_path=None,
                error=_scrub_text(f"{type(exc).__name__}: {exc}"),
            )

        return DeliveryResult(
            ok=sent,
            channel="telegram",
            job_id=job_id,
            scheduled_at=scheduled_at,
            receipt_path=None,
            error=None if sent else "telegram delivery returned False",
        )


__all__ = [
    "ClaimResult",
    "CronClaimLostError",
    "CronDeliveryDispatcher",
    "CronHistoryEntry",
    "CronJob",
    "CronJobNotFoundError",
    "CronPresetViolationError",
    "CronSecretError",
    "CronStore",
    "CronStoreError",
    "CronSymlinkError",
    "DEFAULT_MAX_HISTORY",
    "DeliveryResult",
    "JOB_ID_PATTERN",
    "L1PresetPolicy",
    "L1_PRESET_POLICIES",
    "TurnAccountingResult",
    "VALID_DELIVERY_CHANNELS",
    "VALID_L1_PRESETS",
    "VALID_OCCURRENCE_STATUSES",
    "check_l1_preset_action",
    "enforce_l1_preset_action",
    "get_l1_preset_policy",
    "normalize_utc_timestamp",
    "public_safe_text",
    "validate_job_id",
]
