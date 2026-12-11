"""Runtime hooks and automatic loop detection.

The Desktop inspector reads .harness/hooks.json for display. Runtime hooks
are registered explicitly through HookEngine and it does not load that file.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from harness.execution import run_bounded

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
)
STOP_HOOK_CONTINUATION_CAP = 8
CLOSE_HOOK_BUDGET_MS = 5000
_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SYSTEMROOT")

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


class HookEngine:
    """Движок хуков (12 событий, fail-closed command execution, per-agent_id stop cap)."""

    def __init__(self, *, install_loop_guard: bool = True, stop_cap: int = STOP_HOOK_CONTINUATION_CAP) -> None:
        self._hooks: dict[HookEvent, list[HookRegistration]] = {ev: [] for ev in VALID_HOOK_EVENTS}
        self._lock = threading.Lock()
        self._stop_cap = stop_cap
        self._stop_blocks_by_agent: dict[str, int] = {}
        if install_loop_guard:
            self.register("UserPromptSubmit", "prompt-self-audit", handler=loop_guard_user_prompt_hook)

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
    ) -> None:
        if url is not None:
            raise ValueError("HTTP hooks are forbidden in v0.0.2 (D28)")
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        if handler is None and not command:
            raise ValueError("нужен handler или command")
        with self._lock:
            self._hooks[event].append(
                HookRegistration(
                    event=event,
                    name=name,
                    matcher=matcher,
                    handler=handler,
                    command=command,
                    timeout_s=timeout_s,
                    expected_sha256=expected_sha256,
                    script_path=script_path,
                )
            )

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
            if event in ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest") and not reg.matches(tool_name):
                continue
            if reg.script_path is not None:
                try:
                    verify_hook_trust(reg.script_path, reg.expected_sha256)
                except (OSError, ValueError) as exc:
                    res = HookResult(allow=False, decision="deny", reason=f"untrusted hook {reg.name}: {exc}")
                    final_allow = False
                    final_decision = "deny"
                    final_reason = res.reason
                    if event == "PreToolUse":
                        break
                    continue

            cur_payload = {**payload, "hook_event_name": event}
            if updated_input is not None and event in ("PreToolUse", "PostToolUse"):
                cur_payload["tool_input"] = updated_input
            if reg.handler is not None:
                try:
                    res = _parse_hook_output(reg.handler(cur_payload))
                except Exception as exc:  # noqa: BLE001 — fail-closed on handler exception
                    res = HookResult(allow=False, decision="deny", reason=f"hook {reg.name} failed: {type(exc).__name__}")
            elif reg.command:
                eff_timeout = reg.timeout_s
                if budget_s is not None:
                    rem = max(0.01, budget_s - (clock() - started_at))
                    eff_timeout = min(eff_timeout, rem)
                try:
                    # S136-06: команда в своей сессии; по таймауту SIGKILL получает вся группа
                    # процессов, а не только лидер (subprocess.run оставлял потомков сиротами).
                    proc = run_bounded(
                        reg.command,
                        input=json.dumps(cur_payload, ensure_ascii=False),
                        cwd=str(cwd) if cwd else None,
                        env=_clean_hook_env(),
                        timeout=eff_timeout,
                    )
                    res = _parse_hook_output(proc.stdout, exit_code=proc.returncode, stderr=proc.stderr)
                except (OSError, subprocess.SubprocessError) as exc:
                    # B1: command hook errors/timeouts are strictly fail-closed
                    res = HookResult(allow=False, decision="deny", reason=f"hook {reg.name} failed: {type(exc).__name__}")
            else:
                continue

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
