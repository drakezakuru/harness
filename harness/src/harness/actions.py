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
        # S135-02: `search`+`replace` or `blocks`; validate() normalizes to `blocks`.
        ActionSpec("edit", ("path",), ("search", "replace", "blocks")),
        # S135-01: read-only ranked repository map; no token budget, artifact offload by _budget.
        ActionSpec("code_map", (), ("query", "path", "top")),
        ActionSpec("grep", ("pattern",), ("path",)),
        ActionSpec("search_text", ("pattern",), ("path",)),
        ActionSpec("search_files", ("pattern",), ("path",)),
        ActionSpec("browser_open", ("url",)),
        ActionSpec("browser_click", ("selector",), ("label",)),
        ActionSpec("browser_type", ("selector", "text")),
        ActionSpec("browser_screenshot", ()),
        ActionSpec("web_search", ("query",), ("limit",)),
        ActionSpec("web_fetch", ("url",)),
        ActionSpec("spawn", ("role", "goal"), ("limits", "model", "worktree", "background", "task_id")),
        ActionSpec("wait_children", (), ("child_id",)),
        ActionSpec("jev_ask", ("question",), handler="loop"),
        ActionSpec("skill_view", ("name",), handler="loop"),
        ActionSpec("stage_start", ("stage_id", "title"), ("total",), handler="loop"),
        ActionSpec("stage_finish", ("stage_id",), ("status", "summary"), handler="loop"),
        ActionSpec("todo_write", ("items",), handler="loop"),
        ActionSpec("todo_read", (), handler="loop"),
        # S139-03: a read-only tool runs off the step thread; completion is delivered as an
        # observation/journal event and stop_background discards a late result.
        ActionSpec("run_background", ("action",), ("params",), handler="loop"),
        ActionSpec("stop_background", ("task_id",), handler="loop"),
        ActionSpec("ask_user", (), ("text", "options", "default", "why", "stage_id", "branch",
                                    "questions", "header", "multiple", "custom", "background", "notes"),
                   handler="loop"),
        ActionSpec("mcp_call", ("server", "tool"), ("arguments",), handler="loop"),
        # S134-04: switch the session to a saved LLM profile; the loop validates it
        # with a backend probe before applying and never applies a failed profile.
        ActionSpec("switch_llm", ("profile",), handler="loop"),
        # S139-18: writes the one allowed plan file and hands it to the owner.
        ActionSpec("plan_write", ("plan",), ("summary", "files_planned", "risks", "checks"), handler="loop"),
        ActionSpec("finish", ("summary",), ("report", "limitations", "partial", "assumptions"), handler="loop"),
    )
}

PORT_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "port")
LOOP_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "loop")

# S139-06: a todo list is cycle state, not a file/network tool: priorities and a
# status make a stale list visible to the soft reminder channel.
TODO_STATUSES = ("pending", "in_progress", "completed")
TODO_PRIORITIES = ("high", "medium", "low")
MAX_TODO_ITEMS = 50
MAX_TODO_CONTENT = 500
TODO_ITEM_FIELDS = frozenset({"content", "status", "priority"})

# S139-03: background runs are read-only only — a write/edit could race the foreground
# cycle; network reads are still gated by network_gate inside the port call.
BACKGROUND_ACTIONS = frozenset({
    "read", "grep", "search_text", "search_files", "web_search", "web_fetch", "code_map",
})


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
    if action_type == "plan_write":
        plan = params.get("plan")
        if not isinstance(plan, str) or not plan.strip():
            raise ProtocolError("plan_write: plan должен быть непустой markdown-строкой")
        if "summary" in params and (not isinstance(params["summary"], str) or len(params["summary"]) > 2000):
            raise ProtocolError("plan_write: summary — строка до 2000 символов")
        for name in ("files_planned", "risks", "checks"):
            value = params.get(name)
            if value is not None and (not isinstance(value, list) or len(value) > 50
                                      or any(not isinstance(item, str) for item in value)):
                raise ProtocolError(f"plan_write: {name} должен быть списком строк")
    if action_type == "todo_write":
        items = params.get("items")
        if not isinstance(items, list) or not items or len(items) > MAX_TODO_ITEMS:
            raise ProtocolError(f"todo_write: items должен быть непустым массивом до {MAX_TODO_ITEMS} пунктов")
        cleaned: list[dict[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                raise ProtocolError("todo_write: каждый пункт должен быть объектом")
            extra_item = set(item) - TODO_ITEM_FIELDS
            if extra_item:
                raise ProtocolError(f"todo_write: лишние поля пункта {', '.join(sorted(extra_item))}")
            content = item.get("content")
            if not isinstance(content, str) or not content.strip() or len(content) > MAX_TODO_CONTENT:
                raise ProtocolError(f"todo_write: content пункта — непустая строка до {MAX_TODO_CONTENT} символов")
            status = item.get("status", "pending")
            if status not in TODO_STATUSES:
                raise ProtocolError(f"todo_write: status пункта должен быть одним из {', '.join(TODO_STATUSES)}")
            priority = item.get("priority", "medium")
            if priority not in TODO_PRIORITIES:
                raise ProtocolError(f"todo_write: priority пункта должен быть одним из {', '.join(TODO_PRIORITIES)}")
            cleaned.append({"content": content.strip(), "status": status, "priority": priority})
        params = {**params, "items": cleaned}
    if action_type == "edit":
        # S135-02: the model may send one search/replace pair or a list of blocks.
        from .edit_blocks import EditProtocolError, normalize_edit_blocks

        path = params.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ProtocolError("edit: path должен быть непустой строкой")
        try:
            blocks = normalize_edit_blocks(params)
        except EditProtocolError as exc:
            raise ProtocolError(str(exc)) from None
        params = {"path": path, "blocks": blocks}
    if action_type == "run_background":
        # S139-03: the inner call is a full table action; only read-only ones qualify.
        inner = params.get("action")
        if not isinstance(inner, str) or inner not in ACTIONS:
            raise ProtocolError(f"run_background: неизвестное внутреннее действие {inner!r}")
        if inner not in BACKGROUND_ACTIONS:
            raise ProtocolError(
                "run_background: в фоне разрешены только read/grep/search_text/search_files/"
                "web_search/web_fetch/code_map (записи и браузер — нет)"
            )
        inner_params = params.get("params", {})
        if not isinstance(inner_params, dict):
            raise ProtocolError("run_background: params должен быть объектом")
        params = {"action": inner, **({"params": dict(inner_params)} if inner_params else {})}
    if action_type == "stop_background":
        task_id = params.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ProtocolError("stop_background: task_id должен быть непустой строкой")
    if action_type == "ask_user":
        _validate_ask_user(params)
    return Action(action_type, dict(params))


def _validate_ask_user(params: dict[str, Any]) -> None:
    """S133-08/S139-01: one question or up to six structured questions."""
    from harness.questions import QuestionError, normalize_options, normalize_questions

    has_text = "text" in params
    has_batch = "questions" in params
    if has_text == has_batch:
        raise ProtocolError("ask_user: нужен ровно один из параметров text или questions")
    try:
        if has_batch:
            normalize_questions(params["questions"])
            if any(key in params for key in ("options", "default")):
                raise ProtocolError("ask_user: questions несовместим с options/default")
            return
        if not isinstance(params.get("text"), str) or not params["text"].strip():
            raise ProtocolError("ask_user: text должен быть непустой строкой")
        if params.get("options") is not None:
            normalize_options(params["options"])
        for key in ("multiple", "custom", "background"):
            if key in params and type(params[key]) is not bool:
                raise ProtocolError(f"ask_user: {key} должен быть true или false")
        for key in ("header", "why", "notes"):
            if key in params and not isinstance(params[key], str):
                raise ProtocolError(f"ask_user: {key} должен быть строкой")
    except QuestionError as exc:
        raise ProtocolError(f"ask_user: {exc}") from None
