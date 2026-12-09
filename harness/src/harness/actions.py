"""Таблица действий (контракт, раздел 3). Единый источник истины: цикл, порт и тесты читают её.

`shell` в таблице нет и не будет (T-32): неизвестное действие — ошибка протокола."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harness.limits import parse_physical_limits


class ProtocolError(ValueError):
    """Ответ модели не разобрался как одно допустимое действие.

    ``code`` distinguishes an absent final, malformed JSON and a schema
    violation in session diagnostics without changing the human-readable text.
    """

    def __init__(self, message: str, code: str = "invalid_schema") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ActionSpec:
    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()
    handler: str = "port"  # port — метод ToolPort с тем же именем; loop — обрабатывает цикл


ACTIONS: dict[str, ActionSpec] = {
    spec.name: spec
    for spec in (
        ActionSpec("read", ("path",), ("offset", "limit", "start_line", "end_line")),
        ActionSpec("write", ("path", "content")),
        ActionSpec("grep", ("pattern",), ("path",)),
        ActionSpec("search_text", ("pattern",), ("path",)),
        ActionSpec("search_files", ("pattern",), ("path",)),
        ActionSpec("browser_open", ("url",)),
        ActionSpec("browser_click", ("selector",), ("label",)),
        ActionSpec("browser_type", ("selector", "text")),
        ActionSpec("browser_screenshot", ()),
        ActionSpec("web_search", ("query",), ("limit",)),
        ActionSpec("web_fetch", ("url",)),
        ActionSpec("spawn", ("role", "goal"), ("limits", "model", "worktree")),
        ActionSpec("wait_children", ()),
        ActionSpec("jev_ask", ("question",), handler="loop"),
        ActionSpec("skill_view", ("name",), handler="loop"),
        ActionSpec("stage_start", ("stage_id", "title"), ("total",), handler="loop"),
        ActionSpec("stage_finish", ("stage_id",), ("status", "summary"), handler="loop"),
        ActionSpec("ask_user", ("text",), ("options", "default", "why", "stage_id", "branch"), handler="loop"),
        ActionSpec("mcp_call", ("server", "tool"), ("arguments",), handler="loop"),
        ActionSpec("finish", ("summary",), ("report", "limitations", "partial", "assumptions"), handler="loop"),
    )
}

PORT_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "port")
LOOP_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "loop")


@dataclass(frozen=True)
class Action:
    type: str
    params: dict[str, Any]

    def key(self) -> str:
        """Ключ «того же действия»: тип и параметры (порядок ключей не важен)."""
        import json

        return self.type + ":" + json.dumps(self.params, sort_keys=True, ensure_ascii=False, default=str)


def validate(action_type: str, params: dict[str, Any]) -> Action:
    spec = ACTIONS.get(action_type)
    if spec is None:
        raise ProtocolError(f"неизвестное действие: {action_type!r}", code="unknown_action")
    missing = [p for p in spec.required if p not in params]
    if missing:
        raise ProtocolError(f"{action_type}: нет параметров {', '.join(missing)}")
    extra = [p for p in params if p not in spec.required and p not in spec.optional]
    if extra:
        raise ProtocolError(f"{action_type}: лишние параметры {', '.join(sorted(extra))}")
    if action_type == "mcp_call" and not isinstance(params.get("arguments", {}), dict):
        raise ProtocolError("mcp_call: arguments должен быть объектом")
    if action_type == "finish" and "assumptions" in params:
        assumptions = params["assumptions"]
        if not isinstance(assumptions, list) or len(assumptions) > 20 or any(
            not isinstance(value, str) or not value.strip() or len(value) > 500 for value in assumptions
        ):
            raise ProtocolError("finish: assumptions должен содержать до 20 непустых строк по 500 символов")
    if action_type == "spawn" and "limits" in params:
        try:
            parse_physical_limits(params["limits"])
        except ValueError as exc:
            raise ProtocolError(str(exc)) from None
    return Action(action_type, dict(params))
