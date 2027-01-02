"""Long-lived JSONL duplex sidecar process (`SID-02`, `SID-07`, `LIF-07`, `PROTOCOL.md`).

Single local transport for desktop and CLI (`harness sidecar --json --config ...`).
Diagnostics go strictly to `stderr`; `stdout` emits only validated `<= 64 KiB` JSONL
frames. Never spawns SSH or uses `commands.jsonl` spools.
"""

from __future__ import annotations

import json
import hashlib
import math
import re
import os
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any
from urllib.parse import urlsplit

from sqwidix.actions import Action
from sqwidix.arbiter import ArbiterEscalator
from sqwidix.config import Config, ModelConfig, load as load_config
from sqwidix.btw import normalize_history_messages, run_btw
from sqwidix.atomic_write import atomic_write_text, safe_open_read_bytes
from sqwidix.cycle import (
    CycleBusy, CycleProtocolError, CycleRegistry, EventLedger, GlobalCycleRegistry,
    folder_token_for, utc_now_iso,
)
from sqwidix.simple_cycle import SimpleCycleHistory, SimpleWorkspaceLock, SimpleWriteJournal
from sqwidix.cycle_protocol import (
    DEFAULT_UNTIL_STOP_MINUTES,
    DEFAULT_UNTIL_STOP_STEPS,
    MAX_FRAME_BYTES,
    TERMINAL_CYCLE_STATES,
    ProtocolValidationError,
    derive_engine_approval,
    encode_frame,
    reduce_cycle_state,
    validate_command,
    validate_event,
)
from sqwidix.file_claims import FileClaimStore
from sqwidix.progress_heartbeat import WorkerIdleClassifier
from sqwidix.summary_cards import SUMMARY_CARD_FILENAME, build_suggestion_chips
from sqwidix.findings import FindingItem, FindingsEnvelope, FindingsError, build_safe_steer_payload, parse_findings_envelope
from sqwidix.hooks import CLOSE_HOOK_BUDGET_MS, HookEngine, HookResult
from sqwidix.limits import Limits
from sqwidix.loop import Deps, Report, resume_task, run_task
from sqwidix.mcp import McpError, McpGate, McpServerConfig
from sqwidix.model import CircuitBreaker, FallbackRoute, HttpModel, ModelDeadline, ModelError, ResilientModel, cost_usd, is_usage_tracked
from sqwidix.questions import QuestionError, QuestionStore
from sqwidix.safety import READ_ONLY_TOOLS, redact

from sqwidix.modes import PLAN_ALLOWED_ACTIONS
from sqwidix.session import SESSION_ID, SessionError
from sqwidix.snapshot import create_snapshot, load_snapshot_manifest
from sqwidix.port import ToolError
from sqwidix.reviewer import ReviewerSession
from sqwidix.tools import canonical_write_path, untrusted, workspace_capabilities, workspace_file_sha256
from sqwidix.steer_store import LocalSteerTransport, SteerConflictError, SteerQueueFullError, SteerStore
from sqwidix.stop import CancelToken
from sqwidix.subagent_registry import RoleNotFoundError, SubagentRegistry, default_registry
from sqwidix.write_journal import WriteJournal
from sqwidix.verification import (
    RepeatedFailureGuard, VerificationPolicy, VerificationRunner, compute_allowlist_sha256, normalize_failure_signature,
)

SIDECAR_VERSION = "0.0.2"
DEFAULT_CAPABILITIES = ("steer", "permission", "follow")

# 0.1.4.6 I1: Desktop sends the engine approval mode of the composer (`--approval` in the CLI). The sidecar
# `permission` stays the coarse gate (back-compat); `engine_approval` refines it within that gate:
# `full` ↔ `ultra`; `ask` ↔ `careful` | `smart` | `always`; `read_only` ↔ `careful`. `never` is never accepted.
SIDECAR_ENGINE_APPROVALS = ("careful", "smart", "ultra", "always")
_ENGINE_APPROVALS_FOR_PERMISSION = {"full": ("ultra",), "ask": ("careful", "smart", "always"), "read_only": ("careful",)}


def resolve_engine_approval(permission: Any, requested: Any = None) -> str:
    """Engine approval mode for a sidecar `start`: derived from `permission`, or the explicit compatible mode."""
    if requested is None or requested in ("careful", "ultra"):
        return derive_engine_approval(permission, requested)
    if not isinstance(requested, str) or requested not in SIDECAR_ENGINE_APPROVALS:
        raise ProtocolValidationError("invalid_request", f"invalid engine_approval: {str(requested)[:40]!r}")
    if requested not in _ENGINE_APPROVALS_FOR_PERMISSION.get(str(permission), ()):
        raise ProtocolValidationError(
            "invalid_request", f"engine_approval {requested!r} conflicts with permission {str(permission)[:20]!r}")
    return requested


class _BudgetExhaustedError(RuntimeError):
    def __init__(self, limit_kind: str, detail: str) -> None:
        super().__init__(detail)
        self.limit_kind = limit_kind


class _SidecarModelProxy:
    """Model proxy enforcing pre-call 80% warning and 100% hard stop + fallback tracking."""

    def __init__(self, inner: Any, server: SidecarServer, cfg: ModelConfig,
                 fallback: ModelConfig | None = None) -> None:
        self._inner = inner
        self._server = server
        self._cfg = cfg
        self._fallback = fallback

    def check(self) -> bool:
        return self._inner.check()

    def complete(self, messages: list[dict[str, str]]):
        return self._complete(messages, None)

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float):
        return self._complete(messages, remaining)

    def _complete(self, messages: list[dict[str, str]], remaining: float | None):
        server = self._server
        server._before_model_call()
        if server._deadline_at is not None:
            horizon = server._deadline_at + server.drain_grace_s - server._clock()
            remaining = horizon if remaining is None else min(remaining, horizon)
        bounded = getattr(self._inner, "complete_with_timeout", None)
        if remaining is not None and remaining <= 0:
            raise ModelDeadline("model deadline reached")
        reply = bounded(messages, remaining) if bounded is not None and remaining is not None else self._inner.complete(messages)
        active_cfg = self._fallback if getattr(reply, "used_fallback", False) and self._fallback is not None else self._cfg
        server._after_model_call(reply, active_cfg)
        return reply


class SidecarServer:
    """Duplex stdin/stdout JSONL sidecar engine host."""

    def __init__(
        self,
        cfg: Config,
        *,
        stdin: IO[str] | None = None,
        stdout: IO[str] | None = None,
        stderr: IO[str] | None = None,
        deps_factory: Callable[[Config, dict[str, Any]], Deps] | None = None,
        capabilities: tuple[str, ...] = DEFAULT_CAPABILITIES,
        permission_timeout_s: float = 120.0,
        question_timeout_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        drain_grace_s: float = 300.0,
        hooks: HookEngine | None = None,
        trusted_project_commands: dict[str, str] | None = None,
        mcp_servers: tuple[McpServerConfig, ...] = (),
        mcp_executor: Callable[..., str] | None = None,
        trusted_mcp_file: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr
        self.deps_factory = deps_factory
        self._trusted_project_commands = dict(trusted_project_commands or {})
        # S134-08: both transports are runnable; HTTP goes through the network gate
        # (`mcp_executor`) and is still refused in read_only by `McpGate`.
        self._mcp_servers = tuple(mcp_servers)
        self._mcp_executor = mcp_executor
        self._trusted_mcp_file = trusted_mcp_file
        self._cycle_mcp_servers = self._mcp_servers
        self._cycle_mcp_executor = self._mcp_executor
        self.capabilities = list(capabilities)
        self.permission_timeout_s = max(0.05, float(permission_timeout_s))
        self._clock = clock
        self.drain_grace_s = max(0.0, float(drain_grace_s))
        self._hooks = hooks if hooks is not None else HookEngine()
        self._hooks.register("PreToolUse", "deadline-no-edits", handler=self._deadline_pre_tool_guard)
        self.question_timeout_s = None if question_timeout_s is None else max(0.05, float(question_timeout_s))
        self._breakers: dict[tuple[str, str], CircuitBreaker] = {}
        self._role_registry: SubagentRegistry | None = None
        self._global_registry: GlobalCycleRegistry | None = None
        self._cycle_dir: Path | None = None
        self._stop_signal_path: Path | None = None
        self._pending_plan: dict[str, Any] | None = None
        self._active_question_id: str | None = None
        self._question_deadline: float | None = None
        self._findings: FindingsEnvelope | None = None
        self._finding_hashes: dict[str, str] = {}
        self._fix_request: tuple[FindingItem, str, str] | None = None
        self._triage_deadline: float | None = None
        self._verification_evidence: list[dict[str, Any]] = []
        self._not_checked: list[str] = []

        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._cond = threading.Condition(self._state_lock)

        self._rpc_cache: dict[str, dict[str, Any]] = {}
        self._btw_worker: threading.Thread | None = None
        self._closing_cycle = False
        self._worker: threading.Thread | None = None
        self._shutdown_requested = False

        # Active cycle state
        self.cycle_id: str | None = None
        self.session_id: str | None = None
        self.state: str = "idle"
        self.waiting_on: str = "none"
        self.step: int = 0
        self.aborted: bool = False
        self.partial: bool = False
        self.summary: str = ""
        self.limitations: str = ""
        self.exit_code: int = 0
        self.permission_mode: str = "ask"
        self.engine_approval: str = "careful"
        self.plan_before_edit: bool = False
        self.plan_approved: bool = False
        self.workspace: Path = Path(cfg.workspace.root)
        self.session_dir: Path | None = None
        self.registry: CycleRegistry | None = None
        self.token: Any = None
        self.ledger: EventLedger | None = None
        # S133-13: `simple` skips the cycle registry/ledger; events stay in memory,
        # every step writes a best-effort workspace snapshot under the session dir.
        self.cycle_profile: str = cfg.cycle.profile
        self.simple_history: SimpleCycleHistory | None = None
        self.simple_lock: SimpleWorkspaceLock | None = None
        self._event_seq: int = 0
        self.steer_store: SteerStore | None = None
        self.cancel: CancelToken | None = None
        self.limits_dict: dict[str, Any] = {}
        self.usage_tracked: bool = True
        self._tokens_used: int = 0
        self._usd_used = 0.0
        self._model_steps_used: int = 0
        self._warned_limits: set[str] = set()
        self._models_used: list[str] = []
        self._children: dict[str, dict[str, Any]] = {}
        self._last_checkpoint: dict[str, Any] | None = None
        self._pending_permission: dict[str, Any] | None = None
        self._permission_deadline: float | None = None
        self._perm_decisions: dict[str, tuple[str, str | None]] = {}
        self._session_allow_actions: set[str] = set()
        self._plan_decision: str | None = None
        self._plan_note: str | None = None
        self._failure_guard = RepeatedFailureGuard(max_identical=2)
        self._cycle_started_at: float | None = None
        self._deadline_at: float | None = None
        self._draining: bool = False
        self._clean_close: bool = False
        self._fatal_limit_reason: str | None = None
        self._current_stage: dict[str, Any] | None = None
        self._question_store: QuestionStore | None = None
        self._question_answers: dict[str, dict[str, Any]] = {}
        self._announced_background: set[str] = set()
        self._resolved_background: set[str] = set()
        self._in_uninterruptible: bool = False

    def _log_err(self, msg: str) -> None:
        try:
            self.stderr.write(redact(msg).rstrip() + "\n")
            self.stderr.flush()
        except OSError:
            pass

    def _write_json_line(self, obj: dict[str, Any]) -> None:
        line = encode_frame(obj)
        with self._write_lock:
            self.stdout.write(line + "\n")
            self.stdout.flush()

    def _emit_ready(self) -> None:
        ready = {
            "v": 1,
            "event": "ready",
            "event_id": str(uuid.uuid4()),
            "ts": utc_now_iso(),
            "sidecar_version": SIDECAR_VERSION,
            "capabilities": list(self.capabilities),
        }
        validate_event(ready)
        self._write_json_line(ready)

    def _emit_event(
        self,
        event_name: str,
        payload: dict[str, Any],
        *,
        agent: str = "root",
        step: int | None = None,
        stage_id: str | None = None,
        partial: bool | None = None,
        aborted: bool | None = None,
        effect: str | None = None,
    ) -> dict[str, Any] | None:
        with self._state_lock:
            if self.cycle_id is None:
                return None
            if self.ledger is None and self.cycle_profile != "simple":
                return None
            ev: dict[str, Any] = {
                "v": 1,
                "event": event_name,
                "event_id": f"ev-{uuid.uuid4().hex[:12]}",
                "cycle": self.cycle_id,
                "session": self.session_id,
                "ts": utc_now_iso(),
                "agent": agent,
                **payload,
            }
            if step is not None:
                ev["step"] = step
            if stage_id is not None:
                ev["stage_id"] = stage_id
            if partial is not None:
                ev["partial"] = partial
            if aborted is not None:
                ev["aborted"] = aborted
            if effect is not None:
                ev["effect"] = effect

            if self.ledger is not None:
                ev["seq"] = self.ledger.last_seq() + 1
                validate_event(ev)
                persisted = self.ledger.emit(ev)
            else:
                # Simple profile: the wire protocol is unchanged, but events are not
                # persisted into a cycle ledger (no events.jsonl, no cycle directory).
                self._event_seq += 1
                ev["seq"] = self._event_seq
                validate_event(ev)
                persisted = dict(ev)
            if hasattr(self, "_idle") and event_name in {"step", "checkpoint", "usage", "child.started", "child.finished", "steer.applied",
                                                                      "child_spawned", "child_step", "child_finished", "todo.updated"}:
                self._idle.record_progress()
            nxt_state, nxt_partial = reduce_cycle_state(self.state, persisted)
            self.state = nxt_state
            if nxt_state in TERMINAL_CYCLE_STATES:
                self.partial = nxt_partial
            # Serialize ledger and wire order under the same lock.
            self._write_json_line(persisted)
            self._cond.notify_all()
            return persisted

    def _release_simple_lock(self) -> None:
        """Release the simple-profile workspace lock once, without failing the terminal path."""
        lock, self.simple_lock = self.simple_lock, None
        if lock is None:
            return
        try:
            lock.release()
        except Exception as exc:  # noqa: BLE001 — a failed release becomes a stale lock
            self._log_err(f"simple workspace lock release skipped: {type(exc).__name__}")

    def _capture_simple_snapshot(self, step: int) -> None:
        """Best-effort per-step snapshot; a failure is reported, never fatal (`S133-13`)."""
        if self.simple_history is None:
            return
        try:
            self.simple_history.capture(step)
        except Exception as exc:  # noqa: BLE001 — the step must survive a snapshot failure
            self._log_err(f"simple snapshot skipped at step {step}: {type(exc).__name__}")
            self._emit_event("error", {
                "code": "snapshot_failed",
                "message": f"snapshot_failed: {type(exc).__name__}",
                "fatal": False,
            }, step=step)

    def _rpc_ok(self, cmd_id: str, cmd: str, result: dict[str, Any]) -> dict[str, Any]:
        resp = {"v": 1, "id": cmd_id, "ok": True, "cmd": cmd, "result": result}
        with self._state_lock:
            self._rpc_cache[cmd_id] = resp
        self._write_json_line(resp)
        return resp

    def _rpc_err(self, cmd_id: str, cmd: str, code: str, message: str, *, retryable: bool = False) -> dict[str, Any]:
        resp = {
            "v": 1,
            "id": cmd_id,
            "ok": False,
            "cmd": cmd,
            "error": {"code": code, "message": redact(message), "retryable": retryable},
        }
        with self._state_lock:
            self._rpc_cache[cmd_id] = resp
        self._write_json_line(resp)
        return resp

    def deadline_status(self) -> tuple[bool, bool]:
        """Return `(past_deadline, past_drain_grace)` without ever self-extending `_deadline_at`."""
        with self._state_lock:
            if self._deadline_at is None:
                return (False, False)
            elapsed_past = self._clock() - self._deadline_at
            if elapsed_past < 0:
                return (False, False)
            self._draining = True
            return (True, elapsed_past >= self.drain_grace_s)

    def _before_model_call(self) -> None:
        past_deadline, past_drain = self.deadline_status()
        if past_drain:
            with self._state_lock:
                self._fatal_limit_reason = "seconds_exhausted"
            raise _BudgetExhaustedError("seconds_exhausted", "время цикла и grace period (5 мин) исчерпаны")
        if past_deadline:
            # No new edits permitted during 5-min drain; verification tests may finish.
            self._log_err("deadline reached; entering drain grace (mutating tools disabled)")
        with self._state_lock:
            if self._should_stop():
                raise _BudgetExhaustedError("user", "cancelled")
            self._model_steps_used += 1
            step_limit = self.limits_dict.get("steps")
            usd_cap = min(self.limits_dict.get("usd", math.inf), self.limits_dict.get("hard_usd", math.inf))
            if self._usd_used >= usd_cap:
                self._fatal_limit_reason = "budget_exceeded"
                raise _BudgetExhaustedError("budget_exceeded", "model cost budget exhausted")

            if isinstance(step_limit, int) and step_limit > 0:
                pct = int(((self._model_steps_used - 1) * 100) / step_limit)
                if pct >= 80 and "steps" not in self._warned_limits and self._model_steps_used <= step_limit:
                    self._warned_limits.add("steps")
                    self._emit_event("budget.warning", {"pct": pct, "limit_kind": "steps", "threshold": step_limit}, step=self.step)
                if self._model_steps_used > step_limit:
                    self._fatal_limit_reason = "budget_exceeded"
                    raise _BudgetExhaustedError("budget_exceeded", f"лимит шагов ({step_limit}) исчерпан")
            # A20: no token budget at the sidecar boundary either — limits_dict.tokens
            # is rejected by parse_physical_limits before a worker starts.

    def _after_model_call(self, reply: Any, model_cfg: ModelConfig) -> None:
        tin = int(getattr(reply, "input_tokens", 0) or 0)
        tout = int(getattr(reply, "output_tokens", 0) or 0)
        with self._state_lock:
            self._tokens_used += tin + tout
            if model_cfg.model and model_cfg.model not in self._models_used:
                self._models_used.append(model_cfg.model)
            tracked = self.usage_tracked and is_usage_tracked(model_cfg, reply)
            usd = cost_usd(model_cfg, reply) if tracked else None
            if usd is not None:
                self._usd_used += usd
            self._emit_event("usage", {"tokens_in": tin, "tokens_out": tout, "usd": usd, "tracked": tracked}, step=self.step)

    def _interruptible_sleep(self, seconds: float) -> None:
        deadline = self._clock() + max(0.0, float(seconds))
        while not self._should_stop():
            left = deadline - self._clock()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    def _model_for_cycle(self, model: Any, cfg: ModelConfig, fallback: ModelConfig | None = None,
                         wait_window_s: float = 0.0) -> _SidecarModelProxy:
        def emit(event: dict[str, Any]) -> None:
            name = event.get("event")
            if name not in ("provider.retry", "provider.fallback"):
                return  # The proxy owns accounting, including fallback usage.
            payload = {k: v for k, v in event.items() if k != "event"}
            if "provider" in payload:
                payload["provider"] = urlsplit(payload["provider"]).hostname or "configured-provider"
            self._emit_event(name, payload, step=self.step)

        if not isinstance(model, ResilientModel):
            routes = [
                FallbackRoute(
                    HttpModel(fallback, wait_window_s=wait_window_s, sleep=self._interruptible_sleep,
                              clock=self._clock, on_wait=lambda a, d, r: emit({
                                  "event": "provider.retry", "attempt": a, "max_attempts": max(1, int(wait_window_s)),
                                  "delay_ms": int(round(d * 1000)), "reason": r,
                                  "provider": fallback.base_url, "model": fallback.model,
                              })),
                    fallback, fallback.model,
                )
            ] if fallback else []
            breaker = self._breakers.setdefault((cfg.base_url, cfg.model), CircuitBreaker(clock=self._clock))
            model = ResilientModel(model, cfg, fallbacks=routes, circuit_breaker=breaker, on_event=emit,
                                   sleep=self._interruptible_sleep,
                                   cancelled=self._should_stop, clock=self._clock,
                                   retry_window_s=wait_window_s or None,
                                   require_known_usage=any(self.limits_dict.get(key) is not None for key in ("usd", "hard_usd")))
        return _SidecarModelProxy(model, self, cfg, fallback)

    def _deadline_pre_tool_guard(self, payload: dict[str, Any]) -> HookResult:
        past_dl, past_grace = self.deadline_status()
        if past_grace:
            return HookResult(allow=False, decision="deny", reason="deadline_drain_expired")
        if past_dl and str(payload.get("tool_name")) not in READ_ONLY_TOOLS:
            return HookResult(allow=False, decision="deny", reason="deadline_reached_no_new_edits")
        return HookResult(allow=True)

    def _should_stop(self) -> bool:
        if self._shutdown_requested or self.cancel is None or self.cancel.is_set:
            return True
        if self._global_registry is not None and self._stop_signal_path is not None:
            if self._global_registry.is_stop_signaled(self._stop_signal_path, token=self.token):
                self.cancel.request("graceful", reason="user")
                return True
        return False

    def _confirm_action(self, action: Action, label: str, reason: str) -> bool:
        # Reusable grants are for the exact canonical action payload, never all writes or guard overrides.
        routine = reason in ("режим careful", "режим always")
        scope = hashlib.sha256(action.key().encode()).hexdigest() if routine else None
        path = action.params.get("path")
        files = [redact(path, strip_paths=(str(self.workspace),))[:300]] if isinstance(path, str) else []
        return self._request_permission(label, reason, scope=scope, files=files) != "deny"

    def _confirm_handler(self, label: str, reason: str) -> bool:
        return self._request_permission(label, reason) != "deny"

    def _request_permission(self, label: str, reason: str, *, scope: str | None = None,
                            files: list[str] | None = None) -> str:
        with self._cond:
            while self._pending_permission is not None and not self._should_stop():
                self._cond.wait(timeout=0.1)
            if self._should_stop() or self.deadline_status()[0]:
                return "deny"
            if scope is not None and scope in self._session_allow_actions:
                return "allow_session"
            pid = f"perm-{uuid.uuid4().hex[:10]}"
            remaining = self.permission_timeout_s
            if self._deadline_at is not None:
                remaining = min(remaining, max(0, self._deadline_at - self._clock()))
            deadline = self._clock() + remaining
            self._permission_deadline = deadline
            req = {
                "permission_id": pid,
                "action": redact(label)[:200],
                "reason": redact(reason)[:300],
                "risk": "medium" if scope is not None else "high",
                "files": files or [],
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=remaining)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
            self._pending_permission = req
            self.waiting_on = "permission"
            self._emit_event("permission.request", req, step=self.step)
            decision, note, by = "deny", None, "timeout"
            while True:
                if self._should_stop():
                    by = "disconnect" if self._shutdown_requested else "stop"
                    break
                rem = deadline - self._clock()
                if rem <= 0:
                    break
                if pid in self._perm_decisions:
                    decision, note = self._perm_decisions[pid]
                    by = "owner"
                    break
                self._cond.wait(timeout=min(rem, 0.1))
            self._perm_decisions.pop(pid, None)
            self._pending_permission = None
            self._permission_deadline = None
            self.waiting_on = "none"
            if scope is not None and decision in ("allow_session", "allow_project"):
                self._session_allow_actions.add(scope)
            self._emit_event("permission.resolved", {"permission_id": pid, "decision": decision, "by": by})
            if decision == "deny" and note and self.steer_store is not None:
                try:
                    self.steer_store.submit(f"deny-{pid}", "note", str(note))
                except (SteerConflictError, SteerQueueFullError):
                    pass
            return decision

    def _switch_session(self, state_dir: Path, sid: str, *, keep_steer: bool = False) -> None:
        with self._state_lock:
            target = state_dir / sid
            if target.is_symlink() or not SESSION_ID.fullmatch(sid):
                raise SessionError("unsafe session directory")
            self.session_id = sid
            self.session_dir = target
            self._question_store = QuestionStore(target)
            if not keep_steer:
                self.steer_store = SteerStore(target)
            self._question_answers.clear()
            self._active_question_id = self._question_deadline = None

    def _ensure_snapshot(self):
        assert self._cycle_dir is not None and self.cycle_id is not None
        if (self._cycle_dir / "manifest.json").exists():
            manifest = load_snapshot_manifest(self._cycle_dir, cycle_id=self.cycle_id)
        else:
            # Artifact placement is controlled by CycleRegistry. Never edit the user's .gitignore.
            manifest = create_snapshot(self.workspace, self._cycle_dir, self.cycle_id,
                                       read_only=self.permission_mode == "read_only", update_gitignore=False)
        if manifest.schema_version != 1 or manifest.cycle_id != self.cycle_id:
            raise SessionError("invalid cycle snapshot")
        # `complete=false` also encodes intentional secret/cache/metadata exclusions.
        # Never promote an excluded path into a verified snapshot entry.
        return manifest

    def _plan_payload(self, report: Report) -> dict[str, Any]:
        details = report.report
        if isinstance(details, str):
            try:
                details = json.loads(details)
            except ValueError:
                details = {}
        if not isinstance(details, dict):
            details = {}
        paths = details.get("files_planned")
        risks = details.get("risks")
        files: list[str] = []
        if isinstance(paths, list):
            for path in paths[:30]:
                if isinstance(path, str) and len(path) <= 240 and re.fullmatch(r"[\w./ -]+", path):
                    try:
                        clean = canonical_write_path(self.workspace, path)
                    except ToolError:
                        continue
                    if not path.startswith("/") and ".." not in Path(path).parts:
                        files.append(redact(clean))
        return {"plan_id": f"pl-{uuid.uuid4().hex[:12]}", "summary": redact(report.summary)[:500],
                "files_planned": list(dict.fromkeys(files)),
                "risks": [redact(x)[:250] for x in risks[:12] if isinstance(x, str)] if isinstance(risks, list) else []}

    def _run_cycle_worker(self, start_cmd: dict[str, Any], effective_cfg: Config) -> None:
        report: Report | None = None
        stop_reason = "error"
        aborted = False
        effect = "none"
        journal: WriteJournal | None = None
        advanced = self.cycle_profile == "advanced"
        try:
            if advanced:
                assert self.registry is not None and self.token is not None and self.ledger is not None
            assert self.steer_store is not None and self.cancel is not None and self.session_dir is not None
            assert self._role_registry is not None and self._cycle_dir is not None
            if advanced:
                journal = WriteJournal(self._cycle_dir, authority=self.registry.write_authority(self.token.cycle_id))
                if self.permission_mode != "read_only":
                    journal.recover(self.workspace)
                    journal.collect_orphans()
            else:
                # Simple has no rewind/rollback receipts; atomic writes and checkpoints stay.
                journal = SimpleWriteJournal()
            folder_token = self.token.folder_token if self.token is not None else folder_token_for(self.workspace)
            net_mode = start_cmd["network"]

            def network_ask(action: str, _url: str, host: str) -> str:
                safe_host = redact(host)[:150]
                return self._request_permission(action, f"Connect to public host {safe_host}")

            capabilities = workspace_capabilities(effective_cfg, network_mode=net_mode,
                 ask_network=network_ask, registry=self._role_registry,
                 trusted_commands=self._trusted_project_commands, diagnostic=self._log_err)
            changed: set[str] = set()
            manifest = None
            executed = False
            phase_offset = 0

            def checkpoint(_step: int, reason: str) -> None:
                self._last_checkpoint = {"step": self.step, "ts": utc_now_iso()}
                self._emit_event("checkpoint", {"path": "checkpoint.json", "reason": reason, "durable": True}, step=self.step)
                self._sync_background_questions()

            def write_done(rel: str) -> None:
                changed.add(rel)
                self._failure_guard.record_edit()

            def before_write(rel: str) -> None:
                if manifest is None:
                    raise ToolError("write blocked until the pre-edit snapshot exists")
                for item in manifest.excluded:
                    if rel == item.path or rel.startswith(item.path + "/"):
                        raise ToolError("write blocked: target was excluded from the cycle snapshot")

            def _observer(seq: int, kind: str, summary: str) -> None:
                with self._state_lock:
                    self.step = max(self.step, phase_offset + int(seq))
                    if kind == "checkpoint":
                        self._last_checkpoint = {"step": self.step, "ts": utc_now_iso()}
                    if "ошибка" in str(summary).lower() or kind == "tool_error":
                        sig = normalize_failure_signature(kind, kind, str(summary))
                        if self._failure_guard.record_failure(sig):
                            if self.cancel is not None:
                                self._fatal_limit_reason = "verification_failed"
                                self.cancel.request("graceful", reason="verification_failed")
                if kind == "checkpoint":
                    self._emit_event("checkpoint", {"step": self.step, "path": "checkpoint.json", "reason": "cadence", "durable": True}, step=self.step)
                else:
                    self._emit_event("step", {"step": self.step, "action": kind[:80], "phase": "completed", "note": redact(summary)[:200]}, step=self.step)
                if not advanced:
                    self._capture_simple_snapshot(self.step)

            def _steer_applied(request_ids) -> None:
                for request_id in request_ids:
                    self._emit_event("steer.applied", {"request_id": request_id, "step": self.step}, step=self.step)

            wait_window_s = float(getattr(effective_cfg, "model_wait_window_s", 0.0) or 0.0)

            def _make_http_model(m_cfg: ModelConfig) -> HttpModel:
                return HttpModel(
                    m_cfg,
                    wait_window_s=wait_window_s,
                    sleep=self._interruptible_sleep,
                    clock=self._clock,
                    on_wait=lambda a, d, r: self._emit_event("provider.retry", {
                        "attempt": a, "max_attempts": max(1, int(wait_window_s)),
                        "delay_ms": int(round(d * 1000)), "reason": r,
                        "provider": urlsplit(m_cfg.base_url).hostname or "configured-provider",
                        "model": m_cfg.model,
                    }, step=self.step),
                )

            base_deps = (
                self.deps_factory(effective_cfg, start_cmd)
                if self.deps_factory is not None
                else Deps(
                    model=_make_http_model(effective_cfg.model),
                    approval_mode=self.engine_approval,
                    out=self._log_err,
                )
            )
            btw_timeout = None if effective_cfg.model.timeout is None else min(12, effective_cfg.model.timeout)
            self._btw_model = (base_deps.model if self.deps_factory is not None else
                               HttpModel(replace(effective_cfg.model, timeout=btw_timeout), wait_window_s=0.0))
            proxied_model = self._model_for_cycle(
                base_deps.model, effective_cfg.model,
                effective_cfg.fallback_model if self.deps_factory is None else None,
                wait_window_s=wait_window_s,
            )
            role_routes: dict[str, tuple[Any, ModelConfig]] = {effective_cfg.model.model: (proxied_model, effective_cfg.model)}

            def role_model(model_id: str) -> tuple[Any, ModelConfig]:
                if model_id not in role_routes:
                    if base_deps.role_model_factory is not None:
                        selected, cfg = base_deps.role_model_factory(model_id)
                    elif self.deps_factory is None and effective_cfg.mini_model is not None and model_id == effective_cfg.mini_model.model:
                        cfg = effective_cfg.mini_model
                        selected = _make_http_model(cfg)
                    else:
                        return proxied_model, effective_cfg.model
                    role_routes[model_id] = self._model_for_cycle(selected, cfg, wait_window_s=wait_window_s), cfg
                return role_routes[model_id]

            # The optional route is a complete endpoint/configuration, not a model-id alias.
            mini_model = None
            if effective_cfg.mini_model is not None:
                mini_cfg = effective_cfg.mini_model
                selected_mini = (_make_http_model(mini_cfg) if self.deps_factory is None else base_deps.mini_model)
                if selected_mini is not None:
                    mini_model = self._model_for_cycle(selected_mini, mini_cfg, wait_window_s=wait_window_s)

            def route_model(route_cfg: ModelConfig) -> tuple[Any, ModelConfig]:
                """S135-07: architect/editor routes use their own configured provider."""
                cache_key = f"route:{route_cfg.base_url}:{route_cfg.model}"
                if cache_key not in role_routes:
                    role_routes[cache_key] = (self._model_for_cycle(
                        _make_http_model(route_cfg), route_cfg, wait_window_s=wait_window_s), route_cfg)
                return role_routes[cache_key]

            def _child_observer(event_name: str, payload: dict[str, Any]) -> None:
                cid = str(payload.get("child_id") or "")
                with self._state_lock:
                    if cid:
                        prev = self._children.get(cid, {})
                        if event_name == "child.started":
                            self._children[cid] = {
                                "child_id": cid,
                                "parent": payload.get("parent", prev.get("parent", "root")),
                                "role": payload.get("role", prev.get("role", "")),
                                "goal": payload.get("goal", prev.get("goal", "")),
                                "background": bool(payload.get("background", False)),
                                "state": "running",
                            }
                        elif event_name == "child.finished":
                            self._children[cid] = {
                                **prev,
                                "child_id": cid,
                                "state": payload.get("status", "completed"),
                                **({"summary": payload["summary"]} if payload.get("summary") else {}),
                            }
                self._emit_event(event_name, payload, step=self.step)

            def _make_run_deps(allowed_override: frozenset[str] | None, *, read_only_phase: bool,
                               phase: str | None = "build") -> Deps:
                allowed = (
                    allowed_override
                    if allowed_override is not None
                    else self._role_registry.allowed_tools(str(start_cmd["role"]), is_root=True)
                )
                port_web = capabilities.web if not read_only_phase else None
                # Pinned HTTP is the default sidecar network transport. Existing browser drivers are
                # not automatically admitted because browser connections cannot use the pinned IP.
                allowed = allowed - {"browser_open", "browser_click", "browser_type", "browser_screenshot"}
                if port_web is None:
                    allowed = allowed - {"web_search", "web_fetch"}
                if base_deps.allowed_tools is not None:
                    allowed &= base_deps.allowed_tools
                mcp_call = None
                executor = self._cycle_mcp_executor
                if not read_only_phase and self._cycle_mcp_servers and executor is not None:
                    mcp = McpGate(self._cycle_mcp_servers, permission_mode=self.permission_mode,
                                  artifacts_dir=self._cycle_dir / "mcp-artifacts")
                    def invoke(server: str, tool: str, arguments: dict[str, Any] | None = None) -> str:
                        try:
                            return mcp.call_tool(server, tool, executor, arguments=arguments)
                        except McpError as exc:
                            raise ToolError(str(exc)) from None
                    mcp_call = invoke
                return replace(
                    base_deps,
                    model=proxied_model, clock=self._clock,
                    browser=None, web=port_web,
                    file_claims=base_deps.file_claims or self._claim_store,
                    project_memory=capabilities.project_memory, skills_index=capabilities.skills_index,
                    project_commands=capabilities.project_commands, mcp_call=mcp_call,
                    role_model_factory=role_model,
                    mini_model=mini_model,
                    out=self._log_err if base_deps.out is print else base_deps.out,
                    steer=LocalSteerTransport(self.steer_store, on_applied=_steer_applied),
                    observer=_observer,
                    approval_mode="careful" if read_only_phase else self.engine_approval,
                    permission_mode="read_only" if read_only_phase else self.permission_mode,
                    confirm=self._confirm_handler if not read_only_phase else None,
                    confirm_action=self._confirm_action if not read_only_phase else None,
                    cancel=self.cancel, stop_after_model=True,
                    should_stop=self._should_stop,
                    registry=self._role_registry, folder_token=folder_token,
                    question_store=self._question_store,
                    write_journal=journal,
                    checkpoint_observer=checkpoint, write_observer=write_done,
                    before_write=before_write if advanced else None,
                    allowed_tools=allowed,
                    phase=phase,
                    plan_gate=self._plan_gate if phase == "plan" else None,
                    route_model_factory=route_model,
                    hooks=self._hooks,
                    child_observer=_child_observer,
                    stage_emitter=self._on_stage_event,
                    question_handler=self._question_handler,
                )

            def pre_edit_snapshot():
                # Advanced keeps the pre-edit cycle snapshot contract; simple relies on
                # the per-step history captured by `_observer` instead.
                return self._ensure_snapshot() if advanced else None

            assert self.session_id is not None
            base_sid = self.session_id
            state_dir = self.session_dir.parent
            goal = str(start_cmd["goal"])
            role = str(start_cmd["role"])
            requested_mode = start_cmd.get("mode")
            run_mode = str(requested_mode or "build").lower()
            if run_mode in ("plan", "architect") and not start_cmd.get("resume"):
                # S133-01/S135-06/S139-18: hard read-only Plan session. The loop
                # writes the plan file (plan_write) and pauses in waiting_plan;
                # plan.approve is the explicit transition to a separate act run.
                self._switch_session(state_dir, f"{base_sid}-plan", keep_steer=True)
                plan_prompt = (
                    f"{goal}\nPLAN MODE: do not modify workspace files. Inspect the workspace if needed, then "
                    'write the plan with the plan_write action: {"action":"plan_write","params":'
                    '{"plan":"<markdown plan>","summary":"...","files_planned":["relative/paths"],'
                    '"risks":["..."],"checks":["..."]}}. The owner reviews the plan file; after approval the '
                    "act phase applies it."
                )
                report = run_task(effective_cfg,
                                  _make_run_deps(PLAN_ALLOWED_ACTIONS, read_only_phase=True, phase="plan"),
                                  plan_prompt, self.session_id, role=role)
                approved = isinstance(report.report, dict) and bool(report.report.get("approved"))
                if approved and not self._should_stop() and self.permission_mode != "read_only":
                    plan_path = str(report.report.get("plan_path") or "")
                    plan_content = str(report.report.get("plan_content") or "")
                    self.plan_approved = True
                    self._switch_session(state_dir, f"{base_sid}-exec", keep_steer=True)
                    manifest = pre_edit_snapshot()
                    executed = True
                    report = run_task(
                        effective_cfg, _make_run_deps(None, read_only_phase=False, phase="build"),
                        f"{goal}\nOwner-approved plan ({plan_path}):\n{plan_content}", self.session_id, role=role)
            elif self.plan_before_edit and self.permission_mode != "read_only" and not start_cmd.get("resume"):
                revision = 1
                note = ""
                previous = ""
                while not self._should_stop():
                    phase_offset = self.step
                    self._switch_session(state_dir, f"{base_sid}-plan{revision}", keep_steer=True)
                    prompt = (f"{goal}\nRead-only planning phase. Do not make changes. Inspect the workspace if needed; "
                              "return finish with a plan summary and report={files_planned:[relative paths], risks:[strings]}.")
                    if note:
                        prompt += f"\nPrevious plan: {previous}\nOwner's revision request: {note}"
                    report = run_task(effective_cfg, _make_run_deps(READ_ONLY_TOOLS, read_only_phase=True),
                                      prompt, self.session_id, role=role)
                    if self._should_stop() or report.stop_reason != "finish" or report.partial:
                        break
                    with self._cond:
                        self._pending_plan = self._plan_payload(report)
                        self._plan_decision = None
                        self._plan_note = None
                        self.waiting_on = "plan"
                        self._emit_event("plan.ready", self._pending_plan, step=self.step)
                        while self._plan_decision is None and not self._should_stop():
                            if self.deadline_status()[0]:
                                self.cancel.request("graceful", reason="deadline")
                                break
                            self._cond.wait(timeout=0.1)
                        decision = self._plan_decision
                        note = self._plan_note or "Revise plan conservatively."
                        previous = self._pending_plan["summary"] if self._pending_plan else ""
                        self._pending_plan = None
                        self.waiting_on = "none"
                    if self._should_stop():
                        break
                    if decision == "approve":
                        self.plan_approved = True
                        phase_offset = self.step
                        self._switch_session(state_dir, f"{base_sid}-exec", keep_steer=True)
                        manifest = pre_edit_snapshot()
                        executed = True
                        report = run_task(effective_cfg, _make_run_deps(None, read_only_phase=False),
                                          f"{goal}\nOwner-approved plan: {previous}", self.session_id, role=role)
                        break
                    revision += 1
                    if revision > 99:
                        report = replace(report, partial=True, stop_reason="budget_exceeded", limitations="plan revision limit")
                        break
            else:
                manifest = pre_edit_snapshot()
                executed = True
                read_only = self.permission_mode == "read_only"
                resume_phase = (("plan" if run_mode in ("plan", "architect") else "build")
                                if requested_mode else None)
                run_deps = _make_run_deps(READ_ONLY_TOOLS if read_only else None, read_only_phase=read_only,
                                          phase=resume_phase)
                if start_cmd.get("resume"):
                    report = resume_task(effective_cfg, run_deps, self.session_id)
                else:
                    report = run_task(effective_cfg, run_deps, goal, self.session_id, role=role)
            if executed and report is not None and report.stop_reason == "finish" and not report.partial and not self._should_stop():
                def repair(item: FindingItem, digest: str, note: str) -> Report:
                    nonlocal phase_offset
                    phase_offset = self.step
                    # Never trust a caller-supplied path, raw finding body, or work from another session.
                    repair_sid = f"{base_sid[:44]}-fix-{uuid.uuid4().hex[:8]}"
                    self._switch_session(state_dir, repair_sid, keep_steer=True)
                    deps = replace(_make_run_deps(READ_ONLY_TOOLS | {"write"}, read_only_phase=False),
                                   repair_target=item.file, repair_digest=digest, approval_mode="careful",
                                   children=None, mcp_call=None, confirm_action=self._confirm_action)
                    prompt = (f"Address owner-selected finding {item.finding_id}, scoped to "
                              f"{item.file}:{item.line_start}-{item.line_end}. Re-read that location; write no other file. "
                              "Finish with a concise summary of the confirmed edit or explain why it cannot be done.")
                    if note:
                        prompt += "\n" + untrusted("owner-triage-note", note)
                    return run_task(effective_cfg, deps, prompt, self.session_id, role=role)

                report = self._review_cycle(start_cmd, effective_cfg, report, proxied_model, sorted(changed), repair)
            if report is None and self._should_stop():
                report = Report("Stopped", True, "stopped", self.step, 0.0, self.session_id or "")

        except _BudgetExhaustedError as exc:
            report = Report(str(exc), True, exc.limit_kind, self.step, 0.0, self.session_id or "", "budget/deadline fuse triggered")
        except SessionError as exc:
            report = None
            self._drain_side_question()
            self._emit_event("error", {"code": "checkpoint_unreadable", "message": redact(str(exc)), "fatal": True}, step=self.step, partial=True)
            self.exit_code = 1
            return
        except Exception as exc:  # noqa: BLE001
            report = None
            self._drain_side_question()
            self._log_err(f"sidecar worker error: {type(exc).__name__}: {exc}")
            self._emit_event("error", {"code": "internal", "message": redact(f"{type(exc).__name__}: {exc}"), "fatal": True}, step=self.step, partial=True)
            self.exit_code = 1
            return
        finally:
            self._drain_side_question()
            if report is not None:
                stop_reason = self._fatal_limit_reason or report.stop_reason
                aborted = bool(report.aborted)
                effect = str(report.abort_effect or "none")
                self.aborted = aborted
                self.summary = redact(report.summary)
                self.limitations = redact(report.limitations)
                self.partial = bool(report.partial)
                if stop_reason in ("stopped", "user", "shutdown") or (self.cancel is not None and self.cancel.is_set):
                    term_reason = self.cancel.reason if (self.cancel and self.cancel.reason) else "user"
                    if term_reason not in ("user", "deadline", "window_close", "interrupt", "disconnect", "shutdown", "verification_failed"):
                        term_reason = "user"
                    self._record_clean_close()
                    self._emit_event(
                        "stopped",
                        {
                            "reason": term_reason,
                            "partial": True,
                            "aborted": aborted,
                            "effect": effect,
                            "last_checkpoint": self._last_checkpoint,
                            **({"aborted_step": report.aborted_step} if report.aborted_step is not None else {}),
                            **({"models_used": list(self._models_used)} if self._models_used else {}),
                        },
                        partial=True,
                        aborted=aborted,
                        effect=effect,
                    )
                    self.exit_code = 130 if term_reason == "interrupt" and aborted else 1
                else:
                    if stop_reason in ("finish", "budget_exceeded", "seconds_exhausted", "model_error", "protocol_errors",
                                       "verification_failed", "dispute_unresolved", "deadline", "no_progress", "waiting_resources"):
                        fin_sr = stop_reason
                    elif stop_reason in ("steps", "tokens_exhausted", "cycles_exhausted", "hard_usd", "usd"):
                        fin_sr = "budget_exceeded"
                    else:
                        fin_sr = "error"
                    exit_c = 0 if (fin_sr == "finish" and not report.partial) else 1
                    self._record_clean_close()
                    self._emit_event(
                        "finished",
                        {
                            "summary": redact(report.summary)[:4000],
                            "partial": bool(report.partial),
                            "stop_reason": fin_sr,
                            "exit_code": exit_c,
                            **({"suggestions": chips} if (chips := self._summary_suggestions()) else {}),
                            **({"limitations": redact(report.limitations)[:2000]} if report.limitations else {}),
                            **({"evidence": self._verification_evidence} if self._verification_evidence else {}),
                            **({"not_checked": self._not_checked} if self._not_checked else {}),
                            **({"models_used": list(self._models_used)} if self._models_used else {}),
                        },
                        partial=bool(report.partial),
                    )
                    self.exit_code = exit_c
            if journal is not None and self.permission_mode != "read_only":
                try:
                    journal.collect_orphans()
                except (ToolError, OSError) as exc:
                    self._log_err(f"write version cleanup skipped: {type(exc).__name__}")
            if self.registry is not None and self.token is not None:
                try:
                    term_status = "completed" if self.state == "completed" else "error" if self.state in ("error", "crashed") else "stopped"
                    self.registry.release(self.token, status=term_status)
                except Exception as exc:  # noqa: BLE001
                    self._log_err(f"cycle release failed: {type(exc).__name__}")
                else:
                    if self._global_registry is not None:
                        try:
                            self._global_registry.unregister(self.token.cycle_id, owner_nonce=self.token.owner_nonce)
                        except Exception as exc:  # noqa: BLE001
                            self._log_err(f"global cycle release failed: {type(exc).__name__}")
                self.registry = None
                self._global_registry = None
                self._stop_signal_path = None
                self.token = None
            if not advanced:
                self._release_simple_lock()
            try:
                self._hooks.dispatch_with_budget(
                    "SessionEnd",
                    {"cycle": self.cycle_id, "session": self.session_id, "step": self.step, "agent_id": "root"},
                    budget_ms=CLOSE_HOOK_BUDGET_MS,
                    cwd=self.workspace,
                    clock=self._clock,
                )
            except Exception:  # noqa: BLE001
                pass
            with self._state_lock:
                self._cond.notify_all()

    def _findings_payload(self, awaiting: bool) -> dict[str, Any]:
        assert self._findings is not None
        return {**self._findings.to_dict(), "awaiting_triage": awaiting}

    def _clean_findings(self, envelope: FindingsEnvelope) -> FindingsEnvelope:
        self._finding_hashes.clear()
        rows: list[FindingItem] = []
        seen: set[str] = set()
        for item in envelope.findings[:18]:
            if item.finding_id in seen:
                continue
            seen.add(item.finding_id)
            rel, first, last = item.file, item.line_start, item.line_end
            digest = None
            if rel and first is not None and last is not None and 1 <= first <= last <= 10**6:
                try:
                    if canonical_write_path(self.workspace, rel) == rel:
                        data, digest, _ = safe_open_read_bytes(self.workspace, rel, max_bytes=1_000_000)
                        if last > len(data.splitlines()) or "\x00" in data.decode("utf-8"):
                            digest = None
                except (ValueError, OSError, ToolError):
                    digest = None
            if digest and redact(rel or "") == rel:
                self._finding_hashes[item.finding_id] = digest
            rows.append(replace(item, title=redact(item.title), reason=redact(item.reason),
                                file=redact(rel) if rel else None, verified_location=item.finding_id in self._finding_hashes,
                                source_role=redact(item.source_role)[:64],
                                evidence=redact(item.evidence) if item.evidence else None,
                                suggested_fix=redact(item.suggested_fix) if item.suggested_fix else None))
        return FindingsEnvelope(envelope.verdict, redact(envelope.summary)[:450], rows,
                                [redact(r)[:200] for r in envelope.recommendations[:10]])

    def _review_cycle(self, cmd: dict[str, Any], cfg: Config, report: Report, model: _SidecarModelProxy,
                      changed: list[str], repair: Callable[[FindingItem, str, str], Report]) -> Report:
        policy = cmd.get("verification_policy") or {}
        raw = parse_findings_envelope(report.report, source_role=str(cmd["role"]))
        review = policy.get("review", False)
        digest = policy.get("allowlist_sha256")
        runner = None
        checks: list[str] = []
        verification_ok = False
        if digest:
            checks = sorted(cfg.verification.allowlist)
            if self.permission_mode == "read_only" or self._role_registry.get(str(cmd["role"])).read_only:
                self._not_checked.append("verification disabled in read_only")
            elif not checks or digest != compute_allowlist_sha256(cfg.verification.allowlist):
                return replace(report, partial=True, stop_reason="verification_failed", limitations="verification allowlist is not trusted")
            else:
                assert self._cycle_dir is not None
                runner = VerificationRunner(self.workspace, VerificationPolicy(cfg.verification.allowlist, digest),
                                            trusted_sha256=digest, artifacts_dir=self._cycle_dir / "verification",
                                            permission_mode=self.permission_mode, cancel=self.cancel)
        arbiter = ArbiterEscalator()
        max_repairs = policy.get("max_verify_retries", 0)
        # One owner-directed repair is available even without requesting automatic verification retries.
        for attempt in range(2):
            if self._should_stop():
                return report
            if self.deadline_status()[0]:
                return replace(report, partial=True, stop_reason="deadline", limitations="deadline reached before review completed")
            for check_id in checks if runner else ():
                if self._should_stop() or self.deadline_status()[0]:
                    self._not_checked.append(check_id)
                    continue
                if self.permission_mode == "ask" and not self._confirm_handler(f"verify {check_id}", "Run trusted local verification"):
                    self._not_checked.append(check_id)
                    continue
                if self._deadline_at is not None:
                    runner.timeout_s = min(60.0, max(0.1, self._deadline_at - self._clock()))
                outcome = runner.run(check_id)
                self._verification_evidence.append(outcome.to_evidence_dict())
            if runner:
                last_for_id = {row["check_id"]: row["status"] for row in self._verification_evidence}
                verification_ok = not self._not_checked and all(last_for_id.get(check) == "pass" for check in checks)
            if self._should_stop():
                return report
            if review:
                result = ReviewerSession(workspace=self.workspace,
                    model=lambda *, messages, **_: model.complete(messages).text).run(
                        goal=redact(str(cmd["goal"])), changed_files=changed,
                        diff_summary="Local check outcomes: " + ", ".join(
                            f"{row['check_id']}: {row['status']}" for row in self._verification_evidence[-20:]),
                    )
                raw = result.envelope
                if result.verdict == "fail":
                    arbiter.record_disagreement("review verdict", report.summary, raw.summary)
            if attempt and not review and runner and verification_ok and self._findings is not None:
                # Verification re-ran successfully; do not claim the selected finding fixed without review evidence.
                raw = FindingsEnvelope(None, "Scoped repair ran; finding resolution was not independently reviewed.",
                                       [replace(x, status="clarify") if x.status == "open" else x for x in self._findings.findings])
            writable = self.permission_mode != "read_only" and not self._role_registry.get(str(cmd["role"])).read_only
            with self._cond:
                if raw.findings or raw.verdict or self._findings is not None:
                    self._findings = self._clean_findings(raw)
                    wait = float(policy.get("triage_timeout_s", 15.0))
                    pending = (not attempt and writable and wait > 0 and bool(self._finding_hashes)
                               and any(x.status == "open" for x in self._findings.findings))
                    self._triage_deadline = self._clock() + wait if pending else None
                    if pending:
                        self.waiting_on = "review"
                    self._emit_event("findings", self._findings_payload(pending), step=self.step)
                    while pending and self._fix_request is None and not self._should_stop():
                        if (self._clock() >= self._triage_deadline or self.deadline_status()[0]
                                or not any(x.status == "open" and x.verified_location for x in self._findings.findings)):
                            break
                        self._cond.wait(timeout=0.1)
                    if pending:
                        self._triage_deadline = None
                        self.waiting_on = "none"
                        self._emit_event("findings", self._findings_payload(False), step=self.step)
                requested, self._fix_request = self._fix_request, None
            if requested is None or self._should_stop():
                break
            report = repair(*requested)
            if report.stop_reason != "finish" or report.partial:
                return report
            changed = sorted(set(changed) | {requested[0].file})
            if not review and not runner:
                self._not_checked.append("repair was not independently verified")
                return report
            if runner and max_repairs == 0:
                self._not_checked.append("verification policy does not allow a rerun")
                return replace(report, partial=True, stop_reason="verification_failed", limitations="repair not re-verified")
        if arbiter.should_escalate() and not self._should_stop():
            dispute_id = f"dispute-{uuid.uuid4().hex[:10]}"
            self._emit_event("arbiter.started", {"dispute_id": dispute_id, "round": arbiter.count,
                                                 "roles": ["implementer", "reviewer", "arbiter"]}, step=self.step)
            adjudicated = arbiter.resolve()
            self._emit_event("arbiter.finished", {"dispute_id": dispute_id, "verdict": "uphold_reviewer",
                                                  "summary": adjudicated.resolution}, step=self.step)
            return replace(report, partial=True, stop_reason="dispute_unresolved", limitations=adjudicated.resolution)
        if runner and not verification_ok:
            return replace(report, partial=True, stop_reason="verification_failed", limitations="required checks did not pass")
        if review and (raw.verdict != "pass" or any(x.status == "open" and x.severity in ("critical", "high") for x in raw.findings)):
            return replace(report, partial=True, stop_reason="verification_failed", limitations="review did not pass")
        return report

    def _handle_findings_triage(self, cmd: dict[str, Any]) -> None:
        fid, action = cmd["finding_id"], cmd["action"]
        with self._cond:
            item = next((x for x in self._findings.findings if x.finding_id == fid), None) if self._findings else None
            if item is None:
                self._rpc_err(cmd["id"], cmd["cmd"], "invalid_request", "finding is not in this cycle")
                return
            if action == "fix":
                try:
                    if (self.state != "waiting_review" or self._triage_deadline is None or self._fix_request is not None
                            or self._clock() >= self._triage_deadline or self._should_stop() or self.deadline_status()[0]
                            or item.status != "open"):
                        raise FindingsError("invalid_request", "triage window is closed")
                    payload = build_safe_steer_payload(item, permission=self.permission_mode, state=self.state,
                                                       note=cmd.get("note"))
                    for key in ("safe_rel_path", "line_start", "line_end"):
                        if cmd.get(key) is not None and cmd[key] != payload[key]:
                            raise FindingsError("invalid_request", "finding location does not match review")
                    digest = self._finding_hashes[fid]
                    if workspace_file_sha256(self.workspace, payload["safe_rel_path"]) != digest:
                        raise FindingsError("invalid_request", "reviewed file changed; review again")
                    self._fix_request = item, digest, redact(payload.get("note", ""))
                except (FindingsError, KeyError, ToolError) as exc:
                    self._rpc_err(cmd["id"], cmd["cmd"], getattr(exc, "code", "invalid_request"), str(exc))
                    return
                status = "queued"
            else:
                status = "dismissed" if action == "dismiss" else "clarify"
                self._findings = replace(self._findings, findings=[replace(x, status=status) if x.finding_id == fid else x
                                                                  for x in self._findings.findings])
            self._rpc_ok(cmd["id"], cmd["cmd"], {"finding_id": fid, "action": action, "status": status})
            if action != "fix" and self.state not in TERMINAL_CYCLE_STATES:
                self._emit_event("findings", self._findings_payload(self.state == "waiting_review"), step=self.step)
            self._cond.notify_all()

    def _record_clean_close(self) -> None:
        with self._state_lock:
            if self.session_dir is None:
                return
            cp_path = self.session_dir / "checkpoint.json"
            if not cp_path.is_file():
                return
            try:
                cp = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(cp, dict) and not self._clean_close:
                    cp["clean_close"] = True
                    cp["clean_close_at"] = utc_now_iso()
                    atomic_write_text(cp_path, json.dumps(cp, ensure_ascii=False, indent=2) + "\n", mode=0o600, create_parents=False)
                    self._clean_close = True
            except (OSError, ValueError, ToolError):
                pass

    def handle_command(self, line: str) -> None:
        raw_bytes = line.encode("utf-8", errors="replace")
        if len(raw_bytes) + 1 > MAX_FRAME_BYTES:
            self._rpc_err("unknown", "unknown", "payload_too_large", "command frame exceeds 64 KiB")
            return
        try:
            obj = json.loads(line)
        except ValueError as exc:
            self._rpc_err("unknown", "unknown", "invalid_request", f"invalid JSON: {exc}")
            return
        if not isinstance(obj, dict):
            self._rpc_err("unknown", "unknown", "invalid_request", "command must be JSON object")
            return
        cmd_id = str(obj.get("id") or "")[:200]
        cmd_name = str(obj.get("cmd") or "")[:80]

        with self._state_lock:
            if cmd_id and cmd_id in self._rpc_cache:
                self._write_json_line(self._rpc_cache[cmd_id])
                return

        try:
            fine_approval = None
            if obj.get("cmd") == "start" and obj.get("engine_approval") in ("smart", "always"):
                # The shared protocol validator knows careful/ultra only; the finer mode is checked here.
                fine_approval = resolve_engine_approval(obj.get("permission"), obj["engine_approval"])
                obj = {k: v for k, v in obj.items() if k != "engine_approval"}
            validated = validate_command(obj, state=self.state, permission=self.permission_mode)
            if fine_approval is not None:
                validated = {**validated, "engine_approval": fine_approval}
        except ProtocolValidationError as exc:
            self._rpc_err(cmd_id or "unknown", cmd_name or "unknown", exc.code, str(exc))
            return

        cmd = validated["cmd"]
        if cmd == "start":
            self._handle_start(validated)
        elif cmd == "btw":
            self._handle_btw(validated)
        elif cmd == "steer":
            self._handle_steer(validated)
        elif cmd == "stop":
            self._handle_stop(validated)
        elif cmd == "permission":
            self._handle_permission(validated)
        elif cmd == "answer":
            self._handle_answer(validated)
        elif cmd == "plan.approve":
            self._handle_plan_approve(validated)
        elif cmd == "limits.update":
            self._handle_limits_update(validated)
        elif cmd == "findings.triage":
            self._handle_findings_triage(validated)
        elif cmd == "status":
            self._handle_status(validated)
        elif cmd == "shutdown":
            self._handle_shutdown(validated)
        else:
            self._rpc_err(cmd_id, cmd, "unsupported", f"command {cmd} unsupported in this phase")

    def _handle_start(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        with self._state_lock:
            if self._worker is not None and self._worker.is_alive():
                self._rpc_err(cmd_id, "start", "cycle_active", "cycle already running in this sidecar")
                return

            ws = Path(os.path.realpath(str(cmd["workspace"])))
            if not ws.is_dir():
                self._rpc_err(cmd_id, "start", "invalid_request", "workspace directory not found")
                return
            expected_ft = folder_token_for(ws)
            given_ft = cmd.get("folder_token")
            if given_ft and given_ft != expected_ft:
                self._rpc_err(cmd_id, "start", "forbidden", "folder_token mismatch")
                return
            role = str(cmd["role"])
            try:
                workspace_roles = default_registry(ws)
                workspace_roles.get(role)
            except (RoleNotFoundError, ValueError, OSError) as exc:
                self._rpc_err(cmd_id, "start", "invalid_request", str(exc))
                return

            perm = str(cmd["permission"])
            mcp_servers, mcp_executor = self._mcp_servers, self._mcp_executor
            if self._trusted_mcp_file is not None and perm != "read_only":
                from sqwidix.mcp import mcp_executor as build_mcp_executor
                from sqwidix.mcp_stdio import load_trusted_mcp_file
                from sqwidix.network_gate import NetworkGate

                try:
                    mcp_servers = load_trusted_mcp_file(self._trusted_mcp_file, workspace=ws)
                except (McpError, OSError, ValueError):
                    self._rpc_err(cmd_id, "start", "forbidden", "invalid trusted MCP configuration")
                    return
                state = Path(self.cfg.session.dir).resolve()

                def network_ask(action: str, _url: str, host: str) -> str:
                    return self._request_permission(action, f"Connect to public host {redact(host)[:150]}")

                # S134-08: HTTP MCP runs only behind this gate (default-deny, pinned IP).
                gate = NetworkGate(app_data_dir=state, folder_token=expected_ft,
                                   enabled=str(cmd.get("network") or "denied") == "gate",
                                   ask_fn=network_ask, clock=self._clock)
                mcp_executor = build_mcp_executor(gate)
            eng_app = resolve_engine_approval(perm, cmd.get("engine_approval"))
            resume = bool(cmd.get("resume"))
            requested_sid = cmd.get("session")
            if resume and not requested_sid:
                if self.workspace == ws and self.cycle_id == cmd["cycle"]:
                    requested_sid = self.session_id
                if not requested_sid:
                    self._rpc_err(cmd_id, "start", "invalid_request", "resume requires the prior session")
                    return
            sid = str(requested_sid or f"cy-{uuid.uuid4().hex[:10]}")
            state_dir = Path(self.cfg.session.dir).resolve()
            suffix_reserve = 7 if cmd.get("plan_before_edit") and not cmd.get("resume") else 0
            if not SESSION_ID.fullmatch(sid) or len(sid) + suffix_reserve > 64:
                self._rpc_err(cmd_id, "start", "invalid_request", "session identifier too long for phase suffix")
                return
            if cmd.get("resume") and len(sid) <= 59 and not (state_dir / sid / "checkpoint.json").is_file():
                if (state_dir / f"{sid}-exec" / "checkpoint.json").is_file():
                    sid += "-exec"
            workspace_state = ws / ".harness"
            if (state_dir / sid).is_symlink() or (perm != "read_only" and any(
                p.is_symlink() for p in (workspace_state, workspace_state / "cycles", workspace_state / "cycles" / cmd["cycle"])
            )):
                self._rpc_err(cmd_id, "start", "forbidden", "unsafe cycle or session path")
                return
            if perm == "read_only" and (state_dir == ws or ws in state_dir.parents):
                self._rpc_err(cmd_id, "start", "forbidden", "read_only requires external state directory")
                return

            advanced = self.cycle_profile == "advanced"
            reg: CycleRegistry | None = None
            token: Any = None
            recovered: dict[str, Any] | None = None
            global_registry: GlobalCycleRegistry | None = None
            ledger: EventLedger | None = None
            cycle_dir: Path | None = None
            session_dir = state_dir / sid
            try:
                if advanced:
                    reg = CycleRegistry(ws, state_dir=state_dir, read_only=(perm == "read_only"))
                    cycle_dir = reg.cycle_dir(cmd["cycle"])
                    if not resume and ((session_dir / "checkpoint.json").exists() or (cycle_dir / "events.jsonl").exists()
                                       or (cmd.get("plan_before_edit") and (state_dir / f"{sid}-plan1" / "checkpoint.json").exists())):
                        self._rpc_err(cmd_id, "start", "invalid_request", "existing cycle or session requires resume")
                        return
                    # CycleRegistry MUST be claimed BEFORE HandoffStore inside run_task/resume_task.
                    token, recovered = reg.claim(str(cmd["cycle"]), sid)
                else:
                    # S133-13 simple: no cycle registry/ledger and no cycle directory.
                    cycle_dir = session_dir / "artifacts"
                    if not resume and ((session_dir / "checkpoint.json").exists()
                                       or (session_dir / "snapshots" / "index.json").exists()
                                       or (cmd.get("plan_before_edit") and (state_dir / f"{sid}-plan1" / "checkpoint.json").exists())):
                        self._rpc_err(cmd_id, "start", "invalid_request", "existing cycle or session requires resume")
                        return
                    # One lightweight workspace lock replaces CycleRegistry.claim here.
                    lock = SimpleWorkspaceLock(state_dir, ws, str(cmd["cycle"]))
                    if lock.acquire():
                        self._log_err("stale simple workspace lock recovered")
                    self.simple_lock = lock
            except CycleBusy:
                self.exit_code = 3
                self._rpc_err(cmd_id, "start", "cycle_busy", "another cycle is active for this workspace")
                return

            except (OSError, ValueError, ToolError) as exc:
                self._rpc_err(cmd_id, "start", "cycle_unavailable", f"cannot claim cycle: {type(exc).__name__}")
                return

            try:
                if advanced:
                    assert cycle_dir is not None
                    ledger = EventLedger(cycle_dir)
                    global_registry = GlobalCycleRegistry(state_dir)
                else:
                    self._event_seq = 0
                if resume:
                    if not session_dir.is_dir() or session_dir.is_symlink():
                        raise SessionError("missing or unsafe resume session")
                    raw_cp, _, _ = safe_open_read_bytes(session_dir, "checkpoint.json", max_bytes=8 * 1024 * 1024)
                    resume_cp = json.loads(raw_cp)
                    if not isinstance(resume_cp, dict) or resume_cp.get("folder_token") != expected_ft:
                        raise SessionError("resume checkpoint does not belong to this workspace")
                    if resume_cp.get("finished") is True:
                        raise SessionError("completed session cannot be resumed")
                    for key in ("tokens_total", "step", "usd"):
                        v = resume_cp.get(key, 0)
                        if type(v) not in (int, float) or not 0 <= v <= 10**14 or (key != "usd" and type(v) is not int):
                            raise SessionError("invalid checkpoint budget")
                    if re.search(r"-plan[0-9]+$", sid):
                        raise SessionError("interrupted planning must restart in a fresh plan cycle")
                    saved_permission = resume_cp.get("permission_mode")
                    order = ("read_only", "ask", "full")
                    if saved_permission not in order or order.index(perm) > order.index(saved_permission):
                        raise SessionError("resume would elevate checkpoint permissions")
                    role = resume_cp.get("role")
                    workspace_roles.get(role)
                    cmd = {**cmd, "role": role}
                else:
                    resume_cp = {}
                steer_store, question_store = SteerStore(session_dir), QuestionStore(session_dir)
                if advanced:
                    assert global_registry is not None and token is not None
                    global_registry.register(token)
            except Exception as exc:
                if advanced and reg is not None and token is not None:
                    try:
                        reg.release(token, status="stopped")
                    except (OSError, CycleProtocolError, ToolError):
                        self._log_err("failed to release uninitialized cycle")
                if not advanced:
                    self._release_simple_lock()
                code = "checkpoint_unreadable" if isinstance(exc, SessionError) else "cycle_unavailable"
                self._rpc_err(cmd_id, "start", code, str(exc) if isinstance(exc, SessionError) else f"failed to initialize cycle: {type(exc).__name__}")
                return
            self.registry, self._global_registry, self.token = reg, global_registry, token
            self._cycle_dir = cycle_dir
            self._stop_signal_path = (
                global_registry.stop_signal_path(token) if advanced and global_registry is not None and token is not None else None
            )
            self._role_registry = workspace_roles
            self._cycle_mcp_servers, self._cycle_mcp_executor = mcp_servers, mcp_executor
            self.ledger = ledger
            self.cycle_id = token.cycle_id if token is not None else str(cmd["cycle"])
            self.workspace = ws
            self._btw_model = None
            self._idle = WorkerIdleClassifier(clock=self._clock)
            self._claim_store = None
            self._claim_workspace = ws
            if not state_dir.is_relative_to(ws):
                try:
                    claim_dir = state_dir / ("claims-" + folder_token_for(ws).split(":")[-1])
                    if not any(path.is_symlink() for path in (claim_dir, claim_dir / "claims", claim_dir / "steps")):
                        self._claim_store = FileClaimStore(claim_dir)
                except OSError:
                    pass
            self.session_id, self.session_dir = sid, session_dir
            self.steer_store, self._question_store = steer_store, question_store
            self._question_answers.clear()
            self._announced_background.clear()
            self._resolved_background.clear()
            self._active_question_id = None
            self.permission_mode = perm
            self.engine_approval = eng_app
            self.plan_before_edit = bool(cmd.get("plan_before_edit", False))
            self.plan_approved = False
            self._current_stage = None
            self._pending_plan = None
            self._plan_decision = self._plan_note = None
            self._pending_permission = None
            self._permission_deadline = None
            self._perm_decisions.clear()
            self._session_allow_actions.clear()
            previous_rows = ledger.read_from() if resume and ledger is not None else []
            self._tokens_used = sum(int(ev.get("tokens_in", 0)) + int(ev.get("tokens_out", 0)) for ev in previous_rows if ev.get("event") == "usage")
            self._tokens_used = max(self._tokens_used, resume_cp.get("tokens_total", 0) or 0)
            self._usd_used = max(sum(float(ev.get("usd") or 0) for ev in previous_rows if ev.get("event") == "usage"),
                                 resume_cp.get("usd", 0) or 0)
            self._model_steps_used = max(sum(ev.get("event") == "usage" for ev in previous_rows), resume_cp.get("step", 0) or 0)
            self.step = max(
                max((ev.get("step", 0) or 0 for ev in previous_rows), default=0),
                int(resume_cp.get("step", 0) or 0) if not advanced else 0,
            )
            self._warned_limits.clear()
            self._models_used.clear()
            self._children.clear()
            self._failure_guard = RepeatedFailureGuard(max_identical=2)
            self._last_checkpoint = None
            self._findings = self._fix_request = self._triage_deadline = None
            self._finding_hashes.clear()
            self._verification_evidence.clear()
            self._not_checked.clear()
            self.aborted = self.partial = False
            self.summary = self.limitations = ""
            self.exit_code = 0
            self.cancel = CancelToken()
            self.usage_tracked = bool(cmd.get("usage_tracked", True))
            lim = {key: getattr(self.cfg.limits, key) for key in ("steps", "seconds", "minutes", "usd", "hard_usd")
                   if getattr(self.cfg.limits, key) is not None}
            for key, value in (cmd.get("limits") or {}).items():
                lim[key] = min(value, lim[key]) if key in lim else value
            if cmd["deadline"]["kind"] == "until_stop" and not self.usage_tracked and "steps" not in lim and "minutes" not in lim:
                lim["steps"] = DEFAULT_UNTIL_STOP_STEPS
                lim["minutes"] = DEFAULT_UNTIL_STOP_MINUTES
            if cmd["deadline"]["kind"] == "minutes":
                requested_minutes = cmd["deadline"]["minutes"]
                lim["minutes"] = min(lim.get("minutes", requested_minutes), requested_minutes)
            self.limits_dict = lim
            self._cycle_started_at = self._clock()
            self._closing_cycle = False
            self._draining = False
            self._clean_close = False
            self._fatal_limit_reason = None
            if advanced:
                self.simple_history = None
            else:
                try:
                    self.simple_history = SimpleCycleHistory(session_dir / "snapshots", ws)
                except Exception as exc:  # noqa: BLE001 — a broken history must not block the run
                    self.simple_history = None
                    self._log_err(f"simple cycle history unavailable: {type(exc).__name__}")
            duration = min(lim.get("seconds", math.inf), lim.get("minutes", math.inf) * 60.0)
            self._deadline_at = self._cycle_started_at + duration if math.isfinite(duration) else None

            try:
                self._hooks.dispatch_with_budget(
                    "SessionStart",
                    {"cycle": self.cycle_id, "session": self.session_id, "agent_id": "root"},
                    budget_ms=CLOSE_HOOK_BUDGET_MS,
                    cwd=ws,
                    clock=self._clock,
                )
            except Exception:  # noqa: BLE001
                pass
            self.state = "starting"
            self.waiting_on = "none"

            eff_cfg = replace(
                self.cfg,
                workspace=replace(self.cfg.workspace, root=str(ws)),
                limits=Limits(
                    steps=lim.get("steps") or self.cfg.limits.steps,
                    minutes=lim.get("minutes") or self.cfg.limits.minutes,
                    tokens=lim.get("tokens") or self.cfg.limits.tokens,
                    seconds=lim.get("seconds") or self.cfg.limits.seconds,
                    usd=lim.get("usd") or self.cfg.limits.usd,
                    hard_usd=self.cfg.limits.hard_usd,
                    max_children=self.cfg.limits.max_children,
                    max_depth=self.cfg.limits.max_depth,
                    cycles=self.cfg.limits.cycles,
                ),
            )

            self._rpc_ok(cmd_id, "start", {"cycle": self.cycle_id, "session": self.session_id})
            if not resume:
                self._emit_event(
                    "cycle.started",
                    {
                    "goal": redact(str(cmd["goal"])),
                    "session": self.session_id,
                    "permission": perm,
                    "engine_approval": eng_app,
                    "deadline": cmd["deadline"],
                    "stages": list(cmd.get("stages") or []),
                },
                    step=0,
                )
            else:
                self._emit_event("cycle.resumed", {"from_step": resume_cp.get("step", 0), "stage": resume_cp.get("stage")}, step=self.step)
            if recovered is not None:
                self._emit_event(
                    "cycle.recovered",
                    {"previous_cycle": recovered["previous_cycle"], "checkpoint": {"step": 0}, "warning": recovered["warning"]},
                    step=0,
                )
            if not advanced:
                if self.simple_history is None:
                    self._emit_event("error", {
                        "code": "snapshot_failed",
                        "message": "snapshot_failed: history_unavailable",
                        "fatal": False,
                    }, step=self.step)
                elif not resume or not self.simple_history.entries:
                    # Baseline before the first write; a resume with existing history keeps its cursor.
                    self._capture_simple_snapshot(self.step)

            t = threading.Thread(target=self._run_cycle_worker, args=(cmd, eff_cfg), daemon=True, name="harness-sidecar-worker")
            self._worker = t
            try:
                t.start()
            except Exception:
                self._worker = None
                self._release_simple_lock()
                raise

    def _drain_side_question(self) -> None:
        with self._state_lock:
            self._closing_cycle = True
            worker = self._btw_worker
        if worker is not None and worker is not threading.current_thread():
            worker.join()

    def _handle_btw(self, cmd: dict[str, Any]) -> None:
        request_id = str(cmd["id"])
        with self._state_lock:
            model = getattr(self, "_btw_model", None)
            session_dir = self.session_dir
            if (model is None or session_dir is None or self._closing_cycle or self._should_stop()
                    or self.state in TERMINAL_CYCLE_STATES or self.state == "idle"):
                self._rpc_err(request_id, "btw", "cycle_terminal", "no active context")
                return
            if self._btw_worker is not None and self._btw_worker.is_alive():
                self._rpc_err(request_id, "btw", "side_question_busy", "another side question is running")
                return

            def answer() -> None:
                try:
                    history = []
                    try:
                        raw, _, _ = safe_open_read_bytes(session_dir, "checkpoint.json", max_bytes=8 * 1024 * 1024)
                        checkpoint = json.loads(raw)
                        if isinstance(checkpoint, dict) and isinstance(checkpoint.get("messages"), list):
                            history = normalize_history_messages(checkpoint["messages"])
                    except (OSError, ValueError, ToolError):
                        pass
                    result = run_btw(cmd["text"], model=model, history=history, tool_schemas=())
                    self._rpc_ok(request_id, "btw", {"answer": redact(result.answer)[:12000],
                                                     "ephemeral": True, "steps": result.steps})
                except Exception:
                    self._rpc_err(request_id, "btw", "side_question_failed", "side question failed")

            self._btw_worker = threading.Thread(target=answer, daemon=True, name="sqwidix-btw")
            self._btw_worker.start()

    def _handle_steer(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        with self._state_lock:
            if self.steer_store is None or self.state in TERMINAL_CYCLE_STATES or self.state == "idle":
                self._rpc_err(cmd_id, "steer", "cycle_terminal", "no active cycle")
                return
            try:
                item = self.steer_store.submit(str(cmd["request_id"]), str(cmd["kind"]), str(cmd["text"]))
            except SteerConflictError as exc:
                self._rpc_err(cmd_id, "steer", "invalid_request", str(exc))
                return
            except SteerQueueFullError as exc:
                self._rpc_err(cmd_id, "steer", "steer_queue_full", str(exc))
                return
            self._rpc_ok(cmd_id, "steer", {"request_id": item.override_id, "kind": cmd["kind"]})
            self._emit_event("steer.accepted", {"request_id": item.override_id, "kind": cmd["kind"]}, step=self.step)

    def _on_stage_event(self, event_name: str, payload: dict[str, Any]) -> None:
        sid = str(payload.get("stage_id") or "")
        if event_name == "stage.started":
            stage_obj = {
                "id": sid,
                "index": int(payload.get("index", 1)),
                "total": payload.get("total"),
                "title": str(payload.get("title") or sid),
                "status": "running",
            }
            with self._state_lock:
                self._current_stage = dict(stage_obj)
            self._emit_event("stage.started", {"stage": stage_obj}, step=self.step, stage_id=sid)
            return
        if event_name == "stage.finished":
            with self._state_lock:
                if self._current_stage and self._current_stage.get("id") == sid:
                    self._current_stage = {**self._current_stage, "status": payload.get("status", "done")}
            self._emit_event(
                "stage.finished",
                {"stage": sid, "status": str(payload.get("status") or "done"), "summary": str(payload.get("summary") or "")},
                step=self.step,
                stage_id=sid,
            )
            return
        self._emit_event(event_name, payload, step=self.step, stage_id=sid)

    def _sync_background_questions(self) -> None:
        with self._state_lock:
            store = self._question_store
            if store is None:
                return
            for question in store.pending():
                if question.background and question.question_id not in self._announced_background:
                    self._emit_event("question", question.to_public_dict(), step=question.step)
                    self._announced_background.add(question.question_id)
            for question in store.answered_background():
                if question.question_id not in self._resolved_background:
                    self._emit_event("question.answered", {
                        "question_id": question.question_id,
                        "answer": redact(question.answer_option_id or question.answer_text or ""),
                        "by": "owner",
                        "background": True,
                    }, step=self.step)
                    self._resolved_background.add(question.question_id)

    def _question_handler(self, q_dto: dict[str, Any]) -> dict[str, Any]:
        qid = str(q_dto["question_id"])
        with self._cond:
            assert self._question_store is not None
            self._active_question_id = qid
            self.waiting_on = "question"
            total = self.question_timeout_s
            deadline = None if total is None else self._clock() + total
            if self._deadline_at is not None:
                deadline = self._deadline_at if deadline is None else min(deadline, self._deadline_at)
            self._question_deadline = deadline
            self._emit_event("question", q_dto, step=self.step)
            while qid not in self._question_answers:
                resolved = self._question_store.get(qid)
                if resolved is not None and resolved.status == "answered":
                    self._question_answers[qid] = {
                        "question_id": qid,
                        "option_id": resolved.answer_option_id,
                        "text": resolved.answer_text,
                    }
                    self.waiting_on = "none"
                    self._emit_event("question.answered", {
                        "question_id": qid,
                        "answer": redact(resolved.answer_option_id or resolved.answer_text or ""),
                        "by": "owner",
                    }, step=self.step)
                    break
                stopped = self._should_stop()
                if stopped or (deadline is not None and self._clock() >= deadline):
                    self._question_store.cancel(qid)
                    self._active_question_id = self._question_deadline = None
                    self.waiting_on = "none"
                    self._emit_event("question.answered", {"question_id": qid, "answer": None, "by": "stop"}, step=self.step)
                    return {"question_id": qid, "status": "cancelled" if stopped else "timeout"}
                self._cond.wait(timeout=0.1)
            ans = self._question_answers.pop(qid)
            self._active_question_id = self._question_deadline = None
            self.waiting_on = "none"
            return ans

    def _handle_stop(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        with self._state_lock:
            if self.cancel is None or self.state == "idle" or self.state in TERMINAL_CYCLE_STATES:
                self._rpc_ok(cmd_id, "stop", {"mode": cmd["mode"], "state": self.state})
                return
            mode = str(cmd["mode"])
            reason = str(cmd.get("reason") or "user")
            self.cancel.request(mode, reason=reason)  # type: ignore[arg-type]
            if mode == "interrupt" and self._in_uninterruptible:
                self.cancel.mark_deferred("uninterruptible_boundary")
                self._emit_event(
                    "stop.deferred",
                    {"mode": mode, "request_id": cmd_id, "tool": "step", "effect": "unknown"},
                    step=self.step,
                )
            elif self.state not in TERMINAL_CYCLE_STATES:
                self._emit_event("stopping", {"mode": mode, "request_id": cmd_id, "target": "cycle"}, step=self.step)
            self._cond.notify_all()
            self._rpc_ok(cmd_id, "stop", {"mode": mode, "state": self.state})

    def _handle_answer(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        qid = str(cmd["question_id"])
        opt_id = cmd.get("option_id")
        txt = cmd.get("text")
        with self._state_lock:
            if self._question_store is None or self._should_stop():
                self._rpc_err(cmd_id, "answer", "invalid_request", f"unknown or inactive question_id {qid}")
                return
            background = self._question_store.get(qid)
            if background is not None and background.status == "answered":
                self._rpc_err(cmd_id, "answer", "question_already_answered", "An owner decision was already accepted. Refresh the task status.")
                return
            background_ok = (background is not None and background.background and background.status == "pending")
            if not background_ok and (self.state != "waiting_user" or self._active_question_id != qid
                                      or (self._question_deadline is not None
                                          and self._clock() >= self._question_deadline)):
                self._rpc_err(cmd_id, "answer", "invalid_request", f"unknown or inactive question_id {qid}")
                return
            try:
                resolved = self._question_store.answer(
                    qid,
                    option_id=str(opt_id) if opt_id is not None else None,
                    text=str(txt) if txt is not None else None,
                )
            except QuestionError as exc:
                self._rpc_err(cmd_id, "answer", "invalid_request", str(exc))
                return
            if not background_ok:
                self._question_answers[qid] = {
                    "question_id": resolved.question_id,
                    "option_id": resolved.answer_option_id,
                    "text": resolved.answer_text,
                }
                self.waiting_on = "none"
            if background_ok:
                self._resolved_background.add(qid)
            self._rpc_ok(cmd_id, "answer", {"question_id": qid, "answered": True})
            self._emit_event("question.answered", {"question_id": qid,
                             "answer": redact(resolved.answer_option_id or resolved.answer_text or ""), "by": "owner",
                             **({"background": True} if background_ok else {})}, step=self.step)

    def _handle_permission(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        pid = str(cmd["permission_id"])
        with self._state_lock:
            if (self._pending_permission is None or self._pending_permission.get("permission_id") != pid
                    or pid in self._perm_decisions or self._should_stop() or self._permission_deadline is None
                    or self._clock() >= self._permission_deadline):
                self._rpc_err(cmd_id, "permission", "permission_not_found", f"unknown permission_id {pid}")
                return
            self._perm_decisions[pid] = (str(cmd["decision"]), cmd.get("note"))
            self._cond.notify_all()
            self._rpc_ok(cmd_id, "permission", {"permission_id": pid, "decision": cmd["decision"]})

    def _plan_gate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """S139-18: hand a written plan to the owner and wait for `plan.approve`.

        Reuses the canonical `waiting_plan` state and `plan.ready`/`plan.approved`
        events; no second plan protocol is introduced.
        """
        protocol_payload = {key: payload.get(key) for key in ("plan_id", "summary", "files_planned", "risks")}
        with self._cond:
            self._pending_plan = protocol_payload
            self._plan_decision = None
            self._plan_note = None
            self.waiting_on = "plan"
            self._emit_event("plan.ready", protocol_payload, step=self.step)
            while self._plan_decision is None and not self._should_stop():
                if self.deadline_status()[0]:
                    self.cancel.request("graceful", reason="deadline")
                    break
                self._cond.wait(timeout=0.1)
            decision = self._plan_decision
            note = self._plan_note or ""
            self._pending_plan = None
            self.waiting_on = "none"
        if self._should_stop():
            return {"decision": "stop", "note": ""}
        return {"decision": decision or "stop", "note": note}

    def _handle_plan_approve(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        with self._state_lock:
            if (self.state != "waiting_plan" or self._pending_plan is None or self._should_stop()
                    or self._pending_plan["plan_id"] != cmd["plan_id"] or self.deadline_status()[0]):
                self._rpc_err(cmd_id, "plan.approve", "invalid_request", "plan is not current")
                return
            self._plan_decision = str(cmd["decision"])
            self._plan_note = redact(cmd["note"]) if cmd.get("note") else None
            self.waiting_on = "none"
            payload = {"plan_id": cmd["plan_id"], "decision": self._plan_decision}
            self._rpc_ok(cmd_id, "plan.approve", payload)
            self._emit_event("plan.approved", payload, step=self.step)

    def _handle_limits_update(self, cmd: dict[str, Any]) -> None:
        cmd_id = cmd["id"]
        with self._state_lock:
            new_lim = dict(cmd.get("limits") or {})
            for k, v in new_lim.items():
                if v is not None:
                    old_v = self.limits_dict.get(k)
                    self.limits_dict[k] = v
                    if old_v is None or (isinstance(v, (int, float)) and isinstance(old_v, (int, float)) and v > old_v):
                        self._warned_limits.discard(k)
            self._rpc_ok(cmd_id, "limits.update", {"limits": dict(self.limits_dict)})

    def _summary_suggestions(self) -> list[dict[str, Any]]:
        try:
            if self.session_dir is not None:
                raw, _, _ = safe_open_read_bytes(self.session_dir, SUMMARY_CARD_FILENAME, max_bytes=65536)
                body = json.loads(raw)
                if isinstance(body, dict) and isinstance(body.get("suggestions"), list):
                    return [{k: redact(v) if isinstance(v, str) else v for k, v in chip.items()}
                            for chip in build_suggestion_chips(body["suggestions"])]
        except (OSError, ValueError, ToolError):
            pass
        return []

    def _activity_payload(self) -> dict[str, Any]:
        working = self.state in {"running", "stalled"}
        idle = self._idle.classify().state if working and hasattr(self, "_idle") else "active"
        store = getattr(self, "_claim_store", None)
        claims = []
        if store is not None and self.session_dir is not None and self.state not in TERMINAL_CYCLE_STATES:
            workspace = getattr(self, "_claim_workspace", None)
            if workspace is not None:
                for claim in store.list_claims()[:24]:
                    path = Path(claim.path)
                    if path.is_relative_to(workspace):
                        claims.append({"path": str(path.relative_to(workspace))[:512],
                                       "tab_id": claim.tab_id, "worker_id": claim.worker_id,
                                       "expires_at": claim.expires_at})
        return {"idle": idle, "claims": claims}

    def _handle_status(self, cmd: dict[str, Any]) -> None:
        with self._state_lock:
            res = {
                "cycle": self.cycle_id,
                "session": self.session_id,
                "state": self.state,
                "step": self.step,
                "last_seq": self.ledger.last_seq() if self.ledger else self._event_seq,
                "stage": dict(self._current_stage) if self._current_stage else None,
                "children": list(self._children.values()),
                "pending_questions": [q.to_public_dict() for q in self._question_store.pending()
                                      if q.question_id == self._active_question_id or q.background] if self._question_store else [],
                "pending_permission": self._pending_permission,
                "pending_plan": self._pending_plan if self.state == "waiting_plan" else None,
                "findings": self._findings_payload(self.state == "waiting_review") if self._findings else None,
                "last_checkpoint": self._last_checkpoint,
                "waiting_on": self.waiting_on,
                **self._activity_payload(),
                "aborted": self.aborted,
                "partial": self.partial,
                **({"summary": self.summary} if self.summary else {}),
                **({"limitations": self.limitations} if self.limitations else {}),
                **({"models_used": list(self._models_used)} if self._models_used else {}),
            }
            self._rpc_ok(cmd["id"], "status", res)

    def _handle_shutdown(self, cmd: dict[str, Any]) -> None:
        with self._state_lock:
            self._shutdown_requested = True
            if self.cancel is not None and self.state not in TERMINAL_CYCLE_STATES:
                self.cancel.request("graceful", reason="shutdown")
            self._cond.notify_all()
            self._rpc_ok(cmd["id"], "shutdown", {"ok": True})

    def serve(self) -> int:
        """Main blocking JSONL event loop. Installs SIGTERM/SIGINT when in main thread."""
        prev_int = prev_term = None
        in_main = threading.current_thread() is threading.main_thread()

        class _SignalStop(InterruptedError):
            pass

        waiting_for_stdin = False

        def _on_sig(signum, _frame):
            with self._state_lock:
                self._shutdown_requested = True
                if self.cancel is not None:
                    mode = "interrupt" if self.cancel.is_set else "graceful"
                    self.cancel.request(mode, reason="interrupt" if mode == "interrupt" else "shutdown")
                self._cond.notify_all()
            if waiting_for_stdin:
                raise _SignalStop

        if in_main:
            prev_int = signal.getsignal(signal.SIGINT)
            prev_term = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _on_sig)
            signal.signal(signal.SIGTERM, _on_sig)

        def activity_tick() -> None:
            while not stop_activity.wait(5):
                with self._state_lock:
                    if self.state == "idle" or self.state in TERMINAL_CYCLE_STATES:
                        continue
                    self._emit_event("heartbeat", self._activity_payload(), step=self.step)
        stop_activity = threading.Event()
        activity_thread = threading.Thread(target=activity_tick, daemon=True, name="sqwidix-activity")
        activity_thread.start()
        try:
            self._emit_ready()
            while not self._shutdown_requested:
                try:
                    waiting_for_stdin = True
                    line = self.stdin.readline()
                except _SignalStop:
                    break
                finally:
                    waiting_for_stdin = False
                if line == "":
                    # Stdin EOF -> graceful stop and drain
                    with self._state_lock:
                        self._shutdown_requested = True
                        if self.cancel is not None:
                            self.cancel.request("graceful", reason="disconnect")
                        self._cond.notify_all()
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                self.handle_command(stripped)
            stop_activity.set()
            if self._worker is not None and self._worker.is_alive():
                self._worker.join(timeout=5.0)
                if self._worker.is_alive():
                    # Do not manufacture terminal/checkpoint evidence if the in-flight provider is still draining.
                    self._log_err("shutdown drain expired; worker not yet terminal")
                    self.exit_code = 1
            if self._worker is None or not self._worker.is_alive():
                # Normal close: the worker's finally already released; this covers an idle server.
                self._release_simple_lock()
        finally:
            stop_activity.set()
            if in_main:
                if prev_int is not None:
                    signal.signal(signal.SIGINT, prev_int)
                if prev_term is not None:
                    signal.signal(signal.SIGTERM, prev_term)
        return self.exit_code


def run_sidecar(cfg_path: str | None = None, *, stdin: IO[str] | None = None, stdout: IO[str] | None = None, stderr: IO[str] | None = None) -> int:
    cfg = load_config(cfg_path)
    server = SidecarServer(cfg, stdin=stdin, stdout=stdout, stderr=stderr)
    return server.serve()
