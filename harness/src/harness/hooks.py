"""Hook-движок уровня Claude Code / Codex (4 события) + авто-хук Z.A.E.B.A.L.

События:
- `UserPromptSubmit` (до отправки промпта модели; может заблокировать или добавить `additionalContext`)
- `PreToolUse` (до выполнения инструмента; `allow` / `deny` / `ask` + `updatedInput`)
- `PostToolUse` (после выполнения инструмента; advisory `additionalContext` / `block`)
- `Stop` (перед завершением цикла; может принудительно продолжить с `reason`, с капом повторов)
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

HookEvent = Literal["UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"]
VALID_HOOK_EVENTS: tuple[HookEvent, ...] = ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")
STOP_HOOK_CONTINUATION_CAP = 8

_ZAEBAL_PATTERNS = re.compile(
    r"(заеб\w*|по кругу|опять та же|снова та же|одно и то же|зациклил\w*|не слушает|"
    r"going in circles|same error again|stuck in a loop|stop repeating|wtf|ffs)",
    re.IGNORECASE,
)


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
    _compiled: re.Pattern[str] | None = field(default=None, init=False, repr=False)

    def matches(self, tool_name: str | None) -> bool:
        if self.matcher is None or self.matcher == "*":
            return True
        if not tool_name:
            return False
        if self._compiled is None:
            self._compiled = re.compile(f"^(?:{self.matcher})$")
        return bool(self._compiled.match(tool_name))


def zaebal_user_prompt_hook(payload: dict[str, Any]) -> HookResult:
    """Авто-хук Z.A.E.B.A.L на `UserPromptSubmit`: при признаках зацикливания/раздражения
    требует обязательный self-audit шаг перед следующим действием.
    """
    prompt = str(payload.get("prompt") or "")
    repeated_errors = int(payload.get("repeated_errors") or 0)
    if repeated_errors >= 2 or _ZAEBAL_PATTERNS.search(prompt):
        return HookResult(
            allow=True,
            decision="allow",
            additional_context=(
                "[Z.A.E.B.A.L SELF-AUDIT TRIGGERED] Обнаружены признаки зацикливания или раздражения пользователя. "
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


class HookEngine:
    """Движок хуков (UserPromptSubmit, PreToolUse, PostToolUse, Stop)."""

    def __init__(self, *, install_zaebal: bool = True) -> None:
        self._hooks: dict[HookEvent, list[HookRegistration]] = {ev: [] for ev in VALID_HOOK_EVENTS}
        self._consecutive_stop_blocks = 0
        if install_zaebal:
            self.register("UserPromptSubmit", "zaebal-self-audit", handler=zaebal_user_prompt_hook)

    def register(
        self,
        event: HookEvent,
        name: str,
        *,
        matcher: str | None = None,
        handler: Callable[[dict[str, Any]], HookResult | dict[str, Any] | None] | None = None,
        command: list[str] | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        if handler is None and not command:
            raise ValueError("нужен handler или command")
        self._hooks[event].append(
            HookRegistration(event=event, name=name, matcher=matcher, handler=handler, command=command, timeout_s=timeout_s)
        )

    def dispatch(self, event: HookEvent, payload: dict[str, Any], *, cwd: Path | None = None) -> HookResult:
        if event not in self._hooks:
            raise ValueError(f"неизвестное hook-событие: {event!r}")
        tool_name = payload.get("tool_name")
        contexts: list[str] = []
        updated_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else None
        final_decision = "allow"
        final_allow = True
        final_reason = ""
        continue_proc = True
        stop_reason = ""

        for reg in self._hooks[event]:
            if event in ("PreToolUse", "PostToolUse") and not reg.matches(tool_name):
                continue
            cur_payload = {**payload, "hook_event_name": event}
            if updated_input is not None and event in ("PreToolUse", "PostToolUse"):
                cur_payload["tool_input"] = updated_input
            if reg.handler is not None:
                res = _parse_hook_output(reg.handler(cur_payload))
            elif reg.command:
                try:
                    proc = subprocess.run(
                        reg.command,
                        input=json.dumps(cur_payload, ensure_ascii=False),
                        text=True,
                        capture_output=True,
                        cwd=str(cwd) if cwd else None,
                        timeout=reg.timeout_s,
                    )
                    res = _parse_hook_output(proc.stdout, exit_code=proc.returncode, stderr=proc.stderr)
                except (OSError, subprocess.SubprocessError) as exc:
                    res = HookResult(allow=True, reason=f"hook {reg.name} failed: {exc}")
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
                    break  # deny short-circuits PreToolUse
            elif res.decision == "ask" and final_allow:
                final_decision = "ask"
                final_reason = res.reason or final_reason

        if event == "Stop":
            if not final_allow or final_decision == "block":
                self._consecutive_stop_blocks += 1
                if self._consecutive_stop_blocks > STOP_HOOK_CONTINUATION_CAP:
                    final_allow = True
                    final_decision = "allow"
                    final_reason = "stop hook continuation cap reached"
            else:
                self._consecutive_stop_blocks = 0
        elif event == "PostToolUse":
            self._consecutive_stop_blocks = 0

        return HookResult(
            allow=final_allow,
            decision=final_decision,
            reason=final_reason,
            additional_context="\n".join(contexts),
            updated_input=updated_input if updated_input != payload.get("tool_input") else None,
            continue_processing=continue_proc,
            stop_reason=stop_reason,
        )
