"""Independent MIT/stdlib cron tick orchestrator (S138-09, H08-S08-09, H08-S09-07, H08-S10-06, H08-S10-09)."""

from __future__ import annotations

import errno
import os
import re
import shlex
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .cron_schedule import (
    DEFAULT_GRACE_SECONDS,
    DEFAULT_MAX_CATCH_UP,
    CronSpec,
    CronValidationError,
    due_occurrences,
    parse_cron_spec,
)
from .cron_store import (
    L1_PRESET_POLICIES,
    VALID_L1_PRESETS,
    CronClaimLostError,
    CronDeliveryDispatcher,
    CronHistoryEntry,
    CronJob,
    CronPresetViolationError,
    CronStore,
    CronSymlinkError,
    L1PresetPolicy,
    TurnAccountingResult,
    check_l1_preset_action,
    enforce_l1_preset_action,
    get_l1_preset_policy,
    normalize_utc_timestamp,
    public_safe_text,
    validate_job_id,
)
from .safety import classify_shell_access, redact

TaskRunner = Callable[[dict[str, Any], datetime], tuple[bool, str]]

_ATTEMPTED_STATUSES = frozenset(
    {"completed", "failed", "skipped_check", "skipped_focus_wait", "alert", "refused"}
)

_L1_MUTATING_BINARIES = frozenset(
    {"rm", "rmdir", "mv", "cp", "chmod", "chown", "chgrp", "mkdir", "touch", "truncate", "dd", "tee", "ln", "install"}
)
_L1_MUTATING_GIT_SUBCMDS = frozenset(
    {"commit", "checkout", "switch", "reset", "rebase", "merge", "cherry-pick", "clean", "add", "rm", "mv", "stash", "tag", "branch"}
)

DEFAULT_CHECK_TIMEOUT_SECONDS = 10.0
DEFAULT_ETXTBSY_RETRIES = 4
DEFAULT_ETXTBSY_BACKOFF_SECONDS = 0.02

_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ash", "ksh", "mksh"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_SUBSHELL_SUBST_RE = re.compile(r"\$\(([^()]+)\)|`([^`]+)`")
_BRANCH_SAFE_RE = re.compile(r"[^A-Za-z0-9._/-]+")

_GH_READONLY_TOP = frozenset({"version", "help", "status", "search"})
_GH_READONLY_ACTIONS = frozenset({"view", "list", "ls", "status", "diff", "checks", "clone"})

_GIT_OPTS_WITH_ARG = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env"}
)
_GIT_FORBIDDEN_SUBCOMMANDS = frozenset({"push", "send-pack", "http-push"})

_NPM_LIKE_BINARIES = frozenset({"npm", "pnpm", "bun"})
_NPM_FORBIDDEN_SUBCOMMANDS = frozenset({"publish", "unpublish", "deprecate"})
_NPM_OPTS_WITH_ARG = frozenset({"--prefix", "--registry", "--userconfig", "--cache", "-C"})


class CronOutboundMutationError(ValueError):
    """Raised when an unattended cron command attempts an outbound mutating operation."""

    def __init__(self, reason: str, command: str) -> None:
        self.reason = reason
        self.command = redact(command)
        super().__init__(f"{reason}: {self.command}")


@dataclass(frozen=True)
class PreflightCheckResult:
    """Outcome of a preflight ``check`` script execution (H08-S09-07)."""

    outcome: Literal["run", "skip", "alert"]
    exit_code: int | None
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""
    attempts: int = 1
    error: str | None = None


@dataclass(frozen=True)
class TickOccurrence:
    """Outcome of a single claimed and processed cron occurrence."""

    job_id: str
    scheduled_at_utc: str
    status: str
    claim_id: str
    summary: str = ""
    error: str | None = None
    seconds: int | None = None
    steps: int | None = None
    delivery_channel: str = "local"
    delivery_ok: bool = True
    receipt_path: str | None = None
    delivery_error: str | None = None
    execution_id: str | None = None
    isolated_branch: str | None = None
    turn_id: str | None = None

    @property
    def executionId(self) -> str | None:
        return self.execution_id

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "scheduled_at_utc": self.scheduled_at_utc,
            "status": self.status,
            "claim_id": self.claim_id,
            "summary": self.summary,
            "error": self.error,
            "seconds": self.seconds,
            "steps": self.steps,
            "delivery_channel": self.delivery_channel,
            "delivery_ok": self.delivery_ok,
            "receipt_path": self.receipt_path,
            "delivery_error": self.delivery_error,
        }
        if self.execution_id is not None:
            out["execution_id"] = self.execution_id
            out["executionId"] = self.execution_id
        if self.isolated_branch is not None:
            out["isolated_branch"] = self.isolated_branch
        if self.turn_id is not None:
            out["turn_id"] = self.turn_id
        return out


@dataclass(frozen=True)
class TickReport:
    """Structured summary returned by a single ``run_cron_tick`` pass."""

    scheduler_enabled: bool
    now_utc: str
    executed: tuple[TickOccurrence, ...] = ()
    skipped_disabled: tuple[str, ...] = ()
    skipped_paused: tuple[str, ...] = ()
    skipped_claimed: tuple[tuple[str, str], ...] = ()
    skipped_check: tuple[tuple[str, str], ...] = ()
    alerts: tuple[TickOccurrence, ...] = ()
    recovered: tuple[CronHistoryEntry, ...] = ()
    errors: tuple[dict[str, str], ...] = ()
    skipped_focus_wait: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "scheduler_enabled": self.scheduler_enabled,
            "now_utc": self.now_utc,
            "executed": [item.to_dict() for item in self.executed],
            "skipped_disabled": list(self.skipped_disabled),
            "skipped_paused": list(self.skipped_paused),
            "skipped_claimed": [
                {"job_id": job_id, "scheduled_at_utc": ts}
                for job_id, ts in self.skipped_claimed
            ],
            "skipped_check": [
                {"job_id": job_id, "scheduled_at_utc": ts}
                for job_id, ts in self.skipped_check
            ],
            "skipped_focus_wait": [
                {"job_id": job_id, "scheduled_at_utc": ts}
                for job_id, ts in self.skipped_focus_wait
            ],
            "alerts": [item.to_dict() for item in self.alerts],
            "recovered": [item.to_dict() for item in self.recovered],
            "errors": [dict(err) for err in self.errors],
        }


def _parse_utc_datetime(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise CronValidationError("datetime.naive")
    return value.astimezone(timezone.utc)


def _parse_iso_utc(raw: str) -> datetime:
    normalized = normalize_utc_timestamp(raw)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized).astimezone(timezone.utc)


def job_to_cron_spec(job: CronJob) -> CronSpec:
    """Convert a persisted ``CronJob`` into a validated ``CronSpec``."""
    budget: dict[str, int] = {}
    if job.seconds is not None:
        budget["seconds"] = job.seconds
    if job.steps is not None:
        budget["steps"] = job.steps
    payload: dict[str, Any] = {
        "enabled": job.enabled,
        "rrule": job.rrule,
        "tzid": job.timezone,
        "budget": budget,
        "catch_up": job.catch_up,
        "delivery": "local" if job.delivery == "both" else job.delivery,
    }
    if job.at is not None:
        payload["at"] = job.at
    if job.catch_up_window_seconds is not None:
        payload["catch_up_window_seconds"] = job.catch_up_window_seconds
    return parse_cron_spec(payload)


def _last_attempted_run_utc(entries: list[CronHistoryEntry]) -> datetime | None:
    latest: datetime | None = None
    for entry in entries:
        if entry.status not in _ATTEMPTED_STATUSES:
            continue
        candidate = _parse_iso_utc(entry.scheduled_at_utc)
        if latest is None or candidate > latest:
            latest = candidate
    return latest


# ---------------------------------------------------------------------------
# H08-S09-07: Preflight check-script exit-code contract + ETXTBSY retry
# ---------------------------------------------------------------------------


def _resolve_check_argv(check_script: str | Path | Sequence[str]) -> list[str]:
    if isinstance(check_script, Path):
        return [str(check_script)]
    if isinstance(check_script, str):
        text = check_script.strip()
        if not text:
            raise ValueError("check_script must not be empty")
        if os.path.exists(text):
            return [text]
        return shlex.split(text)
    argv = [str(part) for part in check_script]
    if not argv:
        raise ValueError("check_script argv must not be empty")
    return argv


def run_preflight_check(
    check_script: str | Path | Sequence[str],
    *,
    timeout_seconds: float = DEFAULT_CHECK_TIMEOUT_SECONDS,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    etxtbsy_retries: int = DEFAULT_ETXTBSY_RETRIES,
    etxtbsy_backoff_seconds: float = DEFAULT_ETXTBSY_BACKOFF_SECONDS,
    subprocess_run: Callable[..., Any] | None = None,
) -> PreflightCheckResult:
    """Execute a preflight ``check`` script according to H08-S09-07 exit-code contract.

    Contract:
    - Exit ``0`` -> ``outcome="run"`` (proceed with tick).
    - Exit ``1`` -> ``outcome="skip"`` (silent skip; do not wake model or spend A20 steps/seconds).
    - Exit ``2+`` (or negative signal / timeout / execution error) -> ``outcome="alert"``.
    - Retries up to ``etxtbsy_retries`` times with bounded backoff on ``errno.ETXTBSY``.
    """
    argv = _resolve_check_argv(check_script)
    runner = subprocess_run if subprocess_run is not None else subprocess.run
    max_attempts = max(1, int(etxtbsy_retries) + 1)
    effective_cwd = os.path.realpath(str(cwd)) if cwd is not None else None
    effective_env = dict(env) if env is not None else None

    for attempt in range(1, max_attempts + 1):
        try:
            proc = runner(
                argv,
                cwd=effective_cwd,
                env=effective_env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except OSError as exc:
            if exc.errno == errno.ETXTBSY and attempt < max_attempts:
                if etxtbsy_backoff_seconds > 0:
                    time.sleep(min(0.25, etxtbsy_backoff_seconds * attempt))
                continue
            return PreflightCheckResult(
                outcome="alert",
                exit_code=None,
                timed_out=False,
                attempts=attempt,
                error=redact(f"preflight check exec error: {type(exc).__name__}: {exc}"),
            )
        except subprocess.TimeoutExpired as exc:
            return PreflightCheckResult(
                outcome="alert",
                exit_code=None,
                timed_out=True,
                stdout=redact(str(exc.stdout or "")),
                stderr=redact(str(exc.stderr or "")),
                attempts=attempt,
                error=f"preflight check timed out after {timeout_seconds}s",
            )

        rc = int(proc.returncode)
        stdout = redact(str(getattr(proc, "stdout", "") or ""))
        stderr = redact(str(getattr(proc, "stderr", "") or ""))
        if rc == 0:
            return PreflightCheckResult(
                outcome="run",
                exit_code=0,
                stdout=stdout,
                stderr=stderr,
                attempts=attempt,
            )
        if rc == 1:
            return PreflightCheckResult(
                outcome="skip",
                exit_code=1,
                stdout=stdout,
                stderr=stderr,
                attempts=attempt,
            )
        return PreflightCheckResult(
            outcome="alert",
            exit_code=rc,
            stdout=stdout,
            stderr=stderr,
            attempts=attempt,
            error=redact(stderr.strip() or f"preflight check alert (exit={rc})"),
        )

    return PreflightCheckResult(
        outcome="alert",
        exit_code=None,
        attempts=max_attempts,
        error="preflight check failed after ETXTBSY retries",
    )


# ---------------------------------------------------------------------------
# H08-S10-09: Hard refusal of outbound mutations + local branch + realpath/XDG
# ---------------------------------------------------------------------------


def _split_shell_segments(script: str) -> list[str]:
    """Split a shell command string on ``;``, ``&&``, ``||``, ``|``, and newlines outside quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(script)
    while i < n:
        ch = script[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
            if ch in ("&", "|"):
                if i + 1 < n and script[i + 1] == ch:
                    i += 2
                else:
                    i += 1
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _basename_lower(token: str) -> str:
    return os.path.basename(token).lower()


def _strip_prefix_wrappers(tokens: list[str]) -> list[str]:
    """Strip env vars and command wrappers (env, sudo, nice, timeout, nohup, command, exec, xargs)."""
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = _basename_lower(tok)
        if base == "env":
            idx += 1
            while idx < n:
                arg = tokens[idx]
                if arg == "--":
                    idx += 1
                    break
                if arg in ("-u", "-C", "--unset", "--chdir"):
                    idx += 2
                    continue
                if arg.startswith("-") or _ENV_ASSIGN_RE.match(arg):
                    idx += 1
                    continue
                break
            continue
        if base in ("command", "exec", "nohup"):
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if base == "nice":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-n", "--adjustment"):
                    idx += 2
                else:
                    idx += 1
            continue
        if base == "timeout":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-k", "-s", "--kill-after", "--signal"):
                    idx += 2
                else:
                    idx += 1
            if idx < n:
                idx += 1  # duration argument
            continue
        if base == "sudo":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-u", "-g", "-C", "-h", "-p", "-r", "-t"):
                    idx += 2
                else:
                    idx += 1
            continue
        if base == "xargs":
            idx += 1
            while idx < n and tokens[idx].startswith("-"):
                if tokens[idx] in ("-I", "-L", "-n", "-P", "-d", "-E", "-s"):
                    idx += 2
                else:
                    idx += 1
            continue
        break
    return tokens[idx:]


def _extract_shell_c_script(tokens: list[str]) -> str | None:
    """If ``tokens`` invokes ``sh/bash/zsh/dash -c <script>`` (including ``-lc``, ``-ec``), return ``<script>``."""
    if not tokens:
        return None
    if _basename_lower(tokens[0]) not in _SHELL_NAMES:
        return None
    i = 1
    n = len(tokens)
    while i < n:
        arg = tokens[i]
        if arg == "--":
            return None
        if arg == "-c":
            return tokens[i + 1] if i + 1 < n else None
        if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
            return tokens[i + 1] if i + 1 < n else None
        if arg in ("-o", "+o"):
            i += 2
            continue
        if arg.startswith("-") or arg.startswith("+"):
            i += 1
            continue
        return None
    return None


def _check_git_tokens(tokens: list[str]) -> str | None:
    i = 1
    n = len(tokens)
    while i < n:
        arg = tokens[i]
        if arg == "--":
            i += 1
            break
        if arg in _GIT_OPTS_WITH_ARG:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        subcmd = arg.lower()
        if subcmd in _GIT_FORBIDDEN_SUBCOMMANDS:
            return "refused:git_push"
        return None
    return None


def _check_gh_tokens(tokens: list[str]) -> str | None:
    positional: list[str] = []
    i = 1
    n = len(tokens)
    while i < n:
        arg = tokens[i]
        if arg in ("-h", "--help", "--version"):
            return None
        if arg in ("-R", "--repo", "--hostname"):
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        positional.append(arg.lower())
        if len(positional) >= 2:
            break
        i += 1

    if not positional:
        return None
    first = positional[0]
    if first == "api":
        return "refused:gh_api"
    if first in _GH_READONLY_TOP:
        return None
    if len(positional) >= 2 and positional[1] in _GH_READONLY_ACTIONS:
        if first == "auth":
            return "refused:gh_write"
        return None
    return "refused:gh_write"


def _check_package_publish_tokens(tokens: list[str]) -> str | None:
    base = _basename_lower(tokens[0])
    args = tokens[1:]

    # python -m twine upload / python3 -m poetry publish / python -m flit publish
    if base.startswith("python"):
        for idx, arg in enumerate(args):
            if arg == "-m" and idx + 1 < len(args):
                mod = args[idx + 1].lower()
                rest = [a.lower() for a in args[idx + 2 :] if not a.startswith("-")]
                if mod == "twine" and rest and rest[0] == "upload":
                    return "refused:package_publish"
                if mod in ("poetry", "flit", "hatch", "pdm", "maturin") and rest and rest[0] == "publish":
                    return "refused:package_publish"
        return None

    # npx <pkg> publish
    if base == "npx":
        pos = [a.lower() for a in args if not a.startswith("-")]
        if pos and pos[0] in ("npm", "pnpm", "yarn", "twine", "cargo", "poetry"):
            return _check_package_publish_tokens(pos)
        return None

    if base in _NPM_LIKE_BINARIES:
        i = 0
        pos: list[str] = []
        while i < len(args):
            a = args[i]
            if a in _NPM_OPTS_WITH_ARG:
                i += 2
                continue
            if a.startswith("-"):
                i += 1
                continue
            pos.append(a.lower())
            i += 1
        if not pos:
            return None
        if pos[0] in _NPM_FORBIDDEN_SUBCOMMANDS:
            return "refused:package_publish"
        if pos[0] == "dist-tag" and len(pos) >= 2 and pos[1] in ("add", "rm", "remove"):
            return "refused:package_publish"
        return None

    if base == "yarn":
        pos = [a.lower() for a in args if not a.startswith("-")]
        if not pos:
            return None
        if pos[0] == "publish":
            return "refused:package_publish"
        if pos[0] == "npm" and len(pos) >= 2 and pos[1] == "publish":
            return "refused:package_publish"
        return None

    if base == "twine":
        pos = [a.lower() for a in args if not a.startswith("-")]
        if pos and pos[0] == "upload":
            return "refused:package_publish"
        return None

    if base == "cargo":
        pos = [a.lower() for a in args if not a.startswith("-") and not a.startswith("+")]
        if pos and pos[0] in ("publish", "yank"):
            return "refused:package_publish"
        return None

    if base in ("poetry", "uv", "flit", "hatch", "pdm", "maturin"):
        pos = [a.lower() for a in args if not a.startswith("-")]
        if pos and pos[0] == "publish":
            return "refused:package_publish"
        return None

    if base == "gem":
        pos = [a.lower() for a in args if not a.startswith("-")]
        if pos and pos[0] in ("push", "yank"):
            return "refused:package_publish"
        return None

    if base == "dotnet":
        pos = [a.lower() for a in args if not a.startswith("-")]
        if len(pos) >= 2 and pos[0] == "nuget" and pos[1] == "push":
            return "refused:package_publish"
        return None

    if base in ("mvn", "mvnw"):
        pos = [a.lower() for a in args if not a.startswith("-")]
        if "deploy" in pos:
            return "refused:package_publish"
        return None

    if base in ("gradle", "gradlew"):
        pos = [a.lower() for a in args if not a.startswith("-")]
        if any(tok == "publish" or tok.startswith("publish") for tok in pos):
            return "refused:package_publish"
        return None

    return None


def _detect_tokens(tokens: list[str], *, depth: int = 0) -> str | None:
    if depth > 8 or not tokens:
        return None
    stripped = _strip_prefix_wrappers(tokens)
    if not stripped:
        return None

    shell_script = _extract_shell_c_script(stripped)
    if shell_script is not None:
        return _detect_script(shell_script, depth=depth + 1)

    base = _basename_lower(stripped[0])
    if base in ("git", "git.exe"):
        return _check_git_tokens(stripped)
    if base in ("gh", "gh.exe"):
        return _check_gh_tokens(stripped)
    return _check_package_publish_tokens(stripped)


def _detect_script(script: str, *, depth: int = 0) -> str | None:
    if depth > 8 or not script or not script.strip():
        return None

    # Inspect command substitutions $(...) and `...` recursively.
    for match in _SUBSHELL_SUBST_RE.finditer(script):
        inner = match.group(1) or match.group(2) or ""
        reason = _detect_script(inner, depth=depth + 1)
        if reason is not None:
            return reason

    for segment in _split_shell_segments(script):
        try:
            tokens = shlex.split(segment)
        except ValueError:
            tokens = segment.split()
        reason = _detect_tokens(tokens, depth=depth + 1)
        if reason is not None:
            return reason
    return None


def detect_outbound_mutation(command: str | Sequence[str]) -> str | None:
    """Return a refusal reason if ``command`` performs an outbound mutating op, else ``None``.

    Blocks ``git push``, write ``gh`` commands (including ``gh api``), and package
    publish/upload commands (``npm publish``, ``twine upload``, ``cargo publish``,
    ``poetry publish``, etc.), including when wrapped via ``env``, ``git -C``,
    ``sh -c``, ``bash -c``, pipelines, or command substitutions.
    """
    if isinstance(command, str):
        return _detect_script(command, depth=0)
    tokens = [str(part) for part in command]
    return _detect_tokens(tokens, depth=0)


def enforce_unattended_command_policy(command: str | Sequence[str]) -> None:
    """Raise ``CronOutboundMutationError`` if ``command`` violates unattended cron policy."""
    reason = detect_outbound_mutation(command)
    if reason is not None:
        cmd_str = command if isinstance(command, str) else shlex.join(str(p) for p in command)
        raise CronOutboundMutationError(reason, cmd_str)


def detect_l1_preset_command_violation(preset: str, command: str | Sequence[str]) -> str | None:
    """Return a refusal reason if ``command`` violates the L1 unattended cron ``preset``, else ``None``."""
    policy = get_l1_preset_policy(preset)
    outbound = detect_outbound_mutation(command)
    if outbound is not None and not policy.allow_outbound:
        return f"refused:preset_{policy.name}:{outbound}"
    if policy.allow_exec_mutating:
        return None

    segments: list[list[str]] = []
    if isinstance(command, str):
        if ">" in command:
            return f"refused:preset_{policy.name}:output_redirection"
        for seg in _split_shell_segments(command):
            try:
                toks = shlex.split(seg)
            except ValueError:
                toks = seg.split()
            if toks:
                segments.append(toks)
    else:
        toks = [str(part) for part in command]
        if toks:
            segments.append(toks)

    for toks in segments:
        stripped = _strip_prefix_wrappers(toks)
        if not stripped:
            continue
        shell_script = _extract_shell_c_script(stripped)
        if shell_script is not None:
            nested = detect_l1_preset_command_violation(preset, shell_script)
            if nested is not None:
                return nested
            continue
        base = _basename_lower(stripped[0])
        if base in _L1_MUTATING_BINARIES:
            return f"refused:preset_{policy.name}:mutating_binary:{base}"
        if base in ("git", "git.exe"):
            i = 1
            while i < len(stripped):
                arg = stripped[i]
                if arg == "--":
                    break
                if arg in _GIT_OPTS_WITH_ARG:
                    i += 2
                    continue
                if arg.startswith("-"):
                    i += 1
                    continue
                if arg.lower() in _L1_MUTATING_GIT_SUBCMDS:
                    return f"refused:preset_{policy.name}:mutating_git:{arg.lower()}"
                break
    cmd = command if isinstance(command, str) else shlex.join(str(part) for part in command)
    if not classify_shell_access(cmd).is_inspect:
        return f"refused:preset_{policy.name}:not_read_only"
    return None


def _ensure_private_dir(path: Path) -> str:
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink XDG directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise CronSymlinkError(errno.ELOOP, f"refusing symlink XDG directory: {path}")
    os.chmod(path, 0o700)
    return os.path.realpath(str(path))


def build_pinned_cron_env(
    workspace_dir: str | Path,
    state_dir: str | Path,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an unattended cron execution environment with pinned ``realpath`` and ``XDG_*`` dirs."""
    real_workspace = os.path.realpath(str(workspace_dir))
    real_state = os.path.realpath(str(state_dir))
    xdg_root = Path(real_state) / "xdg"
    _ensure_private_dir(xdg_root)
    xdg_config = _ensure_private_dir(xdg_root / "config")
    xdg_data = _ensure_private_dir(xdg_root / "data")
    xdg_cache = _ensure_private_dir(xdg_root / "cache")
    xdg_state = _ensure_private_dir(xdg_root / "state")

    env = dict(os.environ if base_env is None else base_env)
    env["PWD"] = real_workspace
    env["SQWIDIX_CRON_WORKSPACE"] = real_workspace
    env["SQWIDIX_CRON_STATE_DIR"] = real_state
    env["XDG_CONFIG_HOME"] = xdg_config
    env["XDG_DATA_HOME"] = xdg_data
    env["XDG_CACHE_HOME"] = xdg_cache
    env["XDG_STATE_HOME"] = xdg_state
    return env


def ensure_local_cron_branch(
    repo_dir: str | Path,
    job_id: str,
    *,
    run_id: str | None = None,
    branch_prefix: str = "cron/",
) -> str:
    """Isolate unattended cron changes into a local-only git branch (never pushes)."""
    valid_id = validate_job_id(job_id)
    real_repo = os.path.realpath(str(repo_dir))
    suffix = f"{valid_id}/{run_id}" if run_id else valid_id
    clean_prefix = branch_prefix.strip("/")
    raw_branch = f"{clean_prefix}/{suffix}" if clean_prefix else suffix
    branch_name = _BRANCH_SAFE_RE.sub("-", raw_branch).strip("/-")

    proc = subprocess.run(
        ["git", "-C", real_repo, "checkout", "-B", branch_name],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            redact(f"failed to isolate cron branch {branch_name!r}: {proc.stderr.strip() or proc.stdout.strip()}")
        )
    return branch_name


def recover_cron_startup(
    store: CronStore,
    *,
    reason: str = "startup_recovery",
    proc_root: str | Path = "/proc",
    pid_alive_fn: Callable[[int], bool] | None = None,
    force: bool = False,
) -> list[CronHistoryEntry]:
    """Explicit startup recovery pass transitioning orphaned ``running`` tasks to ``recovered``."""
    return store.recover_running_claims(
        reason=reason,
        proc_root=proc_root,
        pid_alive_fn=pid_alive_fn,
        force=force,
    )


def _execute_claimed(
    store: CronStore,
    job: CronJob,
    scheduled_at: datetime,
    claim_id: str,
    execution_id: str | None,
    dispatcher: CronDeliveryDispatcher,
    task_runner: TaskRunner | None,
    *,
    workspace_dir: str | Path | None = None,
    isolate_branch: bool = False,
    pinned_env: Mapping[str, str] | None = None,
    subprocess_run: Callable[..., Any] | None = None,
    signal_probe: Callable[[CronJob], str | None] | None = None,
    public_safe: bool = False,
) -> tuple[TickOccurrence, bool]:
    """Execute one claimed occurrence. Returns ``(occurrence, is_silent_skip)``."""
    canonical_ts = normalize_utc_timestamp(scheduled_at)

    # H08-S07-09: focus_wait skips tick with 0 A20 steps/seconds when no new signals/changes occurred.
    next_watermark: str | None = None
    if job.focus_wait:
        raw_wm = (
            signal_probe(job)
            if signal_probe is not None
            else job.metadata.get("signal_watermark")
        )
        cur_wm = str(raw_wm).strip() if raw_wm is not None else ""
        last_wm = store.get_focus_watermark(job.job_id)
        if not cur_wm or cur_wm == last_wm:
            try:
                entry = store.complete_occurrence(
                    job.job_id,
                    canonical_ts,
                    "skipped_focus_wait",
                    summary="",
                    error=None,
                    seconds=0,
                    steps=0,
                    claim_id=claim_id,
                    execution_id=execution_id,
                    delivery_status="skipped_focus_wait",
                )
            except CronClaimLostError:
                return (
                    TickOccurrence(
                        job_id=job.job_id,
                        scheduled_at_utc=canonical_ts,
                        status="claim_lost",
                        claim_id=claim_id,
                        error="claim-lost",
                        execution_id=execution_id,
                    ),
                    False,
                )
            return (
                TickOccurrence(
                    job_id=job.job_id,
                    scheduled_at_utc=entry.scheduled_at_utc,
                    status="skipped_focus_wait",
                    claim_id=claim_id,
                    summary="",
                    error=None,
                    seconds=0,
                    steps=0,
                    delivery_channel=job.delivery,
                    delivery_ok=True,
                    execution_id=execution_id,
                ),
                True,
            )
        next_watermark = cur_wm

    # H08-S09-07: Preflight check-script gate before waking model or spending A20 budget.
    check_script = job.check_script or (
        str(job.metadata["check_script"]) if job.metadata.get("check_script") else None
    )
    if check_script is not None:
        check_timeout = (
            job.check_timeout_seconds
            if job.check_timeout_seconds is not None
            else DEFAULT_CHECK_TIMEOUT_SECONDS
        )
        check_res = run_preflight_check(
            check_script,
            timeout_seconds=check_timeout,
            cwd=workspace_dir,
            env=pinned_env,
            subprocess_run=subprocess_run,
        )
        if check_res.outcome == "skip":
            try:
                entry = store.complete_occurrence(
                    job.job_id,
                    canonical_ts,
                    "skipped_check",
                    summary="",
                    error=None,
                    seconds=0,
                    steps=0,
                    claim_id=claim_id,
                    execution_id=execution_id,
                    delivery_status="skipped_silent",
                )
            except CronClaimLostError:
                return (
                    TickOccurrence(
                        job_id=job.job_id,
                        scheduled_at_utc=canonical_ts,
                        status="claim_lost",
                        claim_id=claim_id,
                        error="claim-lost",
                        execution_id=execution_id,
                    ),
                    False,
                )
            return (
                TickOccurrence(
                    job_id=job.job_id,
                    scheduled_at_utc=entry.scheduled_at_utc,
                    status="skipped_check",
                    claim_id=claim_id,
                    summary="",
                    error=None,
                    seconds=0,
                    steps=0,
                    delivery_channel=job.delivery,
                    delivery_ok=True,
                    execution_id=execution_id,
                ),
                True,
            )
        if check_res.outcome == "alert":
            alert_err = check_res.error or f"preflight check alert (exit={check_res.exit_code})"
            delivery = dispatcher.dispatch(
                job.job_id,
                canonical_ts,
                "alert",
                summary=alert_err,
                seconds=0,
                steps=0,
                channel=job.delivery,
                telegram_key_file=job.telegram_key_file,
            )
            delivery_status = "ok" if delivery.ok else f"failed: {delivery.error or 'delivery error'}"
            try:
                entry = store.complete_occurrence(
                    job.job_id,
                    canonical_ts,
                    "alert",
                    summary=alert_err,
                    error=alert_err,
                    seconds=0,
                    steps=0,
                    claim_id=claim_id,
                    execution_id=execution_id,
                    delivery_status=delivery_status,
                )
            except CronClaimLostError:
                return (
                    TickOccurrence(
                        job_id=job.job_id,
                        scheduled_at_utc=canonical_ts,
                        status="claim_lost",
                        claim_id=claim_id,
                        error="claim-lost",
                        execution_id=execution_id,
                    ),
                    False,
                )
            return (
                TickOccurrence(
                    job_id=job.job_id,
                    scheduled_at_utc=entry.scheduled_at_utc,
                    status="alert",
                    claim_id=claim_id,
                    summary=entry.summary,
                    error=entry.error,
                    seconds=0,
                    steps=0,
                    delivery_channel=delivery.channel,
                    delivery_ok=delivery.ok,
                    receipt_path=str(delivery.receipt_path) if delivery.receipt_path is not None else None,
                    delivery_error=delivery.error,
                    execution_id=execution_id,
                ),
                False,
            )

    # H08-S10-09 & H08-S07-09: Hard refusal of outbound mutations and L1 preset violations.
    refusal: str | None = None
    if job.preset is not None:
        action_raw = job.metadata.get("action")
        if action_raw is not None:
            ok_action, action_reason = check_l1_preset_action(job.preset, str(action_raw))
            if not ok_action:
                refusal = action_reason
        if refusal is None and job.command:
            refusal = detect_l1_preset_command_violation(job.preset, job.command)
    if refusal is None and job.command:
        refusal = detect_outbound_mutation(job.command)
    if refusal is not None:
        delivery = dispatcher.dispatch(
            job.job_id,
            canonical_ts,
            "refused",
            summary=refusal,
            seconds=0,
            steps=0,
            channel=job.delivery,
            telegram_key_file=job.telegram_key_file,
        )
        delivery_status = "ok" if delivery.ok else f"failed: {delivery.error or 'delivery error'}"
        try:
            entry = store.complete_occurrence(
                job.job_id,
                canonical_ts,
                "refused",
                summary=refusal,
                error=refusal,
                seconds=0,
                steps=0,
                claim_id=claim_id,
                execution_id=execution_id,
                delivery_status=delivery_status,
            )
        except CronClaimLostError:
            return (
                TickOccurrence(
                    job_id=job.job_id,
                    scheduled_at_utc=canonical_ts,
                    status="claim_lost",
                    claim_id=claim_id,
                    error="claim-lost",
                    execution_id=execution_id,
                ),
                False,
            )
        return (
            TickOccurrence(
                job_id=job.job_id,
                scheduled_at_utc=entry.scheduled_at_utc,
                status="refused",
                claim_id=claim_id,
                summary=entry.summary,
                error=entry.error,
                seconds=0,
                steps=0,
                delivery_channel=delivery.channel,
                delivery_ok=delivery.ok,
                receipt_path=str(delivery.receipt_path) if delivery.receipt_path is not None else None,
                delivery_error=delivery.error,
                execution_id=execution_id,
            ),
            False,
        )

    isolated_branch: str | None = None
    if isolate_branch and workspace_dir is not None:
        isolated_branch = ensure_local_cron_branch(
            workspace_dir,
            job.job_id,
            run_id=claim_id,
        )

    job_payload = job.to_dict()
    if execution_id is not None:
        job_payload["execution_id"] = execution_id
        job_payload["executionId"] = execution_id
    if pinned_env is not None:
        job_payload["pinned_env"] = dict(pinned_env)
        job_payload["workspace_realpath"] = pinned_env["SQWIDIX_CRON_WORKSPACE"]
    if isolated_branch is not None:
        job_payload["isolated_branch"] = isolated_branch
    if job.preset is not None:
        policy = get_l1_preset_policy(job.preset)
        job_payload["l1_preset"] = policy.name
        job_payload["l1_allowed_actions"] = sorted(policy.allowed_actions)

    turn_id_raw = job.metadata.get("turn_id")
    effective_turn_id = str(turn_id_raw).strip() if turn_id_raw is not None and str(turn_id_raw).strip() else None
    if effective_turn_id is None and job.metadata.get("idempotent_turn_accounting"):
        effective_turn_id = f"{job.job_id}:{canonical_ts}"

    error: str | None = None
    if task_runner is not None:
        started = time.monotonic()
        try:
            ok, raw_summary = task_runner(job_payload, scheduled_at)
            elapsed = time.monotonic() - started
            summary = redact(str(raw_summary or ""))
            if job.seconds is not None and elapsed > job.seconds:
                status = "failed"
                error = "budget_exceeded: seconds"
            elif bool(ok):
                status = "completed"
            else:
                status = "failed"
                error = summary or "task_runner returned False"
        except Exception as exc:  # noqa: BLE001 — never crash tick loop or leave claim unclosed
            status = "failed"
            summary = ""
            error = redact(f"{type(exc).__name__}: {exc}")
    else:
        status = "completed"
        summary = redact(job.prompt or f"scheduled {job.job_id}")

    if public_safe or bool(job.metadata.get("public_safe")):
        ws_paths = [workspace_dir] if workspace_dir is not None else []
        summary = public_safe_text(summary, workspace_paths=ws_paths)
        if error is not None:
            error = public_safe_text(error, workspace_paths=ws_paths)

    if next_watermark is not None and status == "completed":
        store.set_focus_watermark(job.job_id, next_watermark)

    delivery = dispatcher.dispatch(
        job.job_id,
        canonical_ts,
        status,
        summary=summary,
        seconds=job.seconds,
        steps=job.steps,
        channel=job.delivery,
        telegram_key_file=job.telegram_key_file,
    )
    delivery_status = "ok" if delivery.ok else f"failed: {delivery.error or 'delivery error'}"

    try:
        entry = store.complete_occurrence(
            job.job_id,
            canonical_ts,
            status,
            summary=summary,
            error=error,
            seconds=job.seconds,
            steps=job.steps,
            claim_id=claim_id,
            execution_id=execution_id,
            delivery_status=delivery_status,
            turn_id=effective_turn_id,
        )
    except CronClaimLostError:
        return (
            TickOccurrence(
                job_id=job.job_id,
                scheduled_at_utc=canonical_ts,
                status="claim_lost",
                claim_id=claim_id,
                summary="",
                error="claim-lost",
                seconds=job.seconds,
                steps=job.steps,
                delivery_channel=delivery.channel,
                delivery_ok=delivery.ok,
                receipt_path=str(delivery.receipt_path) if delivery.receipt_path is not None else None,
                delivery_error=delivery.error,
                execution_id=execution_id,
                isolated_branch=isolated_branch,
                turn_id=effective_turn_id,
            ),
            False,
        )

    return (
        TickOccurrence(
            job_id=job.job_id,
            scheduled_at_utc=entry.scheduled_at_utc,
            status=entry.status,
            claim_id=claim_id,
            summary=entry.summary,
            error=entry.error,
            seconds=int(entry.seconds) if entry.seconds is not None else job.seconds,
            steps=entry.steps if entry.steps is not None else job.steps,
            delivery_channel=delivery.channel,
            delivery_ok=delivery.ok,
            receipt_path=str(delivery.receipt_path) if delivery.receipt_path is not None else None,
            delivery_error=delivery.error,
            execution_id=execution_id,
            isolated_branch=isolated_branch,
            turn_id=entry.turn_id,
        ),
        False,
    )


def run_cron_tick(
    store: CronStore,
    *,
    now_utc: datetime | None = None,
    dispatcher: CronDeliveryDispatcher | None = None,
    task_runner: TaskRunner | None = None,
    respect_scheduler_flag: bool = True,
    max_catch_up: int = DEFAULT_MAX_CATCH_UP,
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
    catch_up_window_seconds: int | None = None,
    source: str | None = None,
    reason: str | None = None,
    worker_id: str | None = None,
    run_startup_recovery: bool = False,
    workspace_dir: str | Path | None = None,
    isolate_branch: bool = False,
    subprocess_run: Callable[..., Any] | None = None,
    signal_probe: Callable[[CronJob], str | None] | None = None,
    public_safe: bool = False,
) -> TickReport:
    """Run a single non-blocking cron tick over persisted jobs in ``store``."""
    now = _parse_utc_datetime(now_utc)
    canonical_now = normalize_utc_timestamp(now)
    scheduler_enabled = store.is_scheduler_enabled()

    recovered_entries: list[CronHistoryEntry] = []
    if run_startup_recovery:
        recovered_entries = recover_cron_startup(store)

    if respect_scheduler_flag and not scheduler_enabled:
        return TickReport(
            scheduler_enabled=False,
            now_utc=canonical_now,
            executed=(),
            skipped_disabled=(),
            skipped_paused=(),
            skipped_claimed=(),
            skipped_check=(),
            alerts=(),
            recovered=tuple(recovered_entries),
            errors=(),
            skipped_focus_wait=(),
        )

    pinned_env = (
        build_pinned_cron_env(workspace_dir, store.state_dir)
        if workspace_dir is not None
        else None
    )

    effective_dispatcher = dispatcher if dispatcher is not None else CronDeliveryDispatcher(store)
    executed: list[TickOccurrence] = []
    skipped_disabled: list[str] = []
    skipped_paused: list[str] = []
    skipped_claimed: list[tuple[str, str]] = []
    skipped_check: list[tuple[str, str]] = []
    skipped_focus_wait: list[tuple[str, str]] = []
    alerts: list[TickOccurrence] = []
    errors: list[dict[str, str]] = []

    for job in store.list_jobs():
        if job.paused:
            skipped_paused.append(job.job_id)
            continue
        if not job.enabled:
            skipped_disabled.append(job.job_id)
            continue

        try:
            spec = job_to_cron_spec(job)
        except CronValidationError as exc:
            errors.append({"job_id": job.job_id, "error": str(exc)})
            continue

        last_run_utc = _last_attempted_run_utc(store.list_history(job.job_id))
        slots = due_occurrences(
            spec,
            last_run_utc,
            now,
            max_catch_up=max_catch_up,
            grace_seconds=grace_seconds,
            catch_up_window_seconds=catch_up_window_seconds,
            source=source,
            reason=reason,
        )
        for scheduled_at in slots:
            claim = store.claim_occurrence(
                job.job_id,
                scheduled_at,
                worker_id=worker_id,
                respect_enabled=respect_scheduler_flag,
            )
            if not claim.claimed:
                if claim.reason == "already_claimed":
                    skipped_claimed.append((job.job_id, claim.scheduled_at_utc))
                elif claim.reason == "job_paused":
                    skipped_paused.append(job.job_id)
                elif claim.reason in {"scheduler_disabled", "job_disabled"}:
                    skipped_disabled.append(job.job_id)
                continue
            try:
                occ, is_silent_skip = _execute_claimed(
                    store,
                    job,
                    scheduled_at,
                    claim.claim_id,
                    claim.execution_id,
                    effective_dispatcher,
                    task_runner,
                    workspace_dir=workspace_dir,
                    isolate_branch=isolate_branch,
                    pinned_env=pinned_env,
                    subprocess_run=subprocess_run,
                    signal_probe=signal_probe,
                    public_safe=public_safe,
                )
                if is_silent_skip:
                    if occ.status == "skipped_focus_wait":
                        skipped_focus_wait.append((job.job_id, occ.scheduled_at_utc))
                    else:
                        skipped_check.append((job.job_id, occ.scheduled_at_utc))
                else:
                    executed.append(occ)
                    if occ.status == "alert":
                        alerts.append(occ)
            except CronSymlinkError:
                raise
            except Exception as exc:  # noqa: BLE001 — fail-closed per occurrence
                errors.append({"job_id": job.job_id, "error": redact(f"{type(exc).__name__}: {exc}")})

    return TickReport(
        scheduler_enabled=scheduler_enabled,
        now_utc=canonical_now,
        executed=tuple(executed),
        skipped_disabled=tuple(skipped_disabled),
        skipped_paused=tuple(skipped_paused),
        skipped_claimed=tuple(skipped_claimed),
        skipped_check=tuple(skipped_check),
        alerts=tuple(alerts),
        recovered=tuple(recovered_entries),
        errors=tuple(errors),
        skipped_focus_wait=tuple(skipped_focus_wait),
    )


__all__ = [
    "CronOutboundMutationError",
    "CronPresetViolationError",
    "DEFAULT_CHECK_TIMEOUT_SECONDS",
    "DEFAULT_ETXTBSY_BACKOFF_SECONDS",
    "DEFAULT_ETXTBSY_RETRIES",
    "L1PresetPolicy",
    "L1_PRESET_POLICIES",
    "PreflightCheckResult",
    "TaskRunner",
    "TickOccurrence",
    "TickReport",
    "TurnAccountingResult",
    "VALID_L1_PRESETS",
    "build_pinned_cron_env",
    "check_l1_preset_action",
    "detect_l1_preset_command_violation",
    "detect_outbound_mutation",
    "enforce_l1_preset_action",
    "enforce_unattended_command_policy",
    "ensure_local_cron_branch",
    "get_l1_preset_policy",
    "job_to_cron_spec",
    "public_safe_text",
    "recover_cron_startup",
    "run_cron_tick",
    "run_preflight_check",
]
