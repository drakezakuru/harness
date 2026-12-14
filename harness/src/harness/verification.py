"""Safe `VerificationRunner` and `RepeatedFailureGuard` (`SID-10`).

Executes ONLY allowlisted `check_id` commands after `allowlist_sha256` verification,
with `shell=False`, cleaned env, process-group kill on timeout/cancel, redacted
`0600` log artifact, and compact `evidence[]` without raw stdout tails.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .atomic_write import atomic_write_text
from .linux_sandbox import (
    ExecSandboxRunner,
    SandboxUnavailable,
    build_systemd_scope_argv,
    is_systemd_user_available,
)
from .port import ToolError
from .safety import redact
from .stop import CancelToken
from .tools import untrusted

MAX_MODEL_TAIL_BYTES = 2048
_ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "VIRTUAL_ENV")
_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_PID_RE = re.compile(r"\b(?:pid|PID)[=: ]\d+\b")
_TMP_RE = re.compile(r"/tmp/[^\s:\"']+")


def compute_allowlist_sha256(allowlist: dict[str, tuple[str, ...]]) -> str:
    canonical = json.dumps({k: list(v) for k, v in sorted(allowlist.items())}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_failure_signature(check_id: str, error_code: str, output: str) -> str:
    """Normalize failure text (strip timestamps/PIDs/UUIDs/temp paths/hex) and hash."""
    cleaned = _TS_RE.sub("<TS>", output)
    cleaned = _UUID_RE.sub("<UUID>", cleaned)
    cleaned = _HEX_RE.sub("<HEX>", cleaned)
    cleaned = _PID_RE.sub("pid=<PID>", cleaned)
    cleaned = _TMP_RE.sub("<TMP>", cleaned)
    norm_line = " ".join(cleaned.split())[:1000]
    digest = hashlib.sha256(f"{check_id}|{error_code}|{norm_line}".encode("utf-8")).hexdigest()[:16]
    return digest


class RepeatedFailureGuard:
    """Stops repeated verification after `max_identical` identical failures without intervening edits."""

    def __init__(self, max_identical: int = 2) -> None:
        self.max_identical = max(1, int(max_identical))
        self._last_sig: str | None = None
        self._streak = 0

    def record_edit(self) -> None:
        self._last_sig = None
        self._streak = 0

    def record_failure(self, signature: str) -> bool:
        """Record a failure signature; returns True when threshold is reached (`verification_failed`)."""
        if signature == self._last_sig:
            self._streak += 1
        else:
            self._last_sig = signature
            self._streak = 1
        return self._streak >= self.max_identical

    @property
    def streak(self) -> int:
        return self._streak


@dataclass(frozen=True)
class VerificationPolicy:
    allowlist: dict[str, tuple[str, ...]]
    allowlist_sha256: str
    max_verify_retries: int = 3


@dataclass(frozen=True)
class VerificationOutcome:
    check_id: str
    status: str  # "pass" | "real_fail" | "timeout" | "infra" | "flaky"
    exit_code: int | None
    error_code: str
    msg_hash: str
    artifact_id: str
    model_observation: str

    def to_evidence_dict(self) -> dict[str, Any]:
        """Compact UI evidence DTO: NEVER contains raw stdout tail or secrets."""
        return {
            "check_id": self.check_id,
            "status": self.status,
            "exit_code": self.exit_code,
            "error_code": self.error_code,
            "artifact_id": self.artifact_id,
        }


def _clean_verify_env() -> dict[str, str]:
    env = {k: v for k in _ENV_ALLOWLIST if (v := os.environ.get(k)) is not None}
    env.setdefault("PATH", "/usr/bin:/bin")
    return env


def _bounded_tail(text: str, *, max_bytes: int = MAX_MODEL_TAIL_BYTES) -> str:
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text
    head_bytes = min(384, max_bytes // 4)
    tail_bytes = max_bytes - head_bytes - 48
    head = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail = raw[-max(128, tail_bytes) :].decode("utf-8", errors="ignore")
    return f"{head}\n...[truncated]...\n{tail}"


class VerificationRunner:
    """Runs trusted allowlisted checks safely with process-group cleanup and secret redaction."""

    def __init__(
        self,
        workspace: Path,
        policy: VerificationPolicy,
        *,
        artifacts_dir: Path,
        trusted_sha256: str,
        permission_mode: str = "ask",
        waiting_plan: bool = False,
        timeout_s: float = 60.0,
        rerun_flaky: bool = False,
        cancel: CancelToken | None = None,
        use_systemd_scope: bool = False,
        exec_sandbox: ExecSandboxRunner | None = None,
    ) -> None:
        self.workspace = Path(os.path.realpath(workspace))
        self.policy = policy
        self.artifacts_dir = Path(artifacts_dir)
        self.trusted_sha256 = trusted_sha256
        self.permission_mode = permission_mode
        self.waiting_plan = bool(waiting_plan)
        self.timeout_s = max(0.1, float(timeout_s))
        self.rerun_flaky = bool(rerun_flaky)
        self.cancel = cancel
        self.use_systemd_scope = bool(use_systemd_scope)
        self.exec_sandbox = exec_sandbox

    def _kill_process_group(self, proc: subprocess.Popen[str]) -> None:
        pid = proc.pid
        try:
            pgid = os.getpgid(pid)
        except OSError:
            pgid = -1
        if pgid > 1:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            time.sleep(0.15)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
        else:
            try:
                proc.kill()
            except OSError:
                pass

    def _prepare_launch_argv(self, argv: tuple[str, ...]) -> list[str]:
        """Apply the optional systemd scope when no exec sandbox was requested."""
        if self.use_systemd_scope and is_systemd_user_available():
            return build_systemd_scope_argv(argv)
        return list(argv)

    def _run_once(self, argv: tuple[str, ...]) -> tuple[str, int | None, str]:
        """Run one subprocess invocation returning `(status, exit_code, combined_output)`."""
        launch = (self.exec_sandbox.launch_spec(argv) if self.exec_sandbox is not None
                  else nullcontext((self._prepare_launch_argv(argv), ())))
        try:
            with launch as (launch_argv, pass_fds):
                proc = subprocess.Popen(
                    launch_argv,
                    cwd=str(self.workspace),
                    env=_clean_verify_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                    shell=False,
                    start_new_session=True,
                    **({"pass_fds": pass_fds} if pass_fds else {}),
                )
        except (FileNotFoundError, PermissionError, OSError) as exc:
            return "infra", None, f"{type(exc).__name__}: {exc}"

        deadline = time.monotonic() + self.timeout_s
        while proc.poll() is None:
            if (self.cancel is not None and self.cancel.is_set) or time.monotonic() >= deadline:
                timed_out = time.monotonic() >= deadline
                self._kill_process_group(proc)
                try:
                    out, _ = proc.communicate(timeout=1.0)
                except (subprocess.TimeoutExpired, OSError):
                    out = ""
                    try:
                        proc.wait(timeout=1.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                return ("timeout" if timed_out else "real_fail"), None, (out or "")
            time.sleep(0.02)

        out, _ = proc.communicate()
        rc = proc.returncode
        return ("pass" if rc == 0 else "real_fail"), rc, (out or "")

    def run(self, check_id: str) -> VerificationOutcome:
        if self.permission_mode == "read_only":
            raise ToolError("forbidden: verify_run запрещён в режиме read_only")
        if self.waiting_plan:
            raise ToolError("forbidden: verify_run запрещён до утверждения плана (waiting_plan)")
        computed = compute_allowlist_sha256(self.policy.allowlist)
        if not self.trusted_sha256 or self.policy.allowlist_sha256 != self.trusted_sha256 or computed != self.trusted_sha256:
            raise ToolError("forbidden: verification_policy sha256 trust-gate не пройден")
        if check_id not in self.policy.allowlist:
            raise ToolError(f"forbidden: неизвестный check_id {check_id!r}")
        argv = self.policy.allowlist[check_id]
        if not argv or any(not isinstance(a, str) for a in argv):
            raise ToolError(f"invalid argv for check_id {check_id!r}")

        status, rc, raw_output = self._run_once(argv)
        if status == "real_fail" and self.rerun_flaky:
            status2, rc2, raw2 = self._run_once(argv)
            if status2 == "pass":
                status = "flaky"
                rc = rc2
                raw_output = raw_output + "\n--- rerun passed ---\n" + raw2

        redacted_full = redact(raw_output)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        art_name = f"verify-{uuid.uuid4().hex[:10]}.log"
        atomic_write_text(self.artifacts_dir / art_name, redacted_full, mode=0o600, create_parents=True)

        error_code = {
            "pass": "ok",
            "flaky": "flaky",
            "timeout": "timeout",
            "infra": "infra",
            "real_fail": f"exit_{rc}" if rc is not None else "failed",
        }[status]
        msg_hash = normalize_failure_signature(check_id, error_code, redacted_full)
        obs = untrusted(f"verify:{check_id}", _bounded_tail(redacted_full))
        return VerificationOutcome(
            check_id=check_id,
            status=status,
            exit_code=rc,
            error_code=error_code,
            msg_hash=msg_hash,
            artifact_id=art_name,
            model_observation=obs,
        )
