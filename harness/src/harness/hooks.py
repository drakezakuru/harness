"""Runtime hooks and automatic loop detection.

The Desktop inspector reads .harness/hooks.json for display. Runtime hooks
are registered explicitly through HookEngine and it does not load that file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .atomic_write import atomic_write_text
from .execution import run_bounded
from .safety import redact
from .ttsr import DEFAULT_TTSR_RETRY_CAP, TtsrEngine, TtsrInterrupt, TtsrRule, TtsrStreamSession

HookEvent = Literal[
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
    "Stop",
    "SessionEnd",
    "PermissionRequest",
    "Interrupt",
    "PermissionResult",
]
VALID_HOOK_EVENTS: tuple[HookEvent, ...] = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "Notification",
    "SubagentStart",
    "SubagentStop",
    "PreCompact",
    "Stop",
    "SessionEnd",
    "PermissionRequest",
    "Interrupt",
    "PermissionResult",
)
PERMISSION_RESULT_OUTCOMES: tuple[str, ...] = ("granted", "denied", "cancelled")
_TOOL_MATCHER_EVENTS: frozenset[str] = frozenset({
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "PermissionResult",
})
STOP_HOOK_CONTINUATION_CAP = 8
CLOSE_HOOK_BUDGET_MS = 5000
DEFAULT_ASYNC_WAIT_WINDOW_S = 5.0
_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SYSTEMROOT")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SCRIPT_INTERPRETERS = ("python", "python3", "sh", "bash", "zsh", "dash", "node")

_LOOP_GUARD_PATTERNS = re.compile(
    r"(заеб\w*|по кругу|опять та же|снова та же|одно и то же|зациклил\w*|не слушает|"
    r"going in circles|same error again|stuck in a loop|stop repeating|wtf|ffs)",
    re.IGNORECASE,
)


def _clean_hook_env() -> dict[str, str]:
    """Minimal allowlisted env for hook subprocesses (never leaks HARNESS_OWNER_PASSWORD or host secrets)."""
    return {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}


@dataclass(frozen=True)
class HookResult:
    allow: bool = True
    decision: str = "allow"  # allow | deny | block | ask | continue
    reason: str = ""
    additional_context: str = ""
    updated_input: dict[str, Any] | None = None
    continue_processing: bool = True
    stop_reason: str = ""


def _sanitize_key_segment(value: str | None, *, default: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return default
    # Keep keys single-line and unambiguously colon-delimited (v1:<Event>:<matcher>:<hash16>).
    return raw.replace(":", "_").replace("\r", "").replace("\n", "")


def _handler_identity(handler: Callable[..., Any] | None) -> str | None:
    if handler is None:
        return None
    mod = getattr(handler, "__module__", "") or ""
    qual = getattr(handler, "__qualname__", None) or getattr(handler, "__name__", type(handler).__name__)
    return f"{mod}.{qual}" if mod else str(qual)


def compute_hook_key(
    *,
    event: str,
    matcher: str | None = None,
    command: Sequence[str] | str | None = None,
    script_path: Path | str | None = None,
    expected_sha256: str | None = None,
    handler: Callable[..., Any] | None = None,
    url: str | None = None,
    name: str | None = None,
) -> str:
    """H08-S01-01: Stable content-addressed hook key `v1:<Event>:<matcher>:<hash16>`.

    Deterministic SHA-256 prefix over the canonical hook definition. Intentionally
    excludes runtime/mutable fields such as `enabled` so disabling a broken hook
    preserves its key.
    """
    norm_event = str(event) if isinstance(event, str) and event.strip() else "unknown"
    norm_matcher = matcher if isinstance(matcher, str) and matcher.strip() else "*"
    if isinstance(command, str):
        norm_command: list[str] | None = [command]
    elif isinstance(command, Sequence) and not isinstance(command, (bytes, bytearray)):
        norm_command = [str(part) for part in command]
    else:
        norm_command = None
    norm_script = str(script_path) if script_path is not None and str(script_path) else None
    handler_id = _handler_identity(handler)
    canonical: dict[str, Any] = {
        "v": 1,
        "event": norm_event,
        "matcher": norm_matcher,
        "command": norm_command,
        "script_path": norm_script,
        "expected_sha256": str(expected_sha256) if expected_sha256 else None,
        "handler": handler_id,
        "url": str(url) if url else None,
    }
    # Disambiguate lambdas or broken entries that have no command/script/handler target.
    if (norm_command is None and norm_script is None and handler_id is None) or (
        handler_id is not None and "<lambda>" in handler_id
    ):
        canonical["name"] = str(name or "")
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    hash16 = hashlib.sha256(payload).hexdigest()[:16]
    seg_event = _sanitize_key_segment(norm_event, default="unknown")
    seg_matcher = _sanitize_key_segment(norm_matcher, default="*")
    return f"v1:{seg_event}:{seg_matcher}:{hash16}"


def hook_key_from_dict(entry: Mapping[str, Any], *, fallback_name: str = "") -> str:
    """Compute a stable `v1:<Event>:<matcher>:<hash16>` key from a `.harness/hooks.json` entry."""
    raw_event = entry.get("event")
    event = raw_event if isinstance(raw_event, str) else "unknown"
    raw_matcher = entry.get("matcher")
    matcher = raw_matcher if isinstance(raw_matcher, str) else None
    raw_cmd = entry.get("command")
    cmd: Sequence[str] | str | None = raw_cmd if isinstance(raw_cmd, (list, tuple, str)) else None
    raw_script = entry.get("script_path")
    script = raw_script if isinstance(raw_script, str) else None
    raw_sha = entry.get("expected_sha256")
    sha = raw_sha if isinstance(raw_sha, str) else None
    raw_url = entry.get("url")
    url = raw_url if isinstance(raw_url, str) else None
    raw_name = entry.get("name", entry.get("id", fallback_name))
    name = raw_name if isinstance(raw_name, str) else fallback_name
    return compute_hook_key(
        event=event,
        matcher=matcher,
        command=cmd,
        script_path=script,
        expected_sha256=sha,
        url=url,
        name=name,
    )


@dataclass
class HookRegistration:
    event: HookEvent
    name: str
    matcher: str | None = None
    handler: Callable[[dict[str, Any]], HookResult | dict[str, Any] | None] | None = None
    command: list[str] | None = None
    timeout_s: float = 10.0
    expected_sha256: str | None = None
    script_path: Path | None = None
    url: str | None = None  # rejected per D28
    _compiled: re.Pattern[str] | None = field(default=None, init=False, repr=False)

    @property
    def hook_key(self) -> str:
        return compute_hook_key(
            event=self.event,
            matcher=self.matcher,
            command=self.command,
            script_path=self.script_path,
            expected_sha256=self.expected_sha256,
            handler=self.handler,
            url=self.url,
            name=self.name,
        )

    def matches(self, tool_name: str | None) -> bool:
        if self.matcher is None or self.matcher == "*":
            return True
        if not tool_name:
            return False
        if self._compiled is None:
            self._compiled = re.compile(f"^(?:{self.matcher})$")
        return bool(self._compiled.match(tool_name))


def loop_guard_user_prompt_hook(payload: dict[str, Any]) -> HookResult:
    """Проверка зацикливания на `UserPromptSubmit`: при признаках зацикливания/раздражения
    требует обязательный self-audit шаг перед следующим действием.
    """
    prompt = str(payload.get("prompt") or "")
    repeated_errors = int(payload.get("repeated_errors") or 0)
    if repeated_errors >= 2 or _LOOP_GUARD_PATTERNS.search(prompt):
        return HookResult(
            allow=True,
            decision="allow",
            additional_context=(
                "[LOOP GUARD TRIGGERED] Обнаружены признаки зацикливания или раздражения пользователя. "
                "Остановись, кратко сформулируй: (1) какая гипотеза провалилась, (2) что именно ты не проверил фактом, "
                "(3) какой принципиально иной шаг сделаешь сейчас."
            ),
        )
    return HookResult(allow=True)


def _parse_hook_output(raw: HookResult | dict[str, Any] | str | None, exit_code: int = 0, stderr: str = "") -> HookResult:
    if isinstance(raw, HookResult):
        return raw
    if exit_code == 2:
        return HookResult(allow=False, decision="deny", reason=stderr.strip() or "blocked by hook (exit 2)")
    if exit_code != 0:
        return HookResult(allow=False, decision="deny", reason=stderr.strip() or f"hook failed (exit {exit_code})")
    if raw is None:
        return HookResult(allow=True)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return HookResult(allow=True)
        if text.startswith("{"):
            try:
                raw = json.loads(text)
            except json.JSONDecodeError:
                return HookResult(allow=True, additional_context=text)
        else:
            return HookResult(allow=True, additional_context=text)
    if not isinstance(raw, dict):
        return HookResult(allow=True)

    specific = raw.get("hookSpecificOutput") if isinstance(raw.get("hookSpecificOutput"), dict) else {}
    perm = specific.get("permissionDecision")
    decision = str(perm or raw.get("decision") or "allow")
    reason = str(specific.get("permissionDecisionReason") or raw.get("reason") or raw.get("stopReason") or "")
    cont = raw.get("continue", True)
    add_ctx = str(specific.get("additionalContext") or raw.get("additionalContext") or raw.get("context") or "")
    updated = specific.get("updatedInput") if isinstance(specific.get("updatedInput"), dict) else None
    allow = decision not in ("deny", "block") and bool(cont)
    return HookResult(
        allow=allow,
        decision=decision,
        reason=reason,
        additional_context=add_ctx,
        updated_input=updated,
        continue_processing=bool(cont),
        stop_reason=str(raw.get("stopReason") or ""),
    )


def verify_hook_trust(config_path: Path, trusted_sha256: str | None) -> str:
    """Verify sha256 of a project hook definition file; raises ValueError if untrusted or tampered."""
    raw = config_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if not trusted_sha256 or digest != trusted_sha256:
        raise ValueError(f"hook config not trusted (sha256={digest})")
    return digest


# ---- H08-S02-06: Background hook duration observer --------------------------


@dataclass(frozen=True)
class HookDurationObservation:
    """Censored or completed duration observation for an async hook.

    Contains only safe structural metadata (hook_key, redacted hook_name, event,
    exited flag, duration in seconds) — never raw env vars, payloads, or secrets.
    """

    hook_key: str
    hook_name: str
    event: str
    exited: bool
    duration_s: float
    wait_window_s: float
    observed_at: float
    censored: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "hook_key": self.hook_key,
            "hook_name": redact(self.hook_name),
            "event": self.event,
            "exited": self.exited,
            "censored": self.censored,
            "duration_s": round(max(0.0, self.duration_s), 6),
            "wait_window_s": round(self.wait_window_s, 6),
            "observed_at": round(self.observed_at, 6),
        }


@dataclass
class _ActiveAsyncHook:
    run_id: str
    hook_key: str
    hook_name: str
    event: str
    started_at: float
    wait_window_s: float
    censored_recorded: bool = False
    timer: threading.Timer | None = None


class HookRuntimeObserver:
    """H08-S02-06: Observes async hook durations and records censored observations
    (`exited=False`) when a background hook exceeds the configured wait window.
    """

    def __init__(
        self,
        *,
        wait_window_s: float = DEFAULT_ASYNC_WAIT_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        on_observation: Callable[[HookDurationObservation], None] | None = None,
        enable_timers: bool = True,
    ) -> None:
        if isinstance(wait_window_s, bool) or not isinstance(wait_window_s, (int, float)) or not math.isfinite(wait_window_s) or wait_window_s <= 0:
            raise ValueError("wait_window_s must be a positive finite number")
        self._wait_window_s = float(wait_window_s)
        self._clock = clock
        self._wall_clock = wall_clock
        self._on_observation = on_observation
        self._enable_timers = enable_timers
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveAsyncHook] = {}
        self._observations: list[HookDurationObservation] = []

    @property
    def wait_window_s(self) -> float:
        return self._wait_window_s

    def track_async(
        self,
        *,
        hook_key: str,
        event: str,
        hook_name: str = "",
        wait_window_s: float | None = None,
    ) -> str:
        window = self._wait_window_s if wait_window_s is None else float(wait_window_s)
        if not math.isfinite(window) or window <= 0:
            raise ValueError("wait_window_s must be a positive finite number")
        run_id = uuid.uuid4().hex
        entry = _ActiveAsyncHook(
            run_id=run_id,
            hook_key=str(hook_key),
            hook_name=redact(str(hook_name)),
            event=str(event),
            started_at=self._clock(),
            wait_window_s=window,
        )
        with self._lock:
            self._active[run_id] = entry
            if self._enable_timers:
                timer = threading.Timer(window, self._record_censored_by_id, args=(run_id,))
                timer.daemon = True
                entry.timer = timer
                timer.start()
        return run_id

    def _build_censored_locked(self, entry: _ActiveAsyncHook) -> HookDurationObservation:
        elapsed = max(0.0, self._clock() - entry.started_at)
        obs = HookDurationObservation(
            hook_key=entry.hook_key,
            hook_name=entry.hook_name,
            event=entry.event,
            exited=False,
            duration_s=elapsed,
            wait_window_s=entry.wait_window_s,
            observed_at=self._wall_clock(),
            censored=True,
        )
        entry.censored_recorded = True
        self._observations.append(obs)
        return obs

    def _emit_callback(self, obs: HookDurationObservation) -> None:
        if self._on_observation is not None:
            try:
                self._on_observation(obs)
            except Exception:  # noqa: BLE001 — observer telemetry must never crash hook runner
                pass

    def _record_censored_by_id(self, run_id: str) -> None:
        obs: HookDurationObservation | None = None
        with self._lock:
            entry = self._active.get(run_id)
            if entry is None or entry.censored_recorded:
                return
            obs = self._build_censored_locked(entry)
        if obs is not None:
            self._emit_callback(obs)

    def check_overdue(self) -> list[HookDurationObservation]:
        """Synchronously inspect active async hooks against `clock()` and record
        censored observations for any hook that exceeded its wait window.
        """
        newly_recorded: list[HookDurationObservation] = []
        with self._lock:
            now = self._clock()
            for entry in self._active.values():
                if not entry.censored_recorded and (now - entry.started_at) >= entry.wait_window_s:
                    newly_recorded.append(self._build_censored_locked(entry))
        for obs in newly_recorded:
            self._emit_callback(obs)
        return newly_recorded

    def mark_finished(self, run_id: str) -> HookDurationObservation | None:
        with self._lock:
            entry = self._active.pop(run_id, None)
            if entry is None:
                return None
            if entry.timer is not None:
                entry.timer.cancel()
            elapsed = max(0.0, self._clock() - entry.started_at)
            obs = HookDurationObservation(
                hook_key=entry.hook_key,
                hook_name=entry.hook_name,
                event=entry.event,
                exited=True,
                duration_s=elapsed,
                wait_window_s=entry.wait_window_s,
                observed_at=self._wall_clock(),
                censored=False,
            )
            self._observations.append(obs)
            return obs

    def observations(self, *, censored_only: bool = False) -> list[HookDurationObservation]:
        with self._lock:
            if censored_only:
                return [obs for obs in self._observations if obs.censored]
            return list(self._observations)

    def hung_hooks(self) -> list[HookDurationObservation]:
        """Return censored (`exited=False`) observations for async hooks that exceeded wait window."""
        return self.observations(censored_only=True)

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def summary(self) -> dict[str, Any]:
        self.check_overdue()
        censored = self.hung_hooks()
        return {
            "wait_window_s": self._wait_window_s,
            "active_count": self.active_count(),
            "censored_count": len(censored),
            "hung": [obs.to_dict() for obs in censored],
        }

    def close(self) -> None:
        with self._lock:
            for entry in self._active.values():
                if entry.timer is not None:
                    entry.timer.cancel()
            self._active.clear()


# ---- H08-S06-11: Session-start immutable guardrail script snapshot ----------


@dataclass(frozen=True)
class SnapshottedScript:
    original_path: Path
    snapshot_path: Path
    sha256: str
    mode: int


def _safe_snapshot_filename(source_path: Path, digest: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", source_path.name).strip("._") or "hook_script"
    return f"{digest[:16]}-{cleaned}"


def _detect_command_script(command: Sequence[str] | None) -> Path | None:
    if not command:
        return None
    first = command[0]
    if len(command) >= 2 and Path(first).name in _SCRIPT_INTERPRETERS and not command[1].startswith("-"):
        cand = Path(command[1])
        try:
            info = cand.lstat()
        except OSError:
            return None
        if stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            return cand
    if "/" in first or first.startswith("."):
        cand = Path(first)
        try:
            info = cand.lstat()
        except OSError:
            return None
        if stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            return cand
    return None


class GuardrailSnapshot:
    """H08-S06-11: Snapshots user hook/validator scripts at session start into an
    isolated private directory (`<session>/guardrails/`, mode 0700) with 0600/0700
    permissions so mid-session tampering cannot alter or disable validation scripts.
    """

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = Path(session_dir)
        self.guardrails_dir = self.session_dir / "guardrails"
        self._ensure_private_dir()
        self._by_original: dict[Path, SnapshottedScript] = {}

    def _ensure_private_dir(self) -> None:
        self.session_dir.mkdir(parents=True, exist_ok=True)
        try:
            info = self.guardrails_dir.lstat()
        except FileNotFoundError:
            self.guardrails_dir.mkdir(mode=0o700, exist_ok=False)
            os.chmod(self.guardrails_dir, 0o700)
            return
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"guardrails path is not a private directory: {self.guardrails_dir}")
        os.chmod(self.guardrails_dir, 0o700)

    def snapshot_script(
        self,
        source_path: Path,
        *,
        expected_sha256: str | None = None,
    ) -> SnapshottedScript:
        src = Path(source_path)
        try:
            info = src.lstat()
        except OSError as exc:
            raise ValueError(f"hook script unavailable: {src}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError(f"hook script must be a regular non-symlink file: {src}")
        raw = src.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if expected_sha256 is not None and digest != expected_sha256:
            raise ValueError(f"hook config not trusted (sha256={digest})")

        target_mode = 0o700 if (info.st_mode & stat.S_IXUSR) else 0o600
        dest = self.guardrails_dir / _safe_snapshot_filename(src, digest)
        # Write exclusively into private directory with strict user-only permissions.
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(dest, flags, target_mode)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
        except BaseException:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        os.chmod(dest, target_mode)

        snap = SnapshottedScript(
            original_path=src.resolve(),
            snapshot_path=dest.resolve(),
            sha256=digest,
            mode=target_mode,
        )
        self._by_original[snap.original_path] = snap
        return snap

    def verify_snapshot(self, entry: SnapshottedScript) -> str:
        try:
            info = entry.snapshot_path.lstat()
        except OSError as exc:
            raise ValueError(f"guardrail snapshot missing: {entry.snapshot_path}") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise ValueError(f"guardrail snapshot invalid file type: {entry.snapshot_path}")
        if (stat.S_IMODE(info.st_mode) & 0o077) != 0:
            raise ValueError(f"guardrail snapshot has insecure permissions: {oct(stat.S_IMODE(info.st_mode))}")
        return verify_hook_trust(entry.snapshot_path, entry.sha256)

    @staticmethod
    def rewrite_command(
        command: Sequence[str],
        entry: SnapshottedScript,
        *,
        declared_script_path: Path | None = None,
    ) -> list[str]:
        matches = {str(entry.original_path)}
        if declared_script_path is not None:
            matches.add(str(declared_script_path))
            try:
                matches.add(str(declared_script_path.resolve()))
            except OSError:
                pass
        rewritten: list[str] = []
        for arg in command:
            if arg in matches:
                rewritten.append(str(entry.snapshot_path))
            else:
                try:
                    resolved = str(Path(arg).resolve()) if ("/" in arg or arg.startswith(".")) else ""
                except OSError:
                    resolved = ""
                rewritten.append(str(entry.snapshot_path) if resolved and resolved in matches else arg)
        return rewritten


# ---- H08-S01-01: Hook diagnostics (`hooks doctor`) & `hooks disable` --------


@dataclass(frozen=True)
class HookDiagnosis:
    key: str
    name: str
    event: str
    matcher: str
    enabled: bool
    broken: bool
    status: str  # "ok" | "broken" | "disabled"
    issues: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "event": self.event,
            "matcher": self.matcher,
            "enabled": self.enabled,
            "broken": self.broken,
            "status": self.status,
            "issues": list(self.issues),
        }


def default_hooks_config_path(workdir: Path) -> Path:
    return Path(workdir) / ".harness" / "hooks.json"


def _load_hooks_document(hooks_path: Path) -> tuple[dict[str, Any], str, list[tuple[str, dict[str, Any]]]]:
    """Load `.harness/hooks.json` without executing any hooks.

    Returns `(root_obj, container_kind, [(name, entry_dict), ...])`.
    """
    raw_text = hooks_path.read_text(encoding="utf-8")
    obj = json.loads(raw_text)
    if not isinstance(obj, dict):
        raise ValueError("hooks.json must contain a JSON object")
    hooks = obj.get("hooks")
    if isinstance(hooks, list):
        rows: list[tuple[str, dict[str, Any]]] = []
        for idx, item in enumerate(hooks, 1):
            if not isinstance(item, dict):
                raise ValueError(f"hooks[{idx - 1}] must be an object")
            raw_name = item.get("name", item.get("id"))
            name = str(raw_name) if isinstance(raw_name, str) and raw_name.strip() else f"hook-{idx}"
            rows.append((name, item))
        return obj, "list", rows
    if isinstance(hooks, dict):
        rows = []
        for name, item in hooks.items():
            if not isinstance(item, dict):
                raise ValueError(f"hooks.{name} must be an object")
            rows.append((str(name), item))
        return obj, "dict", rows
    raise ValueError("hooks.json must contain a 'hooks' list or object")


def _diagnose_hook_entry(
    name: str,
    entry: Mapping[str, Any],
    *,
    workdir: Path,
) -> HookDiagnosis:
    issues: list[str] = []
    raw_event = entry.get("event")
    event = raw_event if isinstance(raw_event, str) and raw_event.strip() else "unknown"
    if not isinstance(raw_event, str) or raw_event not in VALID_HOOK_EVENTS:
        issues.append(f"invalid_event:{raw_event!r}")

    raw_matcher = entry.get("matcher")
    matcher = "*"
    if raw_matcher is not None:
        if not isinstance(raw_matcher, str):
            issues.append("invalid_matcher_type")
        else:
            matcher = raw_matcher.strip() or "*"
            if matcher != "*":
                try:
                    re.compile(f"^(?:{matcher})$")
                except re.error as exc:
                    issues.append(f"invalid_matcher_regex:{exc}")

    raw_enabled = entry.get("enabled", True)
    if type(raw_enabled) is not bool:
        issues.append("invalid_enabled_type")
        enabled = True
    else:
        enabled = raw_enabled

    if entry.get("url") is not None:
        issues.append("http_hook_forbidden_d28")

    raw_timeout = entry.get("timeout_s")
    if raw_timeout is not None:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or not math.isfinite(raw_timeout) or raw_timeout <= 0:
            issues.append("invalid_timeout_s")

    raw_cmd = entry.get("command")
    raw_script = entry.get("script_path")
    has_cmd = False
    if raw_cmd is not None:
        if isinstance(raw_cmd, str):
            cmd_parts = [raw_cmd] if raw_cmd.strip() else []
        elif isinstance(raw_cmd, list) and all(isinstance(p, str) for p in raw_cmd):
            cmd_parts = [p for p in raw_cmd if p]
        else:
            cmd_parts = []
            issues.append("invalid_command_type")
        if not cmd_parts:
            issues.append("empty_command")
        else:
            has_cmd = True
            exe = cmd_parts[0]
            if "/" in exe or "\\" in exe or exe.startswith("."):
                exe_path = Path(exe)
                if not exe_path.is_absolute():
                    exe_path = workdir / exe_path
                if not exe_path.exists():
                    issues.append(f"missing_executable:{exe}")
            elif shutil.which(exe) is None:
                issues.append(f"missing_executable:{exe}")

    resolved_script: Path | None = None
    if raw_script is not None:
        if not isinstance(raw_script, str) or not raw_script.strip():
            issues.append("invalid_script_path")
        else:
            cand = Path(raw_script)
            if not cand.is_absolute():
                cand = workdir / cand
            try:
                info = cand.lstat()
            except FileNotFoundError:
                issues.append(f"script_not_found:{raw_script}")
            except OSError:
                issues.append(f"script_unreadable:{raw_script}")
            else:
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    issues.append(f"script_not_regular:{raw_script}")
                else:
                    resolved_script = cand

    if not has_cmd and raw_script is None:
        issues.append("missing_command_or_script")

    raw_sha = entry.get("expected_sha256")
    if raw_sha is not None:
        if not isinstance(raw_sha, str) or not _SHA256_RE.fullmatch(raw_sha):
            issues.append("invalid_expected_sha256")
        elif resolved_script is not None:
            try:
                verify_hook_trust(resolved_script, raw_sha)
            except (OSError, ValueError):
                issues.append("sha256_mismatch")

    key = hook_key_from_dict(entry, fallback_name=name)
    broken = bool(issues)
    status = "disabled" if not enabled else ("broken" if broken else "ok")
    return HookDiagnosis(
        key=key,
        name=name,
        event=event,
        matcher=matcher,
        enabled=enabled,
        broken=broken,
        status=status,
        issues=tuple(issues),
    )


def diagnose_hooks_config(
    hooks_path: Path,
    *,
    workdir: Path | None = None,
    observer: HookRuntimeObserver | None = None,
) -> dict[str, Any]:
    """H08-S01-01: Read-only diagnostic inspection of `.harness/hooks.json`."""
    path = Path(hooks_path)
    base_dir = Path(workdir) if workdir is not None else (path.parent.parent if path.parent.name == ".harness" else path.parent)
    if not path.exists():
        report: dict[str, Any] = {
            "ok": True,
            "hooks_path": str(path),
            "exists": False,
            "total": 0,
            "healthy_count": 0,
            "broken_count": 0,
            "disabled_count": 0,
            "hooks": [],
        }
        if observer is not None:
            obs_summary = observer.summary()
            report["runtime_observer"] = obs_summary
            if obs_summary["censored_count"] > 0:
                report["ok"] = False
        return report

    _, _, rows = _load_hooks_document(path)
    diagnoses = [_diagnose_hook_entry(name, entry, workdir=base_dir) for name, entry in rows]
    broken_active = sum(1 for d in diagnoses if d.broken and d.enabled)
    healthy = sum(1 for d in diagnoses if not d.broken and d.enabled)
    disabled = sum(1 for d in diagnoses if not d.enabled)
    report = {
        "ok": broken_active == 0,
        "hooks_path": str(path),
        "exists": True,
        "total": len(diagnoses),
        "healthy_count": healthy,
        "broken_count": broken_active,
        "disabled_count": disabled,
        "hooks": [d.to_dict() for d in diagnoses],
    }
    if observer is not None:
        obs_summary = observer.summary()
        report["runtime_observer"] = obs_summary
        if obs_summary["censored_count"] > 0:
            report["ok"] = False
    return report


def disable_broken_hooks(
    hooks_path: Path,
    *,
    workdir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """H08-S01-01: Cleanly disable all broken enabled hooks in `.harness/hooks.json`."""
    path = Path(hooks_path)
    base_dir = Path(workdir) if workdir is not None else (path.parent.parent if path.parent.name == ".harness" else path.parent)
    if not path.exists():
        return {
            "ok": True,
            "hooks_path": str(path),
            "exists": False,
            "dry_run": dry_run,
            "changed": False,
            "disabled_keys": [],
            "disabled_count": 0,
            "already_disabled_broken": [],
            "healthy_count": 0,
        }

    doc, _, rows = _load_hooks_document(path)
    disabled_keys: list[str] = []
    already_disabled_broken: list[str] = []
    healthy_count = 0
    for name, entry in rows:
        diag = _diagnose_hook_entry(name, entry, workdir=base_dir)
        if diag.broken:
            if diag.enabled:
                entry["enabled"] = False
                disabled_keys.append(diag.key)
            else:
                already_disabled_broken.append(diag.key)
        elif diag.enabled:
            healthy_count += 1

    changed = bool(disabled_keys) and not dry_run
    if changed:
        atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "hooks_path": str(path),
        "exists": True,
        "dry_run": dry_run,
        "changed": changed,
        "disabled_keys": disabled_keys,
        "disabled_count": len(disabled_keys),
        "already_disabled_broken": already_disabled_broken,
        "healthy_count": healthy_count,
    }


def disable_hook_by_key(
    hooks_path: Path,
    hook_key: str,
    *,
    workdir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """H08-S01-01: Cleanly disable a specific hook in `.harness/hooks.json` by its `v1:...` key."""
    path = Path(hooks_path)
    base_dir = Path(workdir) if workdir is not None else (path.parent.parent if path.parent.name == ".harness" else path.parent)
    if not path.exists():
        raise FileNotFoundError(f"hooks config not found: {path}")

    doc, _, rows = _load_hooks_document(path)
    matched = False
    disabled_keys: list[str] = []
    for name, entry in rows:
        diag = _diagnose_hook_entry(name, entry, workdir=base_dir)
        if diag.key == hook_key:
            matched = True
            if diag.enabled:
                entry["enabled"] = False
                disabled_keys.append(diag.key)
    if not matched:
        raise KeyError(f"hook key not found: {hook_key}")

    changed = bool(disabled_keys) and not dry_run
    if changed:
        atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "hooks_path": str(path),
        "dry_run": dry_run,
        "changed": changed,
        "disabled_keys": disabled_keys,
        "disabled_count": len(disabled_keys),
    }


def ttsr_interrupt_to_hook_result(interrupt: TtsrInterrupt) -> HookResult:
    """Convert a `TtsrInterrupt` into a `HookResult` with injected context and retry signal."""
    return HookResult(
        allow=False,
        decision="block",
        reason=interrupt.reason,
        additional_context=interrupt.injected_context,
        continue_processing=interrupt.retry,
        stop_reason="" if interrupt.retry else "ttsr_retry_cap_reached",
    )


class HookEngine:
    """Движок хуков (14 событий, fail-closed command execution, per-agent_id stop cap,
    guardrail script snapshots, optional TTSR stream rules, and async duration observation).
    """

    def __init__(
        self,
        *,
        install_loop_guard: bool = True,
        stop_cap: int = STOP_HOOK_CONTINUATION_CAP,
        observer: HookRuntimeObserver | None = None,
        guardrail_session_dir: Path | None = None,
        ttsr_engine: TtsrEngine | None = None,
    ) -> None:
        self._hooks: dict[HookEvent, list[HookRegistration]] = {ev: [] for ev in VALID_HOOK_EVENTS}
        self._lock = threading.Lock()
        self._stop_cap = stop_cap
        self._stop_blocks_by_agent: dict[str, int] = {}
        self._observer = observer if observer is not None else HookRuntimeObserver()
        self._guardrail_snapshot: GuardrailSnapshot | None = (
            GuardrailSnapshot(guardrail_session_dir) if guardrail_session_dir is not None else None
        )
        self._snapshotted_scripts: dict[int, SnapshottedScript] = {}
        self._ttsr_engine: TtsrEngine | None = ttsr_engine
        if install_loop_guard:
            self.register("UserPromptSubmit", "prompt-self-audit", handler=loop_guard_user_prompt_hook)

    @property
    def observer(self) -> HookRuntimeObserver:
        return self._observer

    @property
    def guardrail_snapshot(self) -> GuardrailSnapshot | None:
        return self._guardrail_snapshot

    @property
    def ttsr_engine(self) -> TtsrEngine | None:
        return self._ttsr_engine

    def register_ttsr_rule(
        self,
        rule: TtsrRule,
        *,
        retry_cap: int = DEFAULT_TTSR_RETRY_CAP,
    ) -> TtsrRule:
        """Optionally register a lightweight TTSR stream rule on this HookEngine (H08-S05-07)."""
        with self._lock:
            if self._ttsr_engine is None:
                self._ttsr_engine = TtsrEngine(retry_cap=retry_cap)
            return self._ttsr_engine.register_rule(rule)

    def create_ttsr_session(self, *, retry_cap: int | None = None) -> TtsrStreamSession | None:
        """Create an incremental TTSR stream session if any TTSR rules are registered."""
        with self._lock:
            if self._ttsr_engine is None:
                return None
            return self._ttsr_engine.create_session(retry_cap=retry_cap)

    def _snapshot_registration_locked(self, reg: HookRegistration) -> SnapshottedScript | None:
        if self._guardrail_snapshot is None:
            return None
        target = reg.script_path if reg.script_path is not None else _detect_command_script(reg.command)
        if target is None:
            return None
        snap = self._guardrail_snapshot.snapshot_script(target, expected_sha256=reg.expected_sha256)
        self._snapshotted_scripts[id(reg)] = snap
        return snap

    def snapshot_guardrails(self, session_dir: Path) -> GuardrailSnapshot:
        """H08-S06-11: Snapshot all registered hook/validator scripts into `<session>/guardrails/`."""
        snapshot = GuardrailSnapshot(session_dir)
        with self._lock:
            self._guardrail_snapshot = snapshot
            self._snapshotted_scripts.clear()
            for regs in self._hooks.values():
                for reg in regs:
                    self._snapshot_registration_locked(reg)
        return snapshot

    def register(
        self,
        event: HookEvent,
        name: str,
        *,
        matcher: str | None = None,
        handler: Callable[[dict[str, Any]], HookResult | dict[str, Any] | None] | None = None,
        command: list[str] | None = None,
        timeout_s: float = 10.0,
        expected_sha256: str | None = None,
        script_path: Path | None = None,
        url: str | None = None,
    ) -> HookRegistration:
        if url is not None:
            raise ValueError("HTTP hooks are forbidden in v0.0.2 (D28)")
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        if handler is None and not command:
            raise ValueError("нужен handler или command")
        reg = HookRegistration(
            event=event,
            name=name,
            matcher=matcher,
            handler=handler,
            command=command,
            timeout_s=timeout_s,
            expected_sha256=expected_sha256,
            script_path=script_path,
        )
        with self._lock:
            if self._guardrail_snapshot is not None:
                self._snapshot_registration_locked(reg)
            self._hooks[event].append(reg)
        return reg

    def _run_registration(
        self,
        reg: HookRegistration,
        event: HookEvent,
        cur_payload: dict[str, Any],
        *,
        cwd: Path | None = None,
        eff_timeout: float | None = None,
    ) -> HookResult:
        with self._lock:
            snap = self._snapshotted_scripts.get(id(reg))
            guardrail = self._guardrail_snapshot

        if snap is not None and guardrail is not None:
            try:
                guardrail.verify_snapshot(snap)
            except (OSError, ValueError) as exc:
                return HookResult(allow=False, decision="deny", reason=f"untrusted hook {reg.name}: {exc}")
        elif reg.script_path is not None:
            try:
                verify_hook_trust(reg.script_path, reg.expected_sha256)
            except (OSError, ValueError) as exc:
                return HookResult(allow=False, decision="deny", reason=f"untrusted hook {reg.name}: {exc}")

        if reg.handler is not None:
            try:
                return _parse_hook_output(reg.handler(cur_payload))
            except Exception as exc:  # noqa: BLE001 — fail-closed on handler exception
                return HookResult(allow=False, decision="deny", reason=f"hook {reg.name} failed: {type(exc).__name__}")
        if reg.command:
            cmd = (
                GuardrailSnapshot.rewrite_command(reg.command, snap, declared_script_path=reg.script_path)
                if snap is not None
                else list(reg.command)
            )
            timeout = reg.timeout_s if eff_timeout is None else eff_timeout
            try:
                # S136-06: команда в своей сессии; по таймауту SIGKILL получает вся группа
                # процессов, а не только лидер (subprocess.run оставлял потомков сиротами).
                proc = run_bounded(
                    cmd,
                    input=json.dumps(cur_payload, ensure_ascii=False),
                    cwd=str(cwd) if cwd else None,
                    env=_clean_hook_env(),
                    timeout=timeout,
                )
                return _parse_hook_output(proc.stdout, exit_code=proc.returncode, stderr=proc.stderr)
            except (OSError, subprocess.SubprocessError) as exc:
                # B1: command hook errors/timeouts are strictly fail-closed
                return HookResult(allow=False, decision="deny", reason=f"hook {reg.name} failed: {type(exc).__name__}")
        return HookResult(allow=True)

    def dispatch_async(
        self,
        event: HookEvent,
        payload: dict[str, Any],
        *,
        cwd: Path | None = None,
        wait_window_s: float | None = None,
    ) -> list[threading.Thread]:
        """H08-S02-06: Dispatch matching hooks in background daemon threads tracked by
        `self.observer` so hung async hooks record censored observations after `wait_window_s`.
        """
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        tool_name = payload.get("tool_name")
        with self._lock:
            regs = list(self._hooks[event])

        threads: list[threading.Thread] = []
        for reg in regs:
            if event in _TOOL_MATCHER_EVENTS and not reg.matches(tool_name):
                continue
            cur_payload = {**payload, "hook_event_name": event}
            run_id = self._observer.track_async(
                hook_key=reg.hook_key,
                event=event,
                hook_name=reg.name,
                wait_window_s=wait_window_s,
            )

            def _worker(r: HookRegistration = reg, p: dict[str, Any] = cur_payload, rid: str = run_id) -> None:
                try:
                    self._run_registration(r, event, p, cwd=cwd)
                finally:
                    self._observer.mark_finished(rid)

            thread = threading.Thread(target=_worker, name=f"hook-async-{reg.name}", daemon=True)
            thread.start()
            threads.append(thread)
        return threads

    def dispatch(
        self,
        event: HookEvent,
        payload: dict[str, Any],
        *,
        cwd: Path | None = None,
        timeout_override_s: float | None = None,
    ) -> HookResult:
        return self.dispatch_with_budget(
            event,
            payload,
            budget_ms=int(timeout_override_s * 1000) if timeout_override_s is not None else None,
            cwd=cwd,
        )

    def dispatch_with_budget(
        self,
        event: HookEvent,
        payload: dict[str, Any],
        *,
        budget_ms: int | None = CLOSE_HOOK_BUDGET_MS,
        cwd: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> HookResult:
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        tool_name = payload.get("tool_name")
        agent_id = str(payload.get("agent_id") or "root")
        contexts: list[str] = []
        updated_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else None
        final_decision = "allow"
        final_allow = True
        final_reason = ""
        continue_proc = True
        stop_reason = ""
        started_at = clock()
        budget_s = (max(0, int(budget_ms)) / 1000.0) if budget_ms is not None else None

        with self._lock:
            regs = list(self._hooks[event])

        for reg in regs:
            if budget_s is not None and (clock() - started_at) >= budget_s:
                contexts.append(f"[hook budget exhausted after {budget_ms}ms]")
                break
            if event in _TOOL_MATCHER_EVENTS and not reg.matches(tool_name):
                continue

            cur_payload = {**payload, "hook_event_name": event}
            if updated_input is not None and event in ("PreToolUse", "PostToolUse"):
                cur_payload["tool_input"] = updated_input

            eff_timeout = reg.timeout_s
            if budget_s is not None:
                rem = max(0.01, budget_s - (clock() - started_at))
                eff_timeout = min(eff_timeout, rem)

            res = self._run_registration(reg, event, cur_payload, cwd=cwd, eff_timeout=eff_timeout)

            if res.additional_context:
                contexts.append(res.additional_context)
            if res.updated_input is not None:
                updated_input = res.updated_input
            if not res.continue_processing:
                continue_proc = False
                stop_reason = res.stop_reason or res.reason
            if not res.allow or res.decision in ("deny", "block"):
                final_allow = False
                final_decision = res.decision
                final_reason = res.reason or final_reason
                if event == "PreToolUse":
                    break
            elif res.decision == "ask" and final_allow:
                final_decision = "ask"
                final_reason = res.reason or final_reason

        with self._lock:
            if event == "Stop":
                if not final_allow or final_decision == "block":
                    count = self._stop_blocks_by_agent.get(agent_id, 0) + 1
                    self._stop_blocks_by_agent[agent_id] = count
                    if count > self._stop_cap:
                        final_allow = True
                        final_decision = "allow"
                        final_reason = "stop hook continuation cap reached"
                else:
                    self._stop_blocks_by_agent[agent_id] = 0
            elif event == "PostToolUse":
                self._stop_blocks_by_agent[agent_id] = 0

        return HookResult(
            allow=final_allow,
            decision=final_decision,
            reason=final_reason,
            additional_context="\n".join(contexts),
            updated_input=updated_input if updated_input != payload.get("tool_input") else None,
            continue_processing=continue_proc,
            stop_reason=stop_reason,
        )
