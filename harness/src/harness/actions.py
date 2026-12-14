"""Таблица действий (контракт, раздел 3). Единый источник истины: цикл, порт и тесты читают её.

`shell` в таблице нет и не будет (T-32): неизвестное действие — ошибка протокола."""

from __future__ import annotations

import re
from collections.abc import Mapping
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


LOCAL_ACTION_OPTIONS = {"read": frozenset({"hashline"}), "edit": frozenset({"hashline_edits"})}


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
        # S134-02: target/isolation/brief/isolation_note/parent_conversation_id are part of
        # the delegation contract; children.py validates them again before any side effect.
        ActionSpec("spawn", ("role", "goal"), ("limits", "model", "worktree", "background", "task_id",
                                               "target", "isolation", "brief", "isolation_note",
                                               "parent_conversation_id")),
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
        # F-01 4.3.7: root-only build-phase actions; the loop adds them to the root action
        # set and never gives them to children. plan_split writes only under <session>/zones/.
        ActionSpec("plan_split", (), ("plan", "plan_file", "zone_map_file", "run_id"), handler="loop"),
        ActionSpec("plan_run", (), ("run_id",), handler="loop"),
        ActionSpec("finish", ("summary",), ("report", "limitations", "partial", "assumptions"), handler="loop"),
    )
}

PORT_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "port")
LOOP_ACTIONS: tuple[str, ...] = tuple(n for n, s in ACTIONS.items() if s.handler == "loop")


def merged_catalog(registry: Any | None = None) -> dict[str, ActionSpec]:
    """S133-06: таблица действий плюс спеки плагинов; перекрытие встроенного имени — ошибка."""
    catalog = dict(ACTIONS)
    if registry is not None:
        registry.register_actions(catalog)
    return catalog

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

# S134-02: the delegation surface accepted from the model. children.py validates the same
# values again before spawning; here the action schema rejects them as a protocol error.
SPAWN_TARGETS = frozenset({"local", "cloud"})
SPAWN_ISOLATIONS = frozenset({"shared", "worktree"})
BRIEF_FIELDS = frozenset({"objective", "files", "done_when", "checks"})
PARENT_CONVERSATION_RE = re.compile(r"[A-Za-z0-9_.:@-]{1,128}\Z")
RUN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\Z")


@dataclass(frozen=True)
class Action:
    type: str
    params: dict[str, Any]

    def key(self) -> str:
        """Ключ «того же действия»: тип и параметры (порядок ключей не важен)."""
        import json

        return self.type + ":" + json.dumps(self.params, sort_keys=True, ensure_ascii=False, default=str)


def validate(action_type: str, params: dict[str, Any], *,
             catalog: Mapping[str, ActionSpec] | None = None) -> Action:
    spec = (ACTIONS if catalog is None else catalog).get(action_type)
    if spec is None:
        raise ProtocolError(f"неизвестное действие: {action_type!r}", code="unknown_action")
    missing = [p for p in spec.required if p not in params]
    if missing:
        raise ProtocolError(f"{action_type}: нет параметров {', '.join(missing)}")
    # These opt-ins dispatch inside AgentLoop, not through the abstract ToolPort.
    local_modes = LOCAL_ACTION_OPTIONS.get(action_type, frozenset())
    extra = [p for p in params if p not in spec.required and p not in spec.optional and p not in local_modes]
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
    if action_type == "spawn":
        _validate_spawn(params)
    if action_type in ("plan_split", "plan_run"):
        _validate_plan_split(action_type, params)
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
    if action_type == "read" and "hashline" in params:
        if params["hashline"] is not True or {"offset", "limit"}.intersection(params):
            raise ProtocolError("read: hashline=true requires start_line/end_line instead of offset/limit")
    if action_type == "edit":
        # S135-02: the model may send one search/replace pair or a list of blocks.
        from .edit_blocks import EditProtocolError, normalize_edit_blocks, normalize_hashline_edits

        path = params.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ProtocolError("edit: path должен быть непустой строкой")
        try:
            if "hashline_edits" in params:
                if {"search", "replace", "blocks"}.intersection(params):
                    raise ProtocolError("edit: hashline_edits does not combine with SEARCH/REPLACE")
                edits = normalize_hashline_edits(params["hashline_edits"])
                params = {"path": path, "hashline_edits": [
                    {"start": f"L{item.start_line}:{item.start_hash}", "end": f"L{item.end_line}:{item.end_hash}",
                     "op": item.op, "replace": item.replace} for item in edits
                ]}
            else:
                params = {"path": path, "blocks": normalize_edit_blocks(params)}
        except EditProtocolError as exc:
            raise ProtocolError(str(exc)) from None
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
        if inner == "read" and "hashline" in inner_params:
            raise ProtocolError("run_background: hashline reads require the foreground local port")
        params = {"action": inner, **({"params": dict(inner_params)} if inner_params else {})}
    if action_type == "stop_background":
        task_id = params.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ProtocolError("stop_background: task_id должен быть непустой строкой")
    if action_type == "ask_user":
        _validate_ask_user(params)
    return Action(action_type, dict(params))


def _rel_path(value: object, name: str) -> str:
    """A workspace-relative path from the model: no absolute paths, no `..`, no controls."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ProtocolError(f"{name}: ожидался непустой относительный путь")
    if value.startswith(("/", "\\")) or "\\" in value or ":" in value or "\x00" in value:
        raise ProtocolError(f"{name}: путь должен быть относительным posix-путём")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise ProtocolError(f"{name}: путь не должен содержать '.', '..' или пустые сегменты")
    return value


def _validate_spawn(params: dict[str, Any]) -> None:
    """S134-02: validate the delegation surface before it reaches children.py."""
    if "target" in params:
        target = params["target"]
        if not isinstance(target, str) or target not in SPAWN_TARGETS:
            raise ProtocolError(f"spawn: target должен быть local или cloud, получено {target!r}")
    if "isolation" in params:
        isolation = params["isolation"]
        if not isinstance(isolation, str) or isolation not in SPAWN_ISOLATIONS:
            raise ProtocolError(f"spawn: isolation должен быть shared или worktree, получено {isolation!r}")
    if "isolation_note" in params:
        note = params["isolation_note"]
        if not isinstance(note, str) or not note.strip() or "\x00" in note:
            raise ProtocolError("spawn: isolation_note — непустая строка без NUL")
    if "parent_conversation_id" in params:
        parent = params["parent_conversation_id"]
        if not isinstance(parent, str) or PARENT_CONVERSATION_RE.fullmatch(parent) is None:
            raise ProtocolError("spawn: parent_conversation_id — id сессии [A-Za-z0-9_.:@-], до 128 символов")
    if "brief" in params:
        brief = params["brief"]
        if not isinstance(brief, dict):
            raise ProtocolError("spawn: brief должен быть объектом {objective, files, done_when, checks}")
        extra = set(brief) - BRIEF_FIELDS
        if extra:
            raise ProtocolError(f"spawn: brief: неизвестные поля {', '.join(sorted(extra))}")
        objective = brief.get("objective")
        if not isinstance(objective, str) or not objective.strip() or len(objective) > 4000:
            raise ProtocolError("spawn: brief.objective обязателен, непуст и не длиннее 4000 символов")
        if "done_when" not in brief:
            raise ProtocolError("spawn: brief.done_when обязателен")
        for key in ("files", "done_when", "checks"):
            if key not in brief:
                continue
            value = brief[key]
            items = [value] if isinstance(value, str) else value
            if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
                raise ProtocolError(f"spawn: brief.{key} должен быть строкой или списком непустых строк")
        for item in ([brief["files"]] if isinstance(brief.get("files"), str) else brief.get("files") or []):
            _rel_path(item, "spawn: brief.files")


def _validate_plan_split(action_type: str, params: dict[str, Any]) -> None:
    """F-01: plan_split takes plan text or one workspace-relative plan file; plan_run takes run_id."""
    run_id = params.get("run_id")
    if run_id is not None and (not isinstance(run_id, str) or RUN_ID_RE.fullmatch(run_id) is None):
        raise ProtocolError(f"{action_type}: run_id — слаг [a-z0-9-], до 64 символов")
    if action_type == "plan_run":
        return
    plan = params.get("plan")
    if plan is not None and (not isinstance(plan, str) or not plan.strip()):
        raise ProtocolError("plan_split: plan должен быть непустой markdown-строкой")
    if plan is not None and "plan_file" in params:
        raise ProtocolError("plan_split: укажите plan или plan_file, не оба")
    for key in ("plan_file", "zone_map_file"):
        if key in params:
            _rel_path(params[key], f"plan_split: {key}")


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
