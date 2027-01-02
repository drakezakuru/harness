"""Порождение агентов (контракт, раздел 5): права, глубина, число детей (T-33).

S133-04: `spawn(background=True)` возвращает `child_id` сразу, ребёнок идёт в своём
потоке, а завершение приходит событием `background-result` (наблюдение в сессии и
строка в консоль). `wait_children` остаётся блокирующим.
S134-18: субагент-сессия сохраняет recipe (`role`, цель, лимиты, модель, worktree,
`max_turns`) в каталог сессии и возобновляется по `task_id`.
S139-13: явные предохранители — не более 6 порождений за один вызов-пакет и не более
20 живых детей дерева, поверх `max_children`/`max_depth`.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import stat
import subprocess
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Protocol

from .atomic_write import atomic_write_bytes, atomic_write_text
from .resource_passport import validate_resource_refusals
from .safety import READ_ONLY_TOOLS
from harness.zone_worktree import ZoneWorktreePlan, plan_zone_worktree
from harness.limits import Budget, Limits, child_limits, finite_limit
from harness.port import ToolError
from harness.safety import redact
from harness.secret_paths import is_secret_path
from harness.stop import CancelToken
from harness.subagent_registry import BUILTIN_CORE_TOOLS, RoleNotFoundError, SubagentRegistry, default_registry

ALWAYS = frozenset({"jev_ask", "finish"})
ROLES = BUILTIN_CORE_TOOLS
# Explicit known workspace-mutating tools for child writer policy: first-party
# `write`/`edit` plus conservative legacy/plugin aliases already treated as
# workspace mutations by loop/safety guards (`str_replace`, `delete`). This is
# deliberately not Desktop risk `WRITE_TOOLS`: browser/MCP/plan actions and
# arbitrary plugin action names do not make a child a shared-workspace writer.
WORKSPACE_MUTATION_TOOLS = frozenset({"write", "edit", "str_replace", "delete"})


def owner_requests_solo(prompt: str) -> bool:
    """Recognize an explicit owner directive at the start, never tool/file content."""
    return re.match(r"(?:без\s+(?:помощников|субагентов|агентов)|работай\s+(?:один|одна)|"
                    r"work\s+alone|without\s+(?:subagents|helpers|agents))"
                    r"(?=[ \t]*(?:$|[,;:.!?](?:\s|$)|\r?\n))", prompt.lstrip(), re.I) is not None


def is_workspace_writer(tools: Iterable[str]) -> bool:
    """Whether *tools* grants any explicit known workspace-mutating action."""
    return any(isinstance(tool, str) and tool in WORKSPACE_MUTATION_TOOLS for tool in tools)

# ---------------------------------------------------------------------------
# 0.1.4.6 contract 2: child_spawned / child_step / child_finished stream events
# ---------------------------------------------------------------------------

CHILD_STEP_KINDS = ("thought", "cmd", "read", "search", "edit", "text")
CHILD_FINISHED_STATES = ("completed", "partial", "failed", "stopped")
CHILD_DETAIL_MAX = 160
_STEP_KIND_BY_ACTION: dict[str, str] = {
    **dict.fromkeys(("read", "skill_view", "todo_read", "web_fetch", "browser_screenshot"), "read"),
    **dict.fromkeys(("grep", "search_text", "search_files", "code_search", "code_map", "web_search"), "search"),
    **dict.fromkeys(("write", "edit", "str_replace"), "edit"),
    **dict.fromkeys(("todo_write", "plan_write", "plan_split", "stage_start", "stage_finish", "jev_ask"), "thought"),
    **dict.fromkeys(("finish", "ask_user"), "text"),
}
_DETAIL_KEYS = ("path", "pattern", "query", "url", "command", "name", "selector", "task_id", "summary", "question")


def child_step_kind(action_type: str) -> str:
    """Map a child's tool to the Desktop feed grammar; anything that runs something is `cmd`."""
    return _STEP_KIND_BY_ACTION.get(action_type, "cmd")


def child_step_detail(params: Mapping[str, Any] | None) -> str:
    """Short, redacted, single-line detail of a child step (never the whole argument set)."""
    if not isinstance(params, Mapping):
        return ""
    for key in _DETAIL_KEYS:
        value = params.get(key)
        if isinstance(value, (str, int, float)) and str(value).strip():
            text = " ".join(redact(str(value)).split())
            return text if len(text) <= CHILD_DETAIL_MAX else text[: CHILD_DETAIL_MAX - 1] + "…"
    return ""


def child_finished_state(stop_reason: str, partial: bool) -> str:
    if not partial and stop_reason == "finish":
        return "completed"
    if stop_reason in ("stopped", "cancelled", "user_cancel"):
        return "stopped"
    return "partial" if partial else "failed"


def child_spawned_payload(registry: SubagentRegistry, *, child_id: str, parent: str, role: str, goal: str,
                          per_invocation_model: str | None = None) -> dict[str, Any]:
    from .subagent_registry import MODEL_INHERIT, color_for_role, effective_color

    try:
        spec = registry.get(role)
    except RoleNotFoundError:
        color, model = color_for_role(role), None
    else:
        color, model = effective_color(spec), spec.model
    goal_text = " ".join(redact(str(goal)).split())
    return {
        "child_id": child_id, "parent": parent, "role": role,
        "goal": goal_text if len(goal_text) <= 2000 else goal_text[:1999] + "…",
        "color": color, "model": per_invocation_model or model or MODEL_INHERIT,
    }


def child_summary_text(summary: Any) -> str:
    text = " ".join(redact(str(summary or "")).split())
    return text if len(text) <= 2000 else text[:1999] + "…"
MAX_PARALLEL_CHILDREN = 4
# S139-13: Codebuff MAX_SPAWN_AGENTS_PER_CALL / MAX_LIVE_SUBAGENTS_PER_ROOT.
MAX_SPAWNS_PER_CALL = 6
MAX_LIVE_CHILDREN = 20
TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RECIPE_SCHEMA = 2
LEGACY_RECIPE_SCHEMA = 1
SNAPSHOT_SCHEMA = 2
LEGACY_SNAPSHOT_SCHEMA = 1
STATE_SCHEMA = 2
LEGACY_STATE_SCHEMA = 1
RECIPE_KIND = "subagent-recipe"
STATE_KIND = "subagent-state"
RECIPE_TERMINAL_STATUSES = frozenset({"completed", "partial", "failed", "stopped"})
OWNER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_PRIVATE_FILE_MODE = 0o600
_PRIVATE_DIR_MODE = 0o700
_MAX_RECIPE_BYTES = 2 * 1024 * 1024
_MAX_STATE_BYTES = 16 * 1024 * 1024
_SNAPSHOT_FIELDS = frozenset({
    "schema_version", "kind", "owner_session_id", "owner_agent_id", "counter", "spawn_attempts",
    "queue", "pending", "child_limits",
})
_PENDING_FIELDS = frozenset({
    "role", "goal", "task_id", "attempt", "model", "target", "worktree", "isolation", "strict_worktree",
    "isolation_note", "brief", "parent_conversation_id", "effective_tools", "limits", "background",
    "recipe_sha256", "resume_state_sha256",
})
_RECIPE_FIELDS = frozenset({
    "schema", "kind", "task_id", "owner_session_id", "owner_agent_id", "role", "goal", "limits", "model",
    "worktree", "max_turns", "attempts", "status", "summary", "partial", "stop_reason", "target",
    "isolation", "brief", "isolation_note", "parent_conversation_id", "effective_tools", "strict_worktree",
})
_STATE_FIELDS = frozenset({"schema", "kind", "messages", "step", "protocol_errors"})
_PENDING_LIMIT_FIELDS = ("steps", "seconds", "cycles")


class ResourceDeferred(ToolError):
    """No child effect has started; keep the existing queue binding for a later issue."""


class ChildStateError(ToolError):
    """Typed fail-closed error for local child snapshot restoration."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        safe_detail = redact(str(detail).strip())
        if len(safe_detail) > 240:
            safe_detail = safe_detail[:239] + "…"
        super().__init__(f"{code}: {safe_detail}" if safe_detail else code)

# S134-02: child delegation surface. `cloud` needs a server transport; the local strategy
# never falls back to a local run silently.
SPAWN_TARGETS = frozenset({"local", "cloud"})
SPAWN_ISOLATIONS = frozenset({"shared", "worktree"})
# F-01 4.3.7: the only writing zone role; it is not spawnable from the model.
ZONE_ROLES = frozenset({"implementer"})
ZONE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PARENT_CONVERSATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
ZONE_COMMIT_NAME = "sqwidix"
ZONE_COMMIT_EMAIL = "sqwidix@localhost"
_BRIEF_FIELDS = frozenset({"objective", "files", "done_when", "checks"})
_GIT_TIMEOUT_S = 120.0


def child_rights(role: str, parent_allowed: frozenset[str], *, registry: SubagentRegistry | None = None) -> frozenset[str]:
    """Права ребёнка — пересечение роли и прав родителя, не расширение. Порождать дети не могут."""
    reg = registry or default_registry()
    if reg.has(role):
        return reg.allowed_tools(role, parent_allowed, is_root=False)
    return ((parent_allowed) - {"spawn", "wait_children", "ask_user"}) | ALWAYS


def inherit_mcp_config(
    parent_mcp: Sequence[Any] | Mapping[str, Any] | None,
    child_mcp: Any = None,
    *,
    allowed_servers: Iterable[str] | None = None,
) -> tuple[Any, ...] | dict[str, Any]:
    """H08-S02-03: Строгое наследование MCP-конфига родителя.

    Собственные MCP-декларации ребёнка (``child_mcp``) ВСЕГДА отбрасываются
    (никогда не объединяются с родительскими). Ребёнок получает только
    подмножество одобренных родителем серверов.
    """
    # child_mcp is intentionally dropped and never merged.
    _ = child_mcp
    allow_filter = frozenset(str(s) for s in allowed_servers) if allowed_servers is not None else None

    if parent_mcp is None:
        return ()

    if isinstance(parent_mcp, Mapping):
        if "servers" in parent_mcp and isinstance(parent_mcp["servers"], Mapping) and len(parent_mcp) == 1:
            servers_map = parent_mcp["servers"]
            filtered = {
                str(name): cfg
                for name, cfg in servers_map.items()
                if allow_filter is None or str(name) in allow_filter
            }
            return {"servers": filtered}
        return {
            str(name): cfg
            for name, cfg in parent_mcp.items()
            if allow_filter is None or str(name) in allow_filter
        }

    if isinstance(parent_mcp, (str, bytes)):
        return ()

    inherited: list[Any] = []
    for item in parent_mcp:
        if allow_filter is not None:
            name = getattr(item, "name", None)
            if name is None and isinstance(item, Mapping):
                name = item.get("name")
            if name is None or str(name) not in allow_filter:
                continue
        inherited.append(item)
    return tuple(inherited)


def preflight_child_tools(
    role: str,
    parent_allowed: frozenset[str],
    *,
    requested_tools: Iterable[str] | None = None,
    registry: SubagentRegistry | None = None,
) -> frozenset[str]:
    """H08-S02-03: Fail-closed preflight-проверка подмножества инструментов перед spawn.

    Если ребёнок запрашивает любой инструмент вне допустимого пересечения прав
    родителя и роли (включая ``spawn`` / ``wait_children`` / ``ask_user`` или
    инструменты, отсутствующие у родителя), поднимается ``ToolError``.
    """
    effective = child_rights(role, parent_allowed, registry=registry)
    if requested_tools is None:
        return effective
    if isinstance(requested_tools, (str, bytes)):
        raise ToolError("tool_subset_violation: requested_tools должен быть списком имён инструментов")
    cleaned: list[str] = []
    for item in requested_tools:
        if not isinstance(item, str) or not item.strip():
            raise ToolError("tool_subset_violation: недопустимое имя инструмента в requested_tools")
        cleaned.append(item.strip())
    requested = frozenset(cleaned)
    disallowed = requested - effective
    if disallowed:
        raise ToolError(
            f"tool_subset_violation: запрошенные инструменты выходят за права родителя/роли: "
            f"{', '.join(sorted(disallowed))}"
        )
    return requested | ALWAYS


@dataclass(frozen=True)
class ChildReport:
    child_id: str
    role: str
    summary: str
    partial: bool
    stop_reason: str
    report: str | dict[str, Any] = ""
    # S134-18: последнее состояние сессии ребёнка для recipe-файла (не в отчёт родителю).
    resume_state: dict[str, Any] | None = None
    # F-01 4.3.7: машинная часть отчёта зоны; у обычного ребёнка остаётся пустой.
    commit_sha: str | None = None
    branch: str | None = None
    worktree: str | None = None
    changed_files: tuple[str, ...] = ()
    status: str | None = None
    reason: str | None = None
    zone_id: str | None = None
    # S134-02: id родительской сессии (не секрет).
    parent_conversation_id: str | None = None


@dataclass(frozen=True)
class ZoneSpawn:
    """Всё, что внутренний spawn зоны передаёт runner'у и машинному отчёту."""

    zone_id: str
    title: str
    brief: str
    brief_sha256: str
    base_sha: str
    branch: str
    worktree: str
    repo: str
    run_id: str
    keep_worktree: bool = False
    parent_conversation_id: str | None = None
    integration_branch: str | None = None
    items: tuple[str, ...] = ()
    files: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "title": self.title,
            "brief_sha256": self.brief_sha256,
            "base_sha": self.base_sha,
            "branch": self.branch,
            "worktree": self.worktree,
            "run_id": self.run_id,
            "keep_worktree": self.keep_worktree,
            "parent_conversation_id": self.parent_conversation_id,
            "integration_branch": self.integration_branch,
            "items": list(self.items),
            "files": list(self.files),
        }


@dataclass(frozen=True)
class SpawnOptions:
    """S134-02: параметры делегирования, не относящиеся к роли."""

    target: str = "local"
    isolation: str = "shared"
    brief: Mapping[str, Any] | None = None
    isolation_note: str | None = None
    parent_conversation_id: str | None = None
    # Явный `isolation="worktree"` (не legacy `worktree=true`): провал изоляции — отказ.
    strict_worktree: bool = False
    # Фоновый запуск: нужен runner-у для политики писателя даже при явной деградации.
    background: bool = False


def _brief_list(value: object, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    items: Sequence[object]
    if isinstance(value, str):
        items = (value,)
    elif isinstance(value, (list, tuple)):
        items = value
    else:
        raise ToolError(f"brief.{name} должен быть списком строк")
    clean: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip() or "\x00" in item or "\n" in item:
            raise ToolError(f"brief.{name}: пустая или недопустимая строка")
        clean.append(redact(item.strip()))
    return tuple(clean)


def normalize_brief(raw: object) -> dict[str, Any]:
    """S134-02: самодостаточный бриф. Чужие ключи и абсолютные/секретные пути отвергаются."""
    if not isinstance(raw, Mapping):
        raise ToolError("brief: ожидался объект {objective, files, done_when, checks}")
    unknown = set(raw) - _BRIEF_FIELDS
    if unknown:
        raise ToolError(f"brief: неизвестные поля {sorted(unknown)}")
    objective = raw.get("objective")
    if not isinstance(objective, str) or not objective.strip():
        raise ToolError("brief.objective обязателен и непуст")
    if "done_when" not in raw:
        raise ToolError("brief.done_when обязателен")
    files: list[str] = []
    # Ленивый импорт: instructions→tools→children даёт цикл на уровне модуля.
    from .instructions import normalize_rel

    for item in _brief_list(raw.get("files"), "files"):
        normalized = normalize_rel(item)
        if not normalized:
            raise ToolError(f"brief.files: путь {item!r} должен быть относительным путём внутри workspace")
        if is_secret_path(normalized):
            raise ToolError(f"brief.files: секретный путь {normalized!r} запрещён")
        files.append(normalized)
    checks = _brief_list(raw.get("checks"), "checks")
    return {
        "objective": redact(objective.strip()),
        "files": tuple(dict.fromkeys(files)),
        "done_when": _brief_list(raw.get("done_when"), "done_when"),
        "checks": checks,
    }


def _brief_goal(goal: str, brief: Mapping[str, Any]) -> str:
    """Бриф обязан быть виден ребёнку: goal остаётся совместимым и дополняется брифом."""
    lines = [goal.strip(), "", "## Бриф задачи", "", f"objective: {brief['objective']}"]
    if brief.get("files"):
        lines.append(f"files: {', '.join(brief['files'])}")
    if brief.get("done_when"):
        lines.append(f"done_when: {'; '.join(brief['done_when'])}")
    if brief.get("checks"):
        lines.append(f"checks: {', '.join(brief['checks'])}")
    return "\n".join(lines).strip()


def _validate_parent_conversation_id(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or PARENT_CONVERSATION_RE.fullmatch(value) is None:
        raise ToolError("parent_conversation_id: ожидался id сессии [A-Za-z0-9_.:@-], до 128 символов")
    return value


def _valid_owner_id(value: object) -> bool:
    """Trusted owner identity is a bounded code-supplied id, never free-form metadata."""
    return type(value) is str and OWNER_ID_RE.fullmatch(value) is not None


def _require_trusted_owner_id(value: object, field: str) -> str:
    if not _valid_owner_id(value):
        raise ToolError(f"child_recipe_owner_invalid: некорректный {field}")
    return str(value)


def _validate_isolation_note(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ToolError("isolation_note: ожидалась непустая строка")
    if "\x00" in value:
        raise ToolError("isolation_note: недопустимый символ")
    return redact(value.strip())[:500]


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _strict_int(value: object) -> bool:
    return type(value) is int


def _valid_sha256_hex(value: object) -> bool:
    return type(value) is str and SHA256_HEX_RE.fullmatch(value) is not None


def _brief_public(raw: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """JSON-safe canonical form of a normalized brief (lists, not tuples)."""
    if raw is None:
        return None
    return {
        "objective": str(raw.get("objective", "")),
        "files": [str(item) for item in (raw.get("files") or ())],
        "done_when": [str(item) for item in (raw.get("done_when") or ())],
        "checks": [str(item) for item in (raw.get("checks") or ())],
    }


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_non_finite_constant(_value: str) -> Any:
    raise ValueError("non-finite JSON constant")


def _strict_json_bytes(raw: bytes, *, max_bytes: int) -> Any:
    """Strict JSON decoding for private restore sources: bounded, UTF-8, no duplicate keys/NaN."""
    if not isinstance(raw, bytes) or len(raw) > max_bytes:
        raise ValueError("source document too large")
    text = raw.decode("utf-8")
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite_constant,
    )


def _open_private_recipe_dir(path: Path) -> int:
    flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise ChildStateError(
            "child_snapshot_source_mismatch", f"recipe directory rejected ({type(exc).__name__})"
        ) from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != _PRIVATE_DIR_MODE):
            raise ChildStateError(
                "child_snapshot_source_mismatch", "recipe directory permissions or owner invalid"
            )
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_private_source(dir_fd: int, name: str, *, max_bytes: int, label: str) -> bytes:
    if not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ChildStateError("child_snapshot_source_mismatch", f"invalid {label} source name")
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise ChildStateError("child_snapshot_source_mismatch", f"{label} is missing") from None
    except OSError as exc:
        raise ChildStateError(
            "child_snapshot_source_mismatch", f"{label} rejected ({type(exc).__name__})"
        ) from None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != _PRIVATE_FILE_MODE):
            raise ChildStateError(
                "child_snapshot_source_mismatch", f"{label} permissions, links or owner invalid"
            )
        if info.st_size > max_bytes:
            raise ChildStateError("child_snapshot_source_mismatch", f"{label} is too large")
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ChildStateError("child_snapshot_source_mismatch", f"{label} is too large")
        latest = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        if ((latest.st_dev, latest.st_ino, latest.st_ctime_ns, latest.st_nlink, latest.st_mode)
                != (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_nlink, info.st_mode)):
            raise ChildStateError("child_snapshot_source_mismatch", f"{label} changed while reading")
        return bytes(buf)
    except ChildStateError:
        raise
    except OSError as exc:
        raise ChildStateError(
            "child_snapshot_source_mismatch", f"{label} rejected ({type(exc).__name__})"
        ) from None
    finally:
        os.close(fd)


def _require_private_source_absent(dir_fd: int, name: str, *, label: str) -> None:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ChildStateError(
            "child_snapshot_source_mismatch", f"{label} presence check failed ({type(exc).__name__})"
        ) from None
    raise ChildStateError("child_snapshot_source_mismatch", f"unexpected {label} file")


def _physical_limits_payload(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) - set(_PENDING_LIMIT_FIELDS):
        raise ValueError("invalid physical limits")
    clean: dict[str, Any] = {}
    for key in _PENDING_LIMIT_FIELDS:
        value = raw.get(key)
        if value is None:
            clean[key] = None
            continue
        if key in ("steps", "cycles"):
            if type(value) is not int or value <= 0:
                raise ValueError("invalid physical limits")
        else:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not finite_limit(value) or value <= 0):
                raise ValueError("invalid physical limits")
        clean[key] = value
    return clean


def _git(argv: Sequence[str], *, cwd: Path | str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), cwd=str(cwd) if cwd is not None else None, capture_output=True,
        text=True, timeout=_GIT_TIMEOUT_S, check=False,
    )


def _git_worktree_add(repo: Path, plan: ZoneWorktreePlan) -> Path:
    """Выполнить только ``git worktree add`` из плана; каталог обязан появиться."""
    target = Path(plan.commands[0][-2]) if plan.commands else Path(plan.directory)
    if plan.commands:
        result = _git(plan.commands[0], cwd=repo)
        if result.returncode != 0:
            raise ToolError(f"worktree_unavailable: git worktree add завершился с кодом {result.returncode}")
    if not target.is_dir():
        raise ToolError("worktree_unavailable: каталог worktree не создан")
    return target


def _git_out(repo: Path, *args: str) -> str:
    result = _git(("git", "-C", str(repo), *args))
    if result.returncode != 0:
        raise ToolError(f"git {' '.join(args)} завершился с кодом {result.returncode}")
    return result.stdout.strip()


def _remove_worktree(repo: Path, path: str | Path) -> None:
    """Удаление worktree не должно ронять уже завершённую зону."""
    try:
        _git(("git", "-C", str(repo), "worktree", "remove", "--force", str(path)))
    except (OSError, subprocess.SubprocessError):
        pass


class ChildStrategy(Protocol):
    """Как агент порождает детей: локальные потоки (`ChildManager`) или серверные задачи (`ServerChildren`)."""

    # S136-02: серверная стратегия помечает себя флагом; ядро не импортирует её класс.
    remote: bool

    def spawn(self, role: str, goal: str, *, limits: Limits | None = None, model: str | None = None,
              worktree: bool = False, background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared", brief: Mapping[str, Any] | None = None,
              isolation_note: str | None = None, parent_conversation_id: str | None = None) -> str: ...

    def wait_children(self) -> str: ...

    def child_status(self, child_id: str) -> dict[str, Any]: ...

    def cancel_child(self, child_id: str) -> bool: ...

    def wait_child(self, child_id: str) -> str: ...

    def state(self) -> dict[str, Any]: ...

    def restore(self, state: dict[str, Any] | None) -> None: ...


Runner = Callable[..., ChildReport]  # (child_id, role, goal, depth, rights, *, limits=None, ...)


def _format_report(r: ChildReport) -> str:
    return f"{r.child_id} ({r.role}){' [partial]' if r.partial else ''}: {r.summary}"


def _report_status(report: ChildReport) -> str:
    if report.stop_reason == "finish" and not report.partial:
        return "completed"
    if report.stop_reason in ("stopped", "cancelled", "user_cancel"):
        return "stopped"
    return "partial" if report.partial else "failed"


class ChildManager:
    """`wait_children` выделяет писателям отдельные ходы, остальные дети могут идти одновременно."""

    # S136-02: локальная стратегия — не серверная.
    remote = False

    def __init__(self, runner: Runner, limits: Limits, *, depth: int, parent_rights: frozenset[str], owner: str = "root",
                 budget: Budget | None = None, cancel: CancelToken | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 registry: SubagentRegistry | None = None,
                 recipe_dir: Path | None = None,
                 on_background_result: Callable[[ChildReport], None] | None = None,
                 workspace: Path | None = None,
                 on_child_event: Callable[[str, dict[str, Any]], None] | None = None,
                 parent_mcp_config: Sequence[Any] | Mapping[str, Any] | None = None,
                 max_parallel: int = MAX_PARALLEL_CHILDREN,
                 max_spawns_per_call: int = MAX_SPAWNS_PER_CALL,
                 max_live: int = MAX_LIVE_CHILDREN,
                 owner_session_id: str | None = None,
                 model_restore_validator: Callable[[str], bool] | None = None,
                 issue_limit: Callable[[], int] | None = None) -> None:
        self._runner, self._limits, self._depth = runner, limits, depth
        self._rights, self._owner, self._budget = parent_rights, owner, budget
        self._cancel = cancel
        self._should_stop = should_stop
        self._registry = registry or default_registry()
        self._recipe_dir = Path(recipe_dir) if recipe_dir is not None else None
        if owner_session_id is not None:
            _require_trusted_owner_id(owner_session_id, "owner_session_id")
        if self._recipe_dir is not None:
            _require_trusted_owner_id(owner, "owner_agent_id")
        self._owner_session_id = owner_session_id
        self._model_restore_validator = model_restore_validator
        self.issue_limit = issue_limit
        self._resource_held = False
        self._on_background_result = on_background_result
        # S134-02: workspace нужен только для честной проверки worktree→shared.
        self._workspace = Path(workspace) if workspace is not None else None
        self._on_child_event = on_child_event
        # H08-S02-03: родительский MCP-конфиг; детские декларации всегда отбрасываются.
        self._parent_mcp_config = parent_mcp_config
        # W047-01: configurable subagent concurrency & tree caps (defaults preserve legacy constants).
        self._max_parallel = max(1, int(max_parallel))
        self._max_spawns_per_call = max(1, int(max_spawns_per_call))
        self._max_live = max(1, int(max_live))
        self._pending: list[tuple[str, str, str]] = []
        self._child_limits: dict[str, Limits] = {}
        self._child_models: dict[str, str] = {}
        self._child_worktrees: dict[str, bool] = {}
        self._child_tasks: dict[str, str] = {}
        self._child_resume: dict[str, dict[str, Any] | None] = {}
        self._child_recipes: dict[str, dict[str, Any]] = {}
        self._child_spawn: dict[str, SpawnOptions] = {}
        self._child_rights: dict[str, frozenset[str]] = {}
        self._child_mcp: dict[str, Any] = {}
        # F-01 4.3.7: только внутренний spawn_zone заполняет этот словарь.
        self._zone_children: dict[str, ZoneSpawn] = {}
        self._results: dict[str, ChildReport] = {}
        self._cancelled_ids: set[str] = set()
        self._counter = 0
        self._spawn_attempts = 0
        # S139-13: counters, not token budgets (A20).
        self._spawns_since_wait = 0
        self._live: set[str] = set()
        # S133-04: background work; a result is reported to the parent exactly once.
        self._background_threads: dict[str, threading.Thread] = {}
        self._reported_background: set[str] = set()
        self._requeued_background: set[str] = set()
        self._background_slots = threading.BoundedSemaphore(self._max_parallel)
        self._lock = threading.Lock()
        self._runtime_ctx: Any = None

    def _get_runtime(self) -> Any:
        if self._runtime_ctx is None:
            from .runtime_context import RuntimeContext
            state_dir = self._recipe_dir.parent if self._recipe_dir is not None else None
            deadline_ts = getattr(self._budget, "deadline_ts", None)
            self._runtime_ctx = RuntimeContext(state_dir=state_dir, task_deadline_ts=deadline_ts)
        return self._runtime_ctx

    def _refresh_swarm_view(self, headline: str = "Subagents active") -> None:
        from .swarm_runtime import MemberState
        with self._lock:
            members = [
                MemberState(name=cid, role=role, state="working")
                for cid, role, _ in self._pending
            ]
            for cid, report in self._results.items():
                members.append(MemberState(name=cid, role=report.role, state="stopped" if report.partial else "done"))
        try:
            self._get_runtime().update_swarm_view(headline=headline, members=members)
        except Exception:  # noqa: BLE001 — monitoring never breaks execution
            pass

    def _is_stopped(self, child_id: str | None = None) -> bool:
        if child_id is not None and child_id in self._cancelled_ids:
            return True
        if self._cancel is not None and self._cancel.is_set:
            return True
        if self._should_stop is not None:
            try:
                return bool(self._should_stop())
            except Exception:  # noqa: BLE001 — fail closed on stop check error
                return True
        return False

    def _emit(self, name: str, payload: dict[str, Any]) -> None:
        """Событие наружу (журнал зон); падение обработчика не роняет дерево."""
        if self._on_child_event is None:
            return
        try:
            self._on_child_event(name, payload)
        except Exception:  # noqa: BLE001 — событие не должно ломать порождение
            pass

    def _emit_strict_isolation(self, name: str, payload: dict[str, Any]) -> None:
        """Строгая деградация допустима только после успешной записи доказательства."""
        if self._on_child_event is None:
            raise ToolError(
                f"worktree_unavailable: событие {name} не сохранено: нет durable-канала; shared fallback запрещён"
            )
        try:
            self._on_child_event(name, payload)
        except Exception as exc:  # noqa: BLE001 — fail closed on persistence failure
            raise ToolError(
                f"worktree_unavailable: событие {name} не сохранено ({type(exc).__name__}); shared fallback запрещён"
            ) from None

    def _rollback_spawn(self, child_id: str) -> None:
        """Откатить выделение ребёнка при провале события, рецепта или старта потока."""
        with self._lock:
            self._pending = [item for item in self._pending if item[0] != child_id]
            self._live.discard(child_id)
            self._background_threads.pop(child_id, None)
            self._reported_background.discard(child_id)
            for mapping in (self._child_limits, self._child_models, self._child_worktrees,
                            self._child_tasks, self._child_resume, self._child_recipes,
                            self._child_spawn, self._child_rights, self._child_mcp):
                mapping.pop(child_id, None)
            tail = child_id.rsplit(".", 1)[-1]
            if tail.isdigit() and self._counter == int(tail):
                self._counter -= 1
                self._spawn_attempts = max(0, self._spawn_attempts - 1)
                self._spawns_since_wait = max(0, self._spawns_since_wait - 1)

    # --- S134-18: recipe файлов субагент-сессий ---------------------------------------------------------
    def _trusted_owner(self) -> tuple[str, str]:
        """Return the code-supplied owner pair; never trust model/metadata ids."""
        if self._recipe_dir is None or self._owner_session_id is None:
            raise ToolError("child_recipe_owner_unknown: доверенный владелец рецепта не задан")
        owner_session = _require_trusted_owner_id(self._owner_session_id, "owner_session_id")
        owner_agent = _require_trusted_owner_id(self._owner, "owner_agent_id")
        return owner_session, owner_agent

    def _recipe_path(self, task_id: str) -> Path:
        assert self._recipe_dir is not None
        return self._recipe_dir / f"{task_id}.json"

    def _state_path(self, task_id: str) -> Path:
        assert self._recipe_dir is not None
        return self._recipe_dir / f"{task_id}.state.json"

    def _check_recipe_dir(self) -> None:
        assert self._recipe_dir is not None
        if self._recipe_dir.is_symlink():
            raise ToolError("child_recipe_path_invalid: каталог рецептов является симлинком")
        if self._recipe_dir.exists() and not self._recipe_dir.is_dir():
            raise ToolError("child_recipe_path_invalid: каталог рецептов не является каталогом")

    def _ensure_private_recipe_dir(self) -> None:
        """Recipe/state sources are persisted with owner-only 0700 directory permissions."""
        assert self._recipe_dir is not None
        self._check_recipe_dir()
        try:
            self._recipe_dir.mkdir(mode=_PRIVATE_DIR_MODE, parents=True, exist_ok=True)
            flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_CLOEXEC", 0))
            dir_fd = os.open(str(self._recipe_dir), flags)
        except FileExistsError:
            raise ToolError("child_recipe_path_invalid: каталог рецептов является симлинком или файлом") from None
        except OSError as exc:
            raise ToolError(f"child_recipe_path_invalid: {type(exc).__name__}") from None
        try:
            info = os.fstat(dir_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                raise ToolError("child_recipe_path_invalid: небезопасный владелец каталога рецептов")
            if stat.S_IMODE(info.st_mode) != _PRIVATE_DIR_MODE:
                os.fchmod(dir_fd, _PRIVATE_DIR_MODE)
        except ToolError:
            raise
        except OSError as exc:
            raise ToolError(f"child_recipe_path_invalid: {type(exc).__name__}") from None
        finally:
            os.close(dir_fd)

    def _load_recipe(self, task_id: str) -> dict[str, Any] | None:
        if self._recipe_dir is None:
            return None
        self._check_recipe_dir()
        path = self._recipe_path(task_id)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ToolError(f"child_recipe_path_invalid: рецепт субагент-сессии {task_id} не является обычным файлом")
        if not path.exists():
            return None
        trusted_session, trusted_agent = self._trusted_owner()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ToolError(f"рецепт субагент-сессии {task_id} повреждён: {type(exc).__name__}") from None
        if not isinstance(data, dict) or data.get("kind") != RECIPE_KIND:
            raise ToolError(f"рецепт субагент-сессии {task_id} не соответствует формату")
        schema = data.get("schema")
        if type(schema) is not int or schema not in (LEGACY_RECIPE_SCHEMA, RECIPE_SCHEMA):
            raise ToolError(
                f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id} имеет неподдерживаемую схему"
            )
        if data.get("task_id") != task_id:
            raise ToolError(f"рецепт субагент-сессии {task_id} не совпадает по task id")
        if not isinstance(data.get("role"), str) or not isinstance(data.get("goal"), str):
            raise ToolError(f"рецепт субагент-сессии {task_id}: нет роли или цели")
        attempts = data.get("attempts")
        if type(attempts) is not int or attempts < 0:
            raise ToolError(f"рецепт субагент-сессии {task_id}: некорректный счётчик попыток")
        if schema == LEGACY_RECIPE_SCHEMA:
            raise ToolError(
                f"child_recipe_owner_unknown: рецепт субагент-сессии {task_id} не содержит доверенного владельца"
            )
        owner_session = data.get("owner_session_id")
        owner_agent = data.get("owner_agent_id")
        if not _valid_owner_id(owner_session) or not _valid_owner_id(owner_agent):
            raise ToolError(
                f"child_recipe_owner_unknown: рецепт субагент-сессии {task_id} не содержит доверенного владельца"
            )
        if (owner_session, owner_agent) != (trusted_session, trusted_agent):
            raise ToolError(
                f"child_recipe_owner_mismatch: рецепт субагент-сессии {task_id} принадлежит другому владельцу"
            )
        return data

    def _load_resume_state(self, task_id: str) -> dict[str, Any] | None:
        if self._recipe_dir is None:
            return None
        self._check_recipe_dir()
        path = self._state_path(task_id)
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ToolError(
                f"child_resume_state_invalid: состояние субагент-сессии {task_id} не является обычным файлом"
            )
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ToolError(f"состояние субагент-сессии {task_id} повреждено: {type(exc).__name__}") from None
        if not isinstance(data, dict):
            raise ToolError(f"состояние субагент-сессии {task_id} не соответствует формату")
        schema = data.get("schema")
        if type(schema) is not int or schema not in (LEGACY_STATE_SCHEMA, STATE_SCHEMA) or data.get("kind") != STATE_KIND:
            raise ToolError(f"состояние субагент-сессии {task_id} не соответствует формату")
        try:
            self._resume_resource_refusals(data)
        except ValueError:
            raise ToolError(f"состояние субагент-сессии {task_id}: некорректные resource_refusals") from None
        messages = data.get("messages")
        step = data.get("step")
        if not isinstance(messages, list) or type(step) is not int or step < 0:
            raise ToolError(f"состояние субагент-сессии {task_id}: некорректные messages/step")
        if any(not isinstance(m, dict) or not isinstance(m.get("role"), str) or not isinstance(m.get("content"), str)
               for m in messages):
            raise ToolError(f"состояние субагент-сессии {task_id}: некорректное сообщение")
        return data

    def _recipe_text(self, task_id: str, role: str, goal: str, *, limits: Limits | None, model: str | None,
                     worktree: bool, attempts: int, status: str, summary: str = "",
                     partial: bool = False, stop_reason: str = "",
                     brief: Mapping[str, Any] | None = None,
                     isolation_note: str | None = None,
                     parent_conversation_id: str | None = None,
                     effective_tools: Sequence[str] | None = None,
                     strict_worktree: bool = False) -> str:
        owner_session: str | None = None
        owner_agent: str | None = None
        if self._owner_session_id is not None:
            owner_session, owner_agent = self._trusted_owner()
        spec = self._registry.get(role) if self._registry.has(role) else None
        data = {
            "schema": RECIPE_SCHEMA,
            "kind": RECIPE_KIND,
            "task_id": task_id,
            **(({"owner_session_id": owner_session, "owner_agent_id": owner_agent})
               if owner_session is not None else {}),
            "role": role,
            "goal": goal,
            "limits": _limits_payload(limits),
            "model": model,
            "worktree": bool(worktree),
            "max_turns": spec.max_turns if spec is not None else None,
            "attempts": attempts,
            "status": status,
            "summary": summary[:2000],
            "partial": bool(partial),
            "stop_reason": stop_reason,
            # S134-02: бриф и id родителя переживают возобновление сессии.
            "target": "local",
            "isolation": "worktree" if worktree else "shared",
            "brief": dict(brief) if brief is not None else None,
            "isolation_note": isolation_note,
            "parent_conversation_id": parent_conversation_id,
            "effective_tools": sorted(set(effective_tools)) if effective_tools is not None else None,
            "strict_worktree": bool(strict_worktree),
        }
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    def _save_recipe(self, task_id: str, role: str, goal: str, *, limits: Limits | None, model: str | None,
                     worktree: bool, attempts: int, status: str, summary: str = "",
                     partial: bool = False, stop_reason: str = "",
                     brief: Mapping[str, Any] | None = None,
                     isolation_note: str | None = None,
                     parent_conversation_id: str | None = None,
                     effective_tools: Sequence[str] | None = None,
                     strict_worktree: bool = False) -> None:
        if self._recipe_dir is None:
            return
        self._ensure_private_recipe_dir()
        text = self._recipe_text(task_id, role, goal, limits=limits, model=model, worktree=worktree,
                                 attempts=attempts, status=status, summary=summary, partial=partial,
                                 stop_reason=stop_reason, brief=brief, isolation_note=isolation_note,
                                 parent_conversation_id=parent_conversation_id,
                                 effective_tools=effective_tools, strict_worktree=strict_worktree)
        atomic_write_text(self._recipe_path(task_id), text, mode=0o600, create_parents=True)

    def _snapshot_recipe_source(self, task_id: str) -> tuple[bool, bytes | None]:
        """Snapshot pre-existing private recipe bytes before a spawn can mutate them.

        When the task recipe already exists, the read-only fence requires its
        directory/file to already be private (0700/0600, owner, single link) and
        never repairs modes; a refused source raises before any allocation or
        event. A new recipe path in an existing non-private directory returns
        absent here and is created private by the normal save.
        """
        assert self._recipe_dir is not None
        self._check_recipe_dir()
        if not self._recipe_dir.exists():
            return False, None
        name = f"{task_id}.json"
        try:
            dir_fd = _open_private_recipe_dir(self._recipe_dir)
        except ChildStateError as exc:
            # An existing non-private directory may still receive a *new* recipe
            # path: the normal save creates/hardens private 0700/0600 without
            # touching an existing source. Never repair it in this fence, and
            # refuse outright when the recipe name already exists in any form.
            raw_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
            try:
                raw_fd = os.open(str(self._recipe_dir), raw_flags)
            except OSError:
                raise ToolError(f"child_recipe_path_invalid: {exc.code}") from None
            try:
                info = os.fstat(raw_fd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                    raise ToolError(f"child_recipe_path_invalid: {exc.code}") from None
                try:
                    os.stat(name, dir_fd=raw_fd, follow_symlinks=False)
                except FileNotFoundError:
                    return False, None
                except OSError as stat_exc:
                    raise ToolError(f"child_recipe_path_invalid: {type(stat_exc).__name__}") from None
                raise ToolError(f"child_recipe_path_invalid: {exc.code}") from None
            finally:
                os.close(raw_fd)
        try:
            try:
                os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False, None
            except OSError as exc:
                raise ToolError(f"child_recipe_path_invalid: {type(exc).__name__}") from None
            try:
                raw = _read_private_source(dir_fd, name, max_bytes=_MAX_RECIPE_BYTES, label="recipe")
            except ChildStateError as exc:
                raise ToolError(f"child_recipe_path_invalid: {exc.code}") from None
            return True, raw
        finally:
            os.close(dir_fd)

    def _rollback_recipe_source(self, task_id: str, *, existed: bool, raw: bytes | None,
                                expected_text: str | None) -> None:
        """Best-effort exact recipe rollback after a failed spawn; never globs or rmtrees.

        Pre-existing bytes are restored only while the private recipe still holds
        exactly this attempt's serialized artifact (or already holds the original
        bytes). A missing, replaced, relinked or otherwise changed current file is
        preserved unchanged and the caller's original error is re-raised.
        """
        if self._recipe_dir is None:
            return
        name = f"{task_id}.json"
        try:
            dir_fd = _open_private_recipe_dir(self._recipe_dir)
        except (ChildStateError, OSError):
            return
        try:
            try:
                st_before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                return
            try:
                current = _read_private_source(dir_fd, name, max_bytes=_MAX_RECIPE_BYTES, label="recipe")
                st_after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except (ChildStateError, OSError):
                return
            if ((st_before.st_dev, st_before.st_ino, st_before.st_ctime_ns, st_before.st_nlink, st_before.st_mode)
                    != (st_after.st_dev, st_after.st_ino, st_after.st_ctime_ns, st_after.st_nlink, st_after.st_mode)):
                return
            expected = expected_text.encode("utf-8") if isinstance(expected_text, str) else None
            if existed:
                if raw is None or current == raw:
                    return
                if expected is None or current != expected:
                    return
                # `atomic_write_bytes` needs an absolute workspace to derive the
                # relative recipe name; abspath is lexical (no symlink resolution),
                # and its dir_fd/O_NOFOLLOW chain rejects unsafe intermediate links.
                workspace = Path(os.path.abspath(self._recipe_dir))
                try:
                    info = os.fstat(dir_fd)
                    ws_info = os.stat(workspace, follow_symlinks=False)
                    if (ws_info.st_dev, ws_info.st_ino) != (info.st_dev, info.st_ino):
                        return
                    atomic_write_bytes(
                        workspace / name, raw, workspace=workspace,
                        mode=0o600, expected_base_sha256=hashlib.sha256(current).hexdigest(),
                    )
                except (ToolError, OSError):
                    pass
                return
            if expected is None or current != expected:
                return
            try:
                os.unlink(name, dir_fd=dir_fd)
                os.fsync(dir_fd)
            except OSError:
                pass
        finally:
            os.close(dir_fd)

    @staticmethod
    def _resume_resource_refusals(data: dict[str, Any]) -> dict[str, str]:
        if data.get("schema") == LEGACY_STATE_SCHEMA:
            if "resource_refusals" in data:
                raise ValueError("legacy child state cannot carry resource refusals")
            return {}
        if set(data) != _STATE_FIELDS | {"resource_refusals"}:
            raise ValueError("invalid child resource state fields")
        return validate_resource_refusals(data["resource_refusals"])

    def _save_resume_state(self, task_id: str, report: ChildReport) -> None:
        if self._recipe_dir is None or report.resume_state is None:
            return
        self._ensure_private_recipe_dir()
        state = report.resume_state
        refusals = validate_resource_refusals(state.get("resource_refusals", {}))
        data = {
            "schema": STATE_SCHEMA if refusals else LEGACY_STATE_SCHEMA,
            "kind": STATE_KIND,
            "messages": state.get("messages", []),
            "step": int(state.get("step") or 0),
            "protocol_errors": int(state.get("protocol_errors") or 0),
            **({"resource_refusals": refusals} if refusals else {}),
        }
        atomic_write_text(self._state_path(task_id), json.dumps(data, ensure_ascii=False) + "\n",
                          mode=0o600, create_parents=True)

    # --- порождение ---------------------------------------------------------------------------------------
    def spawn(self, role: str, goal: str, *, limits: Limits | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: Mapping[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None,
              requested_tools: Sequence[str] | None = None,
              child_mcp_config: Any = None) -> str:
        # F-01 4.3.7: implementer запускается только внутренним spawn_zone, не моделью.
        if role in ZONE_ROLES:
            raise ToolError("роль implementer доступна только внутреннему spawn_zone зоны, не spawn")
        try:
            spec = self._registry.get(role)
        except RoleNotFoundError:
            spec = None
        if spec is None or not spec.spawnable:
            avail = ", ".join(s.name for s in self._registry.list_spawnable())
            raise ToolError(f"неизвестная роль {role!r}; доступны: {avail}")
        # H08-S02-03: fail-closed preflight tool-subset check before any state mutation.
        effective_rights = preflight_child_tools(
            role, self._rights, requested_tools=requested_tools, registry=self._registry,
        )
        # H08-S02-03: strict parent MCP inheritance; child_mcp_config is dropped, never merged.
        inherited_mcp = inherit_mcp_config(self._parent_mcp_config, child_mcp_config)
        if self._depth + 1 > self._limits.max_depth:
            raise ToolError(
                f"лимит порождения: глубина вложенности {self._limits.max_depth} достигнута "
                "(настраивается в [limits].max_depth)"
            )
        if not isinstance(background, bool):
            raise ToolError("background должен быть булевым значением")
        if task_id is not None and (not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id)):
            raise ToolError("task_id должен быть слагом [A-Za-z0-9_.-], до 64 символов")
        if task_id is not None:
            # Same explicit task id already bound to a live child in this manager is a duplicate,
            # never a second worker and never silently folded into idempotent success.
            with self._lock:
                duplicate_live = any(
                    tid == task_id and (cid in self._live or any(item[0] == cid for item in self._pending))
                    for cid, tid in self._child_tasks.items()
                )
                if duplicate_live:
                    raise ToolError(f"child_task_in_progress: задача {task_id} уже выполняется")
        # S134-02: target/isolation валидируются до любых побочных эффектов.
        if not isinstance(target, str) or target not in SPAWN_TARGETS:
            raise ToolError(f"target: ожидался local|cloud, получено {target!r}")
        if not isinstance(isolation, str) or isolation not in SPAWN_ISOLATIONS:
            raise ToolError(f"isolation: ожидался shared|worktree, получено {isolation!r}")
        if target == "cloud":
            # Без серверного транспорта — явный отказ, без тихого local-fallback.
            raise ToolError("target_unavailable: серверный транспорт не подключён; local-fallback запрещён")
        # S134-02: изоляция из параметра; legacy worktree=true эквивалентен isolation=worktree.
        explicit_isolation = isolation == "worktree"
        strict_requested = explicit_isolation
        if explicit_isolation and brief is None:
            raise ToolError("brief обязателен при isolation=worktree")
        if worktree and brief is None and not explicit_isolation:
            # Совместимость: старый вызов worktree=true синтезирует минимальный бриф.
            brief = {"objective": goal or "worktree child", "files": [], "done_when": goal or "finish"}
        if brief is not None:
            brief = normalize_brief(brief)
        note = _validate_isolation_note(isolation_note)
        parent_id = _validate_parent_conversation_id(parent_conversation_id)
        # S134-18: an existing owner-matched terminal recipe wins over the new call's
        # goal/options (metadata included), except that an explicit strict isolation
        # request must never be erased by a shared recipe.
        resume_state: dict[str, Any] | None = None
        attempts = 1
        recipe: dict[str, Any] | None = None
        resumed_recipe = False
        saved_effective_tools: frozenset[str] | None = None
        saved_strict_requested = False
        if task_id is not None:
            recipe = self._load_recipe(task_id)
            if recipe is not None:
                if recipe["role"] != role:
                    raise ToolError(f"task_id {task_id} сохранён для роли {recipe['role']!r}, не {role!r}")
                status = recipe.get("status")
                if type(status) is not str:
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id} имеет неизвестный статус"
                    )
                if status == "spawned":
                    raise ToolError(f"child_task_unresolved: задача {task_id} уже запускалась и не завершена")
                if status not in RECIPE_TERMINAL_STATUSES:
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id} имеет неизвестный статус"
                    )
                goal = recipe["goal"]
                limits = _limits_from_payload(recipe.get("limits"))
                model = recipe.get("model") if isinstance(recipe.get("model"), str) else None
                saved_worktree = recipe.get("worktree", False)
                if type(saved_worktree) is not bool:
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: некорректный worktree"
                    )
                worktree = saved_worktree
                saved_isolation = recipe.get("isolation", "worktree" if worktree else "shared")
                expected_isolation = "worktree" if worktree else "shared"
                if type(saved_isolation) is not str or saved_isolation not in SPAWN_ISOLATIONS \
                        or saved_isolation != expected_isolation:
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: некорректная isolation"
                    )
                saved_strict = recipe.get("strict_worktree", False)
                if type(saved_strict) is not bool or (saved_strict and not worktree):
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: некорректный strict_worktree"
                    )
                saved_strict_requested = saved_strict
                saved_brief = recipe.get("brief")
                if saved_brief is not None and not isinstance(saved_brief, Mapping):
                    raise ToolError(
                        f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: некорректный brief"
                    )
                brief = normalize_brief(saved_brief) if saved_brief is not None else None
                note = _validate_isolation_note(recipe.get("isolation_note"))
                parent_id = _validate_parent_conversation_id(recipe.get("parent_conversation_id"))
                raw_saved_tools = recipe.get("effective_tools")
                if raw_saved_tools is not None:
                    if (not isinstance(raw_saved_tools, list) or len(raw_saved_tools) > 256
                            or any(type(t) is not str or not t or len(t) > 128 for t in raw_saved_tools)):
                        raise ToolError(
                            f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: "
                            "некорректные effective_tools"
                        )
                    saved_effective_tools = frozenset(raw_saved_tools)
                    if not ALWAYS <= saved_effective_tools:
                        raise ToolError(
                            f"child_recipe_schema_unsupported: рецепт субагент-сессии {task_id}: "
                            "некорректные effective_tools"
                        )
                saved_turns = recipe.get("max_turns")
                if type(saved_turns) is int and saved_turns > 0:
                    base = limits if limits is not None else Limits()
                    if base.steps is None or saved_turns < base.steps:
                        limits = replace(base, steps=saved_turns)
                attempts = int(recipe["attempts"]) + 1
                resume_state = self._load_resume_state(task_id)
                resumed_recipe = True
        if saved_effective_tools is not None:
            # A resumed attempt can narrow with the caller's baseline but never widen beyond saved rights.
            effective_rights = saved_effective_tools & effective_rights
        if strict_requested:
            worktree = True
        strict_active = strict_requested or saved_strict_requested
        degrade_reason: str | None = None
        # Strict explicit `isolation="worktree"` fails closed outside Git, unless the
        # bounded isolation_note permits the visible degradation to shared. Legacy
        # `worktree=true` keeps its documented fallback semantics.
        if self._workspace is not None and strict_active \
                and not (self._workspace / ".git").exists():
            if note is None:
                raise ToolError(
                    "worktree_unavailable: workspace не git-репозиторий; нужен isolation_note для shared"
                )
            worktree = False
            strict_active = False
            degrade_reason = "not_git_workspace"
        # Re-evaluate background-writer isolation after the effective recipe/isolation is known.
        if background:
            if is_workspace_writer(effective_rights) and not worktree:
                raise ToolError("фоновая писательская роль требует worktree=true: родитель продолжает работу")
        if degrade_reason is not None and self._on_child_event is None:
            raise ToolError(
                "worktree_unavailable: событие child_isolation_degraded не сохранено: "
                "нет durable-канала; shared fallback запрещён"
            )
        if brief is not None and not resumed_recipe:
            goal = _brief_goal(goal, brief)
        recipe_existed = False
        recipe_raw: bytes | None = None
        expected_recipe_text: str | None = None
        if task_id is not None and self._recipe_dir is not None:
            recipe_existed, recipe_raw = self._snapshot_recipe_source(task_id)
            # Exact bytes `_save_recipe` will serialize below (same `_recipe_text`).
            # Rollback restores/removes only this attempt artifact, never concurrent data.
            expected_recipe_text = self._recipe_text(
                task_id, role, goal, limits=limits, model=model, worktree=worktree,
                attempts=attempts, status="spawned", brief=brief, isolation_note=note,
                parent_conversation_id=parent_id, effective_tools=effective_rights,
                strict_worktree=bool(strict_active and worktree),
            )
        with self._lock:
            if self._spawns_since_wait >= self._max_spawns_per_call:
                raise ToolError(
                    f"лимит порождения: не более {self._max_spawns_per_call} порождений на вызов; сначала wait_children "
                    "(настраивается в [subagents].max_spawns_per_call)"
                )
            if len(self._live) >= self._max_live:
                raise ToolError(
                    f"лимит порождения: живое дерево не более {self._max_live} детей "
                    "(настраивается в [subagents].max_live)"
                )
            # max_children limits a single concurrent batch (pending until wait_children).
            if self._limits.max_children is not None and len(self._pending) >= self._limits.max_children:
                raise ToolError(f"лимит порождения: одновременно не более {self._limits.max_children} детей; сначала wait_children")
            self._counter += 1
            self._spawn_attempts += 1
            self._spawns_since_wait += 1
            child_id = f"{self._owner}.{self._counter}"
            self._live.add(child_id)
            if not background:
                self._pending.append((child_id, role, goal))
            if limits is not None:
                self._child_limits[child_id] = limits
            if model is not None:
                self._child_models[child_id] = model
            if worktree:
                self._child_worktrees[child_id] = True
            if brief is not None or parent_id is not None or note is not None or background:
                self._child_spawn[child_id] = SpawnOptions(
                    target=target, isolation="worktree" if worktree else "shared",
                    brief=brief, isolation_note=note, parent_conversation_id=parent_id,
                    strict_worktree=bool(strict_active and worktree), background=bool(background),
                )
            if task_id is not None:
                self._child_tasks[child_id] = task_id
                self._child_recipes[child_id] = {
                    "task_id": task_id, "role": role, "goal": goal,
                    "limits": limits, "model": model, "worktree": worktree, "attempts": attempts,
                    "brief": brief, "isolation_note": note, "parent_conversation_id": parent_id,
                    "effective_tools": sorted(effective_rights),
                    "strict_worktree": bool(strict_active and worktree),
                }
            self._child_resume[child_id] = resume_state
            if requested_tools is not None or saved_effective_tools is not None:
                self._child_rights[child_id] = effective_rights
            if self._parent_mcp_config is not None or child_mcp_config is not None:
                self._child_mcp[child_id] = inherited_mcp
        if degrade_reason is not None:
            try:
                self._emit_strict_isolation("child_isolation_degraded", {
                    "child_id": child_id, "role": role, "requested": "worktree",
                    "fallback": "shared", "note": note, "reason": degrade_reason,
                    **({"parent_conversation_id": parent_id} if parent_id else {}),
                })
            except Exception:
                self._rollback_spawn(child_id)
                raise
        read_only = effective_rights <= (READ_ONLY_TOOLS | ALWAYS | {"stage_start", "stage_finish"})
        if worktree:
            delegation_reason, integration_cost = "isolated_work_requested", "revision_checked_merge"
        elif is_workspace_writer(effective_rights):
            delegation_reason, integration_cost = "shared_writer_serialized", "shared_write_barrier"
        elif read_only:
            delegation_reason, integration_cost = "read_only_check", "parent_review"
        else:
            delegation_reason, integration_cost = "separate_tool_task", "parent_review"
        try:
            if self._on_child_event is not None:
                self._on_child_event("delegation_decision", {
                    "child_id": child_id, "role": role, "executor": "local", "reason": delegation_reason,
                    "integration_cost": integration_cost, "state": "accepted_not_started",
                    "scope_basis": "declared_brief" if brief is not None else "not_declared",
                    "isolation_verified": False,
                })
            if task_id is not None:
                self._save_recipe(task_id, role, goal, limits=limits, model=model, worktree=worktree,
                                  attempts=attempts, status="spawned", brief=brief,
                                  isolation_note=note, parent_conversation_id=parent_id,
                                  effective_tools=effective_rights,
                                  strict_worktree=bool(strict_active and worktree))
            if background:
                thread = threading.Thread(
                    target=self._background_run,
                    args=(child_id, role, goal),
                    name=f"harness-child-{child_id}",
                    daemon=True,
                )
                with self._lock:
                    self._background_threads[child_id] = thread
                thread.start()
                text = (f"ребёнок {child_id} ({role}) запущен в фоне; управление возвращено, "
                        "итог придёт событием background-result; wait_children ждёт всех")
            else:
                text = f"ребёнок {child_id} ({role}) создан; результат — после wait_children"
        except BaseException:
            try:
                self._rollback_spawn(child_id)
                if task_id is not None and self._recipe_dir is not None:
                    self._rollback_recipe_source(
                        task_id, existed=recipe_existed, raw=recipe_raw, expected_text=expected_recipe_text,
                    )
            except Exception:  # noqa: BLE001 — rollback failure must never mask the original error
                pass
            raise
        text += f"; delegation={delegation_reason}; integration={integration_cost}"
        if recipe is not None:
            text += f"; сессия возобновлена по task id {task_id} (попытка {attempts})"
        return text

    # --- F-01 4.3.7: внутренний spawn зоны --------------------------------------------------------------
    def spawn_zone(self, zone_id: str, title: str, brief: str, *, base_sha: str, run_id: str,
                   repo: Path, worktrees_root: Path, keep_worktree: bool = False,
                   limits: Limits | None = None, model: str | None = None,
                   parent_conversation_id: str | None = None,
                   integration_branch: str | None = None,
                   items: Sequence[str] = (), files: Sequence[str] = ()) -> str:
        """Запустить зону в собственном worktree/ветке. Роль фиксирована и не принимается извне.

        Провал создания worktree — ``ToolError('worktree_unavailable: ...')`` без shared-fallback:
        зона станет ``failed``, а не запишет в общую папку.
        """
        role = "implementer"
        if role not in ZONE_ROLES:  # инвариант закрытого списка; role здесь константа
            raise ToolError(f"unsupported_zone_role: {role!r}")
        if not isinstance(zone_id, str) or ZONE_SLUG_RE.fullmatch(zone_id) is None:
            raise ToolError("zone_id: ожидался слаг [a-z0-9-], до 64 символов")
        if not isinstance(run_id, str) or ZONE_SLUG_RE.fullmatch(run_id) is None:
            raise ToolError("run_id: ожидался слаг [a-z0-9-], до 64 символов")
        if not isinstance(brief, str) or not brief.strip():
            raise ToolError("brief зоны обязателен: пустая строка недопустима")
        if not isinstance(base_sha, str) or SHA_RE.fullmatch(base_sha) is None:
            raise ToolError("base_sha: ожидался git SHA 7–64 hex")
        if not isinstance(title, str):
            raise ToolError("title зоны должен быть строкой")
        if not all(isinstance(item, str) and item for item in items):
            raise ToolError("items зоны: ожидался список непустых ID")
        if not all(isinstance(item, str) and item for item in files):
            raise ToolError("files зоны: ожидался список непустых путей")
        parent_id = _validate_parent_conversation_id(parent_conversation_id)
        repo = Path(repo)
        worktrees_root = Path(worktrees_root)
        if not repo.is_dir():
            raise ToolError("worktree_unavailable: каталог репозитория не найден")
        if self._depth + 1 > self._limits.max_depth:
            raise ToolError(
                f"лимит порождения: глубина вложенности {self._limits.max_depth} достигнута "
                "(настраивается в [limits].max_depth)"
            )
        if not self._runner_accepts_zone():
            raise ToolError("zone_runner_unsupported: runner не принимает zone-контекст")
        # Один base SHA для всех зон: разрешаем переданный SHA в полный коммит.
        try:
            full_base = _git_out(repo, "rev-parse", "--verify", f"{base_sha}^{{commit}}")
        except ToolError as exc:
            raise ToolError(f"worktree_unavailable: git rev-parse недоступен ({exc})") from None
        if not full_base.startswith(base_sha) and not base_sha.startswith(full_base):
            raise ToolError("base_sha_mismatch: база не разрешается в переданный base_sha")
        worktrees_root.mkdir(parents=True, exist_ok=True)
        desired = worktrees_root / zone_id
        if desired.exists():
            raise ToolError(f"worktree_unavailable: каталог {desired.name} уже существует")
        try:
            plan = plan_zone_worktree(
                full_base, run_id, zone_id, worktrees_root,
            )
            worktree = _git_worktree_add(repo, plan)
        except ToolError:
            _remove_worktree(repo, desired)
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            _remove_worktree(repo, desired)
            raise ToolError(f"worktree_unavailable: {type(exc).__name__}") from None
        try:
            head = _git_out(worktree, "rev-parse", "HEAD")
            if not head.startswith(full_base) and not full_base.startswith(head):
                raise ToolError("worktree_unavailable: worktree создан не от base_sha")
            brief_sha = _sha256_text(brief)
            ctx = ZoneSpawn(
                zone_id=zone_id, title=title, brief=brief, brief_sha256=brief_sha,
                base_sha=full_base, branch=plan.branch, worktree=str(worktree), repo=str(repo),
                run_id=run_id, keep_worktree=bool(keep_worktree), parent_conversation_id=parent_id,
                integration_branch=integration_branch, items=tuple(items), files=tuple(files),
            )
            zone_limits = child_limits(self._limits, limits) if limits is not None else None
            with self._lock:
                if self._spawns_since_wait >= self._max_spawns_per_call:
                    raise ToolError(
                        f"лимит порождения: не более {self._max_spawns_per_call} порождений на вызов; сначала wait_zones "
                        "(настраивается в [subagents].max_spawns_per_call)"
                    )
                if len(self._live) >= self._max_live:
                    raise ToolError(
                        f"лимит порождения: живое дерево не более {self._max_live} детей "
                        "(настраивается в [subagents].max_live)"
                    )
                if self._limits.max_children is not None and len(self._pending) >= self._limits.max_children:
                    raise ToolError(
                        f"лимит порождения: одновременно не более {self._limits.max_children} детей; сначала wait_zones"
                    )
                self._counter += 1
                self._spawn_attempts += 1
                self._spawns_since_wait += 1
                child_id = f"{self._owner}.{self._counter}"
                self._live.add(child_id)
                self._pending.append((child_id, role, brief))
                if zone_limits is not None:
                    self._child_limits[child_id] = zone_limits
                if model is not None:
                    self._child_models[child_id] = model
                self._zone_children[child_id] = ctx
                if parent_id is not None:
                    self._child_spawn[child_id] = SpawnOptions(
                        target="local", isolation="worktree", parent_conversation_id=parent_id,
                    )
        except BaseException:
            _remove_worktree(repo, desired)
            raise
        return child_id

    def _runner_accepts_kwarg(self, name: str) -> bool:
        try:
            signature = inspect.signature(self._runner)
        except (TypeError, ValueError):
            return False
        for parameter in signature.parameters.values():
            if parameter.kind is inspect.Parameter.VAR_KEYWORD:
                return True
            if parameter.name == name:
                return True
        return False

    def _runner_accepts_zone(self) -> bool:
        """Runner обязан явно принимать ``zone=``: иначе зона писала бы не в свой worktree."""
        return self._runner_accepts_kwarg("zone")

    def zone_context(self, child_id: str) -> ZoneSpawn | None:
        with self._lock:
            return self._zone_children.get(child_id)

    def cleanup_zone(self, child_id: str) -> bool:
        """Удалить worktree зоны после merge/провала; ветка остаётся до конца run."""
        with self._lock:
            ctx = self._zone_children.get(child_id)
        if ctx is None:
            return False
        _remove_worktree(Path(ctx.repo), ctx.worktree)
        return True

    def wait_zones(self, child_ids: Sequence[str]) -> dict[str, ChildReport]:
        """Запустить батч зон параллельно (свой worktree = свой workspace) и вернуть отчёты."""
        wanted = [cid for cid in dict.fromkeys(child_ids) if isinstance(cid, str)]
        with self._lock:
            self._spawns_since_wait = 0
            batch: list[tuple[str, str, str]] = []
            limits_by_id: dict[str, Limits] = {}
            models_by_id: dict[str, str] = {}
            for child_id in wanted:
                idx = next((i for i, (cid, _, _) in enumerate(self._pending) if cid == child_id), None)
                if idx is None:
                    continue
                item = self._pending.pop(idx)
                batch.append(item)
                limit = self._child_limits.pop(child_id, None)
                if limit is not None:
                    limits_by_id[child_id] = limit
                model = self._child_models.pop(child_id, None)
                if model is not None:
                    models_by_id[child_id] = model
        if batch:
            self._run_batch(batch, limits_by_id, models_by_id, {},
                            isolated={child_id for child_id, _, _ in batch})
        with self._lock:
            existing = dict(self._results)
        reports: dict[str, ChildReport] = {}
        for child_id, role, _ in batch:
            report = existing.get(child_id)
            reports[child_id] = report or ChildReport(
                child_id, role, "зона завершилась без отчёта", True, "crash",
                status="failed", reason="no_report",
            )
        for child_id in wanted:
            if child_id in reports:
                continue
            reports[child_id] = existing.get(child_id) or ChildReport(
                child_id, "implementer", "зона не найдена", True, "crash",
                status="failed", reason="unknown_child",
            )
        return reports

    def _finalize_zone(self, child_id: str, ctx: ZoneSpawn, report: ChildReport) -> ChildReport:
        """Harness (не ребёнок) коммитит грязный worktree и собирает машинный отчёт зоны."""
        worktree = Path(ctx.worktree)
        reason = report.reason
        commit_sha: str | None = None
        changed: tuple[str, ...] = ()
        status = "failed"
        try:
            if report.stop_reason != "finish" or report.partial:
                reason = reason or report.stop_reason or "failed"
            else:
                dirty = _git_out(worktree, "status", "--porcelain")
                if dirty:
                    added = _git(("git", "-C", str(worktree), "add", "-A"))
                    if added.returncode != 0:
                        reason = "commit_failed"
                    else:
                        committed = _git((
                            "git", "-C", str(worktree),
                            "-c", f"user.name={ZONE_COMMIT_NAME}",
                            "-c", f"user.email={ZONE_COMMIT_EMAIL}",
                            "commit", "-m", f"zone {ctx.zone_id}: {ctx.title}".strip(),
                        ))
                        if committed.returncode != 0:
                            reason = "commit_failed"
                head = _git_out(worktree, "rev-parse", "HEAD")
                if head == ctx.base_sha:
                    reason = reason or "no_changes"
                else:
                    commit_sha = head
                    diff = _git_out(worktree, "diff", "--name-only", f"{ctx.base_sha}..HEAD")
                    changed = tuple(line.strip() for line in diff.splitlines() if line.strip())
                    if not changed:
                        reason = reason or "no_changes"
        except ToolError as exc:
            reason = reason or f"worktree_error:{exc}"
        except (OSError, subprocess.SubprocessError) as exc:
            reason = reason or f"worktree_error:{type(exc).__name__}"
        status = "completed" if reason is None and commit_sha is not None and changed else "failed"
        report = replace(
            report, commit_sha=commit_sha, branch=ctx.branch, worktree=str(worktree),
            changed_files=changed, status=status, reason=reason, zone_id=ctx.zone_id,
        )
        return report

    def _background_run(self, child_id: str, role: str, goal: str) -> None:
        try:
            if self._is_stopped(child_id):
                report = ChildReport(child_id, role, "отменено до запуска", True, "stopped")
            else:
                with self._background_slots:
                    self._run_batch([(child_id, role, goal)],
                                    {child_id: self._child_limits[child_id]} if child_id in self._child_limits else {},
                                    {child_id: self._child_models[child_id]} if child_id in self._child_models else {},
                                    {child_id: True} if self._child_worktrees.get(child_id) else {},
                                    cycle_reserved=False)
                with self._lock:
                    if child_id in self._requeued_background:
                        return
                    report = self._results.get(child_id)
                if report is None:
                    report = ChildReport(child_id, role, "фон завершился без отчёта", True, "crash")
        except ToolError as exc:
            message = str(exc)
            if message.startswith("worktree_unavailable:"):
                report = ChildReport(child_id, role, redact(message), True, "crash",
                                     status="failed", reason="worktree_unavailable")
            else:
                report = ChildReport(child_id, role, f"фоновый ребёнок не запущен: {exc}", True, "crash")
        except Exception as exc:  # noqa: BLE001 — падение фонового ребёнка не валит родителя
            report = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash")
        self._finalize(child_id, report)
        with self._lock:
            report = self._results.get(child_id, report)
        if self._on_background_result is not None:
            try:
                self._on_background_result(report)
            except Exception:  # noqa: BLE001 — событие не должно ронять фоновый поток
                pass

    def child_status(self, child_id: str) -> dict[str, Any]:
        with self._lock:
            if child_id in self._results:
                r = self._results[child_id]
                state = "completed" if r.stop_reason == "finish" and not r.partial else (
                    "stopped" if r.stop_reason == "stopped" else ("partial" if r.partial else "failed")
                )
                return {"child_id": child_id, "role": r.role, "state": state, "summary": r.summary, "stop_reason": r.stop_reason}
            if child_id in self._background_threads:
                thread = self._background_threads[child_id]
                if thread.is_alive():
                    return {"child_id": child_id, "state": "running"}
            for cid, role, goal in self._pending:
                if cid == child_id:
                    return {"child_id": cid, "role": role, "state": "pending", "goal": goal}
        return {"child_id": child_id, "state": "unknown"}

    def cancel_child(self, child_id: str) -> bool:
        cleanup = False
        cancelled_tree: list[str] = []
        try:
            cancelled_tree = self._get_runtime().cancel_spawn_tree(child_id)
        except Exception:  # noqa: BLE001
            cancelled_tree = []
        with self._lock:
            for desc_id in cancelled_tree:
                self._cancelled_ids.add(desc_id)
            for idx, (cid, role, _) in enumerate(self._pending):
                if cid == child_id:
                    self._pending.pop(idx)
                    self._child_limits.pop(cid, None)
                    self._child_models.pop(cid, None)
                    self._child_worktrees.pop(cid, None)
                    self._child_tasks.pop(cid, None)
                    self._child_resume.pop(cid, None)
                    self._child_spawn.pop(cid, None)
                    self._child_rights.pop(cid, None)
                    self._child_mcp.pop(cid, None)
                    cleanup = cid in self._zone_children
                    self._cancelled_ids.add(cid)
                    self._live.discard(cid)
                    self._results[cid] = ChildReport(cid, role, "отменено родителем", True, "stopped")
                    break
            else:
                if child_id in self._background_threads:
                    # A running thread cannot be killed safely; the flag makes the final report "stopped".
                    self._cancelled_ids.add(child_id)
                    return True
        if cleanup:
            self.cleanup_zone(child_id)
        return cleanup

    def wait_child(self, child_id: str) -> str:
        with self._lock:
            self._spawns_since_wait = 0
            thread = self._background_threads.get(child_id)
            if thread is not None:
                already = child_id in self._reported_background
            else:
                already = False
            if child_id in self._results and thread is None:
                r = self._results[child_id]
                return _format_report(r)
            idx = next((i for i, (cid, _, _) in enumerate(self._pending) if cid == child_id), None)
            if idx is None and thread is None:
                return f"ребёнок {child_id} не найден"
            item = None
            if idx is not None:
                item = self._pending.pop(idx)
                lim = self._child_limits.pop(child_id, None)
                model = self._child_models.pop(child_id, None)
                wt = self._child_worktrees.pop(child_id, False)
        if item is not None:
            return self._run_batch([item], {child_id: lim} if lim else {}, {child_id: model} if model else {},
                                  {child_id: wt} if wt else {})
        thread.join()
        with self._lock:
            r = self._results.get(child_id)
            if r is not None:
                self._reported_background.add(child_id)
            else:
                return f"ребёнок {child_id} завершился без отчёта"
        return _format_report(r) + ("; итог уже был доставлен событием" if already else "")

    def _snapshot_owner_pair(self) -> tuple[str | None, str | None]:
        session = self._owner_session_id if self._owner_session_id is None or _valid_owner_id(self._owner_session_id) else None
        agent = self._owner if _valid_owner_id(self._owner) else None
        return session, agent

    def _try_snapshot_digest(self, name: str, *, max_bytes: int, label: str) -> str | None:
        if self._recipe_dir is None:
            return None
        try:
            dir_fd = _open_private_recipe_dir(self._recipe_dir)
        except ChildStateError:
            return None
        try:
            try:
                raw = _read_private_source(dir_fd, name, max_bytes=max_bytes, label=label)
            except ChildStateError:
                return None
            return hashlib.sha256(raw).hexdigest()
        finally:
            os.close(dir_fd)

    def state(self) -> dict[str, Any]:
        """Schema-2 snapshot for checkpoints: owner pair plus exact pending child bindings."""
        with self._lock:
            owner_session_id, owner_agent_id = self._snapshot_owner_pair()
            # Never emit a schema-2 snapshot whose attempt baseline is below its counter:
            # restore treats that relation as a monotonic counter invariant.
            snapshot_attempts = max(self._spawn_attempts, self._counter)
            queue = [[cid, role, goal] for cid, role, goal in self._pending]
            pending: dict[str, Any] = {}
            limits_snapshot: dict[str, Any] = {}
            for cid, role, goal in self._pending:
                options = self._child_spawn.get(cid)
                task_id = self._child_tasks.get(cid)
                recipe = self._child_recipes.get(cid)
                model = self._child_models.get(cid)
                worktree = bool(self._child_worktrees.get(cid, False))
                if options is not None:
                    isolation = options.isolation
                    strict_worktree = bool(options.strict_worktree)
                    note = options.isolation_note
                    brief = _brief_public(options.brief)
                    parent_id = options.parent_conversation_id
                    target = options.target
                    background = bool(options.background)
                else:
                    isolation = "worktree" if worktree else "shared"
                    strict_worktree = False
                    note = None
                    brief = None
                    parent_id = None
                    target = "local"
                    background = False
                rights = self._child_rights.get(cid)
                if rights is None:
                    rights = child_rights(role, self._rights, registry=self._registry)
                limits_obj = self._child_limits.get(cid)
                if limits_obj is not None:
                    limits_snapshot[cid] = asdict(limits_obj)
                attempt: int | None = None
                recipe_sha256: str | None = None
                resume_state_sha256: str | None = None
                if task_id is not None:
                    attempt = (int(recipe["attempts"])
                               if recipe is not None and type(recipe.get("attempts")) is int else 1)
                    recipe_sha256 = self._try_snapshot_digest(
                        f"{task_id}.json", max_bytes=_MAX_RECIPE_BYTES, label="recipe",
                    )
                    resume_state_sha256 = self._try_snapshot_digest(
                        f"{task_id}.state.json", max_bytes=_MAX_STATE_BYTES, label="resume state",
                    )
                    if resume_state_sha256 is None and self._child_resume.get(cid) is not None:
                        # A resume state was expected from disk; force restore failure rather than dropping it.
                        resume_state_sha256 = "0" * 64
                pending[cid] = {
                    "role": role,
                    "goal": goal,
                    "task_id": task_id,
                    "attempt": attempt,
                    "model": model,
                    "target": target,
                    "worktree": worktree,
                    "isolation": isolation,
                    "strict_worktree": strict_worktree,
                    "isolation_note": note,
                    "brief": brief,
                    "parent_conversation_id": parent_id,
                    "effective_tools": sorted(rights),
                    "limits": _limits_payload(limits_obj),
                    "background": background,
                    "recipe_sha256": recipe_sha256,
                    "resume_state_sha256": resume_state_sha256,
                }
            return {
                "schema_version": SNAPSHOT_SCHEMA,
                "kind": "local",
                "owner_session_id": owner_session_id,
                "owner_agent_id": owner_agent_id,
                "counter": self._counter,
                "spawn_attempts": snapshot_attempts,
                "queue": queue,
                "pending": pending,
                "child_limits": limits_snapshot,
            }

    def _restore_legacy_v1(self, state: dict[str, Any]) -> None:
        if set(state) - {"schema_version", "kind", "counter", "queue", "spawn_attempts", "child_limits"}:
            raise ChildStateError("child_snapshot_invalid", "unknown schema-1 snapshot fields")
        counter, queue = state.get("counter"), state.get("queue")
        if type(counter) is not int or counter < 0 or not isinstance(queue, list):
            raise ChildStateError("child_snapshot_invalid", "invalid schema-1 counter or queue")
        items: list[tuple[str, str, str]] = []
        for item in queue:
            if (not isinstance(item, (list, tuple)) or len(item) != 3
                    or any(type(value) is not str for value in item)):
                raise ChildStateError("child_snapshot_invalid", "invalid schema-1 queue item")
            items.append((item[0], item[1], item[2]))
        raw_attempts = state.get("spawn_attempts")
        if raw_attempts is not None and (type(raw_attempts) is not int or raw_attempts < 0):
            raise ChildStateError("child_snapshot_invalid", "invalid schema-1 spawn_attempts")
        if items:
            raise ChildStateError(
                "child_snapshot_legacy_unsupported", "schema-1 pending queue has no trusted child bindings"
            )
        if _parse_child_limits(state.get("child_limits"), set()) is None:
            raise ChildStateError("child_snapshot_invalid", "invalid schema-1 child_limits")
        # Legacy schema-1 restore counted only queued items (often 0), while a real
        # spawn advanced the counter independently. Normalize the monotonic attempt
        # baseline to at least counter so the next schema-2 snapshot stays self-consistent.
        attempts = max(counter, raw_attempts if raw_attempts is not None else counter)
        with self._lock:
            self._counter = max(self._counter, counter)
            self._spawn_attempts = max(self._spawn_attempts, attempts)

    def _validate_pending_resume_state(self, raw: bytes, task_id: str) -> dict[str, Any]:
        try:
            data = _strict_json_bytes(raw, max_bytes=_MAX_STATE_BYTES)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ChildStateError("child_snapshot_source_mismatch", "resume state JSON invalid") from None
        if not isinstance(data, dict):
            raise ChildStateError("child_snapshot_source_mismatch", "resume state fields invalid")
        schema = data.get("schema")
        if type(schema) is not int or schema not in (LEGACY_STATE_SCHEMA, STATE_SCHEMA) or data.get("kind") != STATE_KIND:
            raise ChildStateError("child_snapshot_source_mismatch", "resume state schema unsupported")
        if schema == LEGACY_STATE_SCHEMA and set(data) != _STATE_FIELDS:
            raise ChildStateError("child_snapshot_source_mismatch", "resume state fields invalid")
        try:
            self._resume_resource_refusals(data)
        except ValueError:
            raise ChildStateError("child_snapshot_source_mismatch", "resume resource refusals invalid") from None
        messages = data.get("messages")
        if not isinstance(messages, list) or len(messages) > 10000:
            raise ChildStateError("child_snapshot_source_mismatch", "resume state messages invalid")
        for message in messages:
            if (not isinstance(message, dict) or set(message) != {"role", "content"}
                    or type(message.get("role")) is not str or type(message.get("content")) is not str):
                raise ChildStateError("child_snapshot_source_mismatch", "resume state message invalid")
        step, protocol_errors = data.get("step"), data.get("protocol_errors")
        if type(step) is not int or step < 0 or type(protocol_errors) is not int or protocol_errors < 0:
            raise ChildStateError("child_snapshot_source_mismatch", "resume state counters invalid")
        return data

    def _validate_pending_recipe(self, entry: dict[str, Any], dir_fd: int) -> tuple[dict[str, Any], dict[str, Any] | None]:
        task_id = entry["task_id"]
        try:
            raw = _read_private_source(
                dir_fd, f"{task_id}.json", max_bytes=_MAX_RECIPE_BYTES, label="recipe",
            )
        except ChildStateError:
            raise
        if hashlib.sha256(raw).hexdigest() != entry["recipe_sha256"]:
            raise ChildStateError("child_recipe_digest_mismatch", "recipe bytes differ from pending snapshot digest")
        try:
            data = _strict_json_bytes(raw, max_bytes=_MAX_RECIPE_BYTES)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise ChildStateError("child_snapshot_source_mismatch", "recipe JSON invalid") from None
        if not isinstance(data, dict):
            raise ChildStateError("child_snapshot_source_mismatch", "recipe fields invalid")
        schema = data.get("schema")
        if type(schema) is not int or schema not in (LEGACY_RECIPE_SCHEMA, RECIPE_SCHEMA):
            raise ChildStateError("child_recipe_schema_unsupported", "unsupported recipe schema")
        if data.get("kind") != RECIPE_KIND or data.get("task_id") != task_id:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe identity mismatch")
        if schema == LEGACY_RECIPE_SCHEMA:
            raise ChildStateError("child_recipe_owner_unknown", "legacy recipe has no trusted owner")
        owner_session, owner_agent = data.get("owner_session_id"), data.get("owner_agent_id")
        if not _valid_owner_id(owner_session) or not _valid_owner_id(owner_agent):
            raise ChildStateError("child_recipe_owner_unknown", "recipe has no trusted owner")
        if (owner_session, owner_agent) != (self._owner_session_id, self._owner):
            raise ChildStateError("child_recipe_owner_mismatch", "recipe belongs to another owner")
        if set(data) != _RECIPE_FIELDS:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe fields invalid")
        status = data.get("status")
        if type(status) is not str:
            raise ChildStateError("child_recipe_schema_unsupported", "recipe status invalid")
        if status in RECIPE_TERMINAL_STATUSES:
            raise ChildStateError("child_task_unresolved", "terminal recipe refuses automatic pending rerun")
        if status != "spawned":
            raise ChildStateError("child_recipe_schema_unsupported", "unknown recipe status")
        attempts = data.get("attempts")
        if type(attempts) is not int or attempts < 0 or attempts != entry["attempt"]:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe attempts mismatch")
        if (data.get("role") != entry["role"] or data.get("goal") != entry["goal"]
                or data.get("model") != entry["model"]
                or type(data.get("worktree")) is not bool or data.get("worktree") != entry["worktree"]
                or data.get("isolation") != entry["isolation"]
                or type(data.get("strict_worktree")) is not bool
                or data.get("strict_worktree") != entry["strict_worktree"]
                or data.get("target") != "local"
                or data.get("parent_conversation_id") != entry["parent_conversation_id"]):
            raise ChildStateError("child_snapshot_source_mismatch", "recipe binding mismatch")
        max_turns = data.get("max_turns")
        if max_turns is not None and (type(max_turns) is not int or max_turns <= 0):
            raise ChildStateError("child_snapshot_source_mismatch", "recipe max_turns invalid")
        if type(data.get("summary")) is not str or type(data.get("partial")) is not bool \
                or type(data.get("stop_reason")) is not str:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe terminal fields invalid")
        raw_brief = data.get("brief")
        if raw_brief is None:
            recipe_brief = None
        else:
            if not isinstance(raw_brief, Mapping):
                raise ChildStateError("child_snapshot_source_mismatch", "recipe brief invalid")
            try:
                recipe_brief = _brief_public(normalize_brief(raw_brief))
            except ToolError:
                raise ChildStateError("child_snapshot_source_mismatch", "recipe brief invalid") from None
        if recipe_brief != entry["brief"] or data.get("isolation_note") != entry["isolation_note"]:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe options mismatch")
        recipe_tools = data.get("effective_tools")
        if (not isinstance(recipe_tools, list)
                or any(type(item) is not str for item in recipe_tools)
                or recipe_tools != sorted(entry["effective_tools"])):
            raise ChildStateError("child_snapshot_source_mismatch", "recipe tools mismatch")
        try:
            recipe_limits = _limits_from_payload(data.get("limits"))
        except ToolError:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe limits invalid") from None
        if _limits_payload(recipe_limits) != entry["limits"]:
            raise ChildStateError("child_snapshot_source_mismatch", "recipe limits mismatch")
        resume_state: dict[str, Any] | None = None
        state_name = f"{task_id}.state.json"
        if entry["resume_state_sha256"] is None:
            _require_private_source_absent(dir_fd, state_name, label="resume state")
        else:
            raw_state = _read_private_source(
                dir_fd, state_name, max_bytes=_MAX_STATE_BYTES, label="resume state",
            )
            if hashlib.sha256(raw_state).hexdigest() != entry["resume_state_sha256"]:
                raise ChildStateError(
                    "child_resume_state_digest_mismatch",
                    "resume state bytes differ from pending snapshot digest",
                )
            resume_state = self._validate_pending_resume_state(raw_state, task_id)
        recipe = {
            "task_id": task_id,
            "role": entry["role"],
            "goal": entry["goal"],
            "limits": entry["limits_full"],
            "model": entry["model"],
            "worktree": entry["worktree"],
            "attempts": entry["attempt"],
            "brief": entry["brief_obj"],
            "isolation_note": entry["isolation_note"],
            "parent_conversation_id": entry["parent_conversation_id"],
            "effective_tools": sorted(entry["effective_tools"]),
            "strict_worktree": entry["strict_worktree"],
        }
        return recipe, resume_state

    def _validate_snapshot_v2(self, state: dict[str, Any]) -> dict[str, Any]:
        for key in ("owner_session_id", "owner_agent_id"):
            if key not in state:
                raise ChildStateError("child_snapshot_owner_mismatch", "trusted owner missing from snapshot")
        snap_session, snap_agent = state.get("owner_session_id"), state.get("owner_agent_id")
        if snap_session is not None and not _valid_owner_id(snap_session):
            raise ChildStateError("child_snapshot_owner_mismatch", "invalid snapshot owner_session_id")
        if not _valid_owner_id(snap_agent):
            raise ChildStateError("child_snapshot_owner_mismatch", "invalid snapshot owner_agent_id")
        current_session = self._owner_session_id
        if not _valid_owner_id(self._owner):
            raise ChildStateError("child_snapshot_owner_mismatch", "current manager has no trusted owner")
        if snap_session != current_session or snap_agent != self._owner:
            raise ChildStateError("child_snapshot_owner_mismatch", "snapshot owner does not match trusted owner")
        if set(state) - _SNAPSHOT_FIELDS:
            raise ChildStateError("child_snapshot_invalid", "unknown snapshot fields")
        counter, raw_attempts = state.get("counter"), state.get("spawn_attempts", None)
        if type(counter) is not int or counter < 0:
            raise ChildStateError("child_snapshot_invalid", "invalid snapshot counter")
        if "spawn_attempts" in state:
            if type(raw_attempts) is not int or raw_attempts < 0 or raw_attempts < counter:
                raise ChildStateError("child_snapshot_invalid", "invalid snapshot spawn_attempts")
            spawn_attempts = raw_attempts
        else:
            spawn_attempts = counter
        queue, raw_pending = state.get("queue"), state.get("pending")
        if not isinstance(queue, list) or not isinstance(raw_pending, dict) or len(queue) != len(raw_pending):
            raise ChildStateError("child_snapshot_invalid", "queue and pending must agree")
        child_prefix = re.compile(r"^" + re.escape(self._owner) + r"\.([1-9][0-9]*)$")
        queue_items: list[tuple[str, str, str]] = []
        queue_ids: set[str] = set()
        max_tail = 0
        for raw_item in queue:
            if (not isinstance(raw_item, (list, tuple)) or len(raw_item) != 3
                    or any(type(value) is not str for value in raw_item)):
                raise ChildStateError("child_snapshot_invalid", "invalid queue item")
            cid, role, goal = raw_item
            match = child_prefix.fullmatch(cid)
            if match is None or cid in queue_ids:
                raise ChildStateError("child_snapshot_invalid", "invalid or duplicate child id")
            if len(role) > 128 or len(goal) > 64 * 1024:
                raise ChildStateError("child_snapshot_invalid", "queue field too large")
            if role in ZONE_ROLES or not self._registry.has(role) or not self._registry.get(role).spawnable:
                raise ChildStateError("child_snapshot_invalid", "role is not spawnable")
            tail = int(match.group(1))
            max_tail = max(max_tail, tail)
            queue_ids.add(cid)
            queue_items.append((cid, role, goal))
        if max_tail > counter:
            raise ChildStateError("child_snapshot_invalid", "child id exceeds snapshot counter")
        if set(raw_pending) != queue_ids:
            raise ChildStateError("child_snapshot_invalid", "pending keys do not match queue")
        raw_child_limits = state.get("child_limits", {})
        if not isinstance(raw_child_limits, dict):
            raise ChildStateError("child_snapshot_invalid", "invalid child_limits")
        parsed_child_limits = _parse_child_limits(raw_child_limits, queue_ids)
        if parsed_child_limits is None:
            raise ChildStateError("child_snapshot_invalid", "invalid child_limits")
        entries: dict[str, dict[str, Any]] = {}
        seen_tasks: set[str] = set()
        for cid, role, goal in queue_items:
            raw_entry = raw_pending[cid]
            if not isinstance(raw_entry, dict) or set(raw_entry) != _PENDING_FIELDS:
                raise ChildStateError("child_snapshot_invalid", "pending entry fields invalid")
            if raw_entry.get("role") != role or raw_entry.get("goal") != goal:
                raise ChildStateError("child_snapshot_invalid", "pending entry disagrees with queue")
            task_id, attempt = raw_entry.get("task_id"), raw_entry.get("attempt")
            if task_id is not None and (type(task_id) is not str or TASK_ID_RE.fullmatch(task_id) is None):
                raise ChildStateError("child_snapshot_invalid", "invalid task_id")
            if task_id is None:
                if attempt is not None:
                    raise ChildStateError("child_snapshot_invalid", "attempt requires task_id")
            else:
                if type(attempt) is not int or attempt < 1:
                    raise ChildStateError("child_snapshot_invalid", "invalid pending attempt")
                if task_id in seen_tasks:
                    raise ChildStateError("child_snapshot_invalid", "duplicate pending task_id")
                seen_tasks.add(task_id)
            model = raw_entry.get("model")
            if model is not None:
                if type(model) is not str or MODEL_ID_RE.fullmatch(model) is None:
                    raise ChildStateError("child_snapshot_model_unsupported", "invalid saved child model id")
                if self._model_restore_validator is not None and not self._model_restore_validator(model):
                    raise ChildStateError(
                        "child_snapshot_model_unsupported", "saved child model cannot be resolved without fallback",
                    )
            target = raw_entry.get("target")
            if type(target) is not str or target != "local":
                raise ChildStateError("child_snapshot_invalid", "unsupported pending target")
            worktree = raw_entry.get("worktree")
            if type(worktree) is not bool:
                raise ChildStateError("child_snapshot_invalid", "invalid worktree flag")
            isolation = raw_entry.get("isolation")
            if (type(isolation) is not str or isolation not in SPAWN_ISOLATIONS
                    or isolation != ("worktree" if worktree else "shared")):
                raise ChildStateError("child_snapshot_invalid", "invalid isolation option")
            strict_worktree = raw_entry.get("strict_worktree")
            if type(strict_worktree) is not bool or (strict_worktree and not worktree):
                raise ChildStateError("child_snapshot_invalid", "invalid strict_worktree option")
            raw_note = raw_entry.get("isolation_note")
            try:
                note = _validate_isolation_note(raw_note)
            except ToolError:
                raise ChildStateError("child_snapshot_invalid", "invalid isolation_note") from None
            if note != raw_note:
                raise ChildStateError("child_snapshot_invalid", "isolation_note is not canonical")
            raw_brief = raw_entry.get("brief")
            if raw_brief is None:
                brief_obj, brief_public = None, None
            else:
                if not isinstance(raw_brief, dict):
                    raise ChildStateError("child_snapshot_invalid", "invalid brief")
                try:
                    brief_obj = normalize_brief(raw_brief)
                except ToolError:
                    raise ChildStateError("child_snapshot_invalid", "invalid brief") from None
                brief_public = _brief_public(brief_obj)
                if brief_public != raw_brief \
                        or len(brief_public["objective"]) > 4000 or len(brief_public["files"]) > 256 \
                        or len(brief_public["done_when"]) > 256 or len(brief_public["checks"]) > 256:
                    raise ChildStateError("child_snapshot_invalid", "brief is not canonical or bounded")
            try:
                parent_id = _validate_parent_conversation_id(raw_entry.get("parent_conversation_id"))
            except ToolError:
                raise ChildStateError("child_snapshot_invalid", "invalid parent_conversation_id") from None
            if parent_id != raw_entry.get("parent_conversation_id"):
                raise ChildStateError("child_snapshot_invalid", "parent_conversation_id is not canonical")
            raw_tools = raw_entry.get("effective_tools")
            if (not isinstance(raw_tools, list) or len(raw_tools) > 256
                    or any(type(tool) is not str or not tool or len(tool) > 128 for tool in raw_tools)
                    or len(set(raw_tools)) != len(raw_tools)):
                raise ChildStateError("child_snapshot_permissions_invalid", "invalid effective_tools list")
            saved_tools = frozenset(raw_tools)
            baseline = child_rights(role, self._rights, registry=self._registry)
            if not ALWAYS <= saved_tools or not saved_tools <= baseline:
                raise ChildStateError(
                    "child_snapshot_permissions_invalid", "restored tools widen role or current parent rights",
                )
            try:
                physical_limits = _physical_limits_payload(raw_entry.get("limits"))
            except ValueError:
                raise ChildStateError("child_snapshot_invalid", "invalid pending limits") from None
            raw_background = raw_entry.get("background")
            if type(raw_background) is not bool or raw_background is not False:
                raise ChildStateError("child_snapshot_invalid", "pending child cannot be background")
            recipe_sha, state_sha = raw_entry.get("recipe_sha256"), raw_entry.get("resume_state_sha256")
            if task_id is None:
                if recipe_sha is not None or state_sha is not None:
                    raise ChildStateError("child_snapshot_invalid", "task-less child cannot bind recipe digests")
            else:
                if not _valid_sha256_hex(recipe_sha):
                    raise ChildStateError("child_snapshot_invalid", "pending task lacks recipe digest")
                if state_sha is not None and not _valid_sha256_hex(state_sha):
                    raise ChildStateError("child_snapshot_invalid", "invalid resume state digest")
            full_limits = parsed_child_limits.get(cid)
            if physical_limits is None:
                if full_limits is not None:
                    raise ChildStateError("child_snapshot_invalid", "child_limits do not match pending limits")
            elif full_limits is None or _limits_payload(full_limits) != physical_limits:
                raise ChildStateError("child_snapshot_invalid", "child_limits do not match pending limits")
            entries[cid] = {
                **raw_entry,
                "role": role,
                "goal": goal,
                "task_id": task_id,
                "attempt": attempt,
                "model": model,
                "target": target,
                "worktree": worktree,
                "isolation": isolation,
                "strict_worktree": strict_worktree,
                "isolation_note": note,
                "brief": brief_public,
                "brief_obj": brief_obj,
                "parent_conversation_id": parent_id,
                "effective_tools": sorted(saved_tools),
                "limits": physical_limits,
                "limits_full": full_limits,
                "background": raw_background,
                "recipe_sha256": recipe_sha,
                "resume_state_sha256": state_sha,
            }
        for cid, entry in entries.items():
            if entry["task_id"] is None:
                entry["recipe"] = None
                entry["resume_state"] = None
                continue
            if self._recipe_dir is None or self._owner_session_id is None:
                raise ChildStateError(
                    "child_snapshot_owner_mismatch", "pending task requires trusted owner and recipe directory",
                )
            dir_fd = _open_private_recipe_dir(self._recipe_dir)
            try:
                recipe, resume_state = self._validate_pending_recipe(entry, dir_fd)
            finally:
                os.close(dir_fd)
            entry["recipe"] = recipe
            entry["resume_state"] = resume_state
        return {
            "queue": queue_items,
            "entries": entries,
            "counter": counter,
            "spawn_attempts": spawn_attempts,
        }

    def _assert_existing_pending_matches(self, cid: str, role: str, goal: str, entry: dict[str, Any]) -> None:
        options = self._child_spawn.get(cid)
        worktree = bool(self._child_worktrees.get(cid, False))
        isolation = options.isolation if options is not None else ("worktree" if worktree else "shared")
        strict = bool(options.strict_worktree) if options is not None else False
        note = options.isolation_note if options is not None else None
        brief = _brief_public(options.brief) if options is not None else None
        parent_id = options.parent_conversation_id if options is not None else None
        rights = self._child_rights.get(cid)
        if rights is None:
            rights = child_rights(role, self._rights, registry=self._registry)
        limits_full = self._child_limits.get(cid)
        recipe = self._child_recipes.get(cid)
        attempt = int(recipe["attempts"]) if recipe is not None and type(recipe.get("attempts")) is int else None
        if (role, goal, self._child_tasks.get(cid), attempt, self._child_models.get(cid), worktree, isolation,
                strict, note, brief, parent_id, sorted(rights), _limits_payload(limits_full)) != (
                entry["role"], entry["goal"], entry["task_id"], entry["attempt"], entry["model"],
                entry["worktree"], entry["isolation"], entry["strict_worktree"], entry["isolation_note"],
                entry["brief"], entry["parent_conversation_id"], entry["effective_tools"], entry["limits"]):
            raise ChildStateError("child_snapshot_conflict", "existing pending child binding differs from snapshot")

    def _commit_snapshot_v2(self, parsed: dict[str, Any]) -> None:
        with self._lock:
            existing_pending = {cid: (role, goal) for cid, role, goal in self._pending}
            existing_tasks = dict(self._child_tasks)
            for other_cid, recipe in self._child_recipes.items():
                other_tid = recipe.get("task_id") if isinstance(recipe, dict) else None
                if isinstance(other_tid, str) and other_cid not in existing_tasks:
                    existing_tasks[other_cid] = other_tid
            to_add: list[tuple[str, str, str]] = []
            for cid, role, goal in parsed["queue"]:
                entry = parsed["entries"][cid]
                if cid in self._results or cid in self._cancelled_ids:
                    raise ChildStateError("child_snapshot_conflict", "child already finished or cancelled")
                if cid in existing_pending:
                    if existing_pending[cid] != (role, goal):
                        raise ChildStateError("child_snapshot_conflict", "child id already pending with different binding")
                    self._assert_existing_pending_matches(cid, role, goal, entry)
                    continue
                if cid in self._live:
                    raise ChildStateError("child_snapshot_conflict", "child id is already live with different binding")
                task_id = entry["task_id"]
                if task_id is not None and any(
                        other_tid == task_id and other_cid != cid for other_cid, other_tid in existing_tasks.items()):
                    raise ChildStateError("child_snapshot_conflict", "task id already bound to another child")
                to_add.append((cid, role, goal))
            self._counter = max(self._counter, parsed["counter"])
            self._spawn_attempts = max(self._spawn_attempts, parsed["spawn_attempts"])
            for cid, role, goal in to_add:
                entry = parsed["entries"][cid]
                self._pending.append((cid, role, goal))
                self._live.add(cid)
                if entry["limits_full"] is not None:
                    self._child_limits[cid] = entry["limits_full"]
                else:
                    self._child_limits.pop(cid, None)
                if entry["model"] is not None:
                    self._child_models[cid] = entry["model"]
                else:
                    self._child_models.pop(cid, None)
                if entry["worktree"]:
                    self._child_worktrees[cid] = True
                else:
                    self._child_worktrees.pop(cid, None)
                if entry["task_id"] is not None:
                    self._child_tasks[cid] = entry["task_id"]
                    self._child_recipes[cid] = dict(entry["recipe"])
                else:
                    self._child_tasks.pop(cid, None)
                    self._child_recipes.pop(cid, None)
                self._child_spawn[cid] = SpawnOptions(
                    target=entry["target"],
                    isolation=entry["isolation"],
                    brief=entry["brief_obj"],
                    isolation_note=entry["isolation_note"],
                    parent_conversation_id=entry["parent_conversation_id"],
                    strict_worktree=entry["strict_worktree"],
                    background=bool(entry["background"]),
                )
                self._child_resume[cid] = entry["resume_state"]
                self._child_rights[cid] = frozenset(entry["effective_tools"])
                self._child_mcp.pop(cid, None)
            self._spawns_since_wait = max(self._spawns_since_wait, len(self._pending))

    def restore(self, state: dict[str, Any] | None) -> None:
        """Validate the whole local snapshot before committing; foreign/corrupt input fails typed."""
        if state is None:
            return
        if not isinstance(state, dict) or state.get("kind") != "local":
            raise ChildStateError("child_snapshot_invalid", "snapshot is not a local child state object")
        schema = state.get("schema_version")
        if type(schema) is not int:
            raise ChildStateError("child_snapshot_invalid", "snapshot schema version must be an integer")
        if schema == LEGACY_SNAPSHOT_SCHEMA:
            self._restore_legacy_v1(state)
            return
        if schema != SNAPSHOT_SCHEMA:
            raise ChildStateError("child_snapshot_invalid", "unsupported child snapshot schema")
        parsed = self._validate_snapshot_v2(state)
        self._commit_snapshot_v2(parsed)

    def close_background(self) -> None:
        """Join already started background children; never start the pending spawn queue."""
        with self._lock:
            threads = list(self._background_threads.values())
        for thread in threads:
            if thread is threading.current_thread():
                raise RuntimeError("cannot join the current child worker")
            thread.join()

    @property
    def resource_held(self) -> bool:
        with self._lock:
            return bool(self._pending) and (self._resource_held or self.issue_limit is not None)

    def _issue_count(self) -> int:
        value = self.issue_limit() if self.issue_limit is not None else self._max_parallel
        if type(value) is not int or value < 0:
            raise ToolError("resource_wait: invalid measured issuance capacity")
        return min(value, self._max_parallel)

    def wait_children(self) -> str:
        capacity = self._issue_count()
        with self._lock:
            self._spawns_since_wait = 0
            self._resource_held = bool(self._pending) and capacity < len(self._pending)
            if self._pending and capacity == 0:
                return "resource_wait: дети сохранены в очереди; выполните лёгкую работу или продолжите позднее"
            unreported = set(self._background_threads) - self._reported_background
            if not self._pending and not unreported:
                return "детей нет"
            if not self._pending and not any(self._background_threads[cid].is_alive() for cid in unreported):
                # Everything already finished: consumer still gets the results once.
                lines = []
                for cid in sorted(unreported, key=_child_order):
                    r = self._results.get(cid)
                    if r is not None:
                        lines.append(_format_report(r))
                        self._reported_background.add(cid)
                return "\n".join(lines) if lines else "детей нет"
            if self._pending and self._budget is not None and not self._budget.reserve_cycle(self._limits.cycles):
                raise ToolError("cycles_exhausted: нет свободного цикла review→fix")
            count = min(len(self._pending), capacity) if self.issue_limit is not None else len(self._pending)
            batch, self._pending = self._pending[:count], self._pending[count:]
            ids = {cid for cid, _, _ in batch}
            limits_by_id = {cid: self._child_limits.pop(cid) for cid in ids if cid in self._child_limits}
            models_by_id = {cid: self._child_models.pop(cid) for cid in ids if cid in self._child_models}
            worktrees_by_id = {cid: self._child_worktrees.pop(cid) for cid in ids if cid in self._child_worktrees}
            bg_ids = sorted(unreported, key=_child_order)
        lines = []
        if batch:
            text = self._run_batch(batch, limits_by_id, models_by_id, worktrees_by_id, cycle_reserved=True)
            if text:
                lines.append(text)
        for cid in bg_ids:
            with self._lock:
                thread = self._background_threads.get(cid)
            if thread is not None:
                thread.join()
            with self._lock:
                r = self._results.get(cid)
                if r is not None:
                    lines.append(_format_report(r))
                    self._reported_background.add(cid)
        return "\n".join(lines)

    def _finalize(self, child_id: str, report: ChildReport) -> None:
        with self._lock:
            if child_id in self._cancelled_ids:
                report = ChildReport(child_id, report.role, "отменено родителем", True, "stopped")
            if report.status is None:
                report = replace(report, status=_report_status(report))
            self._results[child_id] = report
            self._live.discard(child_id)
            self._child_tasks.pop(child_id, None)
            self._child_resume.pop(child_id, None)
            recipe = self._child_recipes.pop(child_id, None)
        if recipe is not None:
            task_id = recipe["task_id"]
            status = report.status or _report_status(report)
            self._save_recipe(task_id, str(recipe["role"]), str(recipe["goal"]),
                              limits=recipe["limits"], model=recipe["model"], worktree=bool(recipe["worktree"]),
                              attempts=int(recipe["attempts"]), status=str(status),
                              summary=report.summary, partial=report.partial, stop_reason=report.stop_reason,
                              brief=recipe.get("brief"), isolation_note=recipe.get("isolation_note"),
                              parent_conversation_id=recipe.get("parent_conversation_id"),
                              effective_tools=recipe.get("effective_tools"),
                              strict_worktree=bool(recipe.get("strict_worktree", False)))
            self._save_resume_state(task_id, report)

    def _run_batch(
        self,
        batch: list[tuple[str, str, str]],
        limits_by_id: dict[str, Limits],
        models_by_id: dict[str, str],
        worktrees_by_id: dict[str, bool],
        *,
        cycle_reserved: bool = False,
        isolated: frozenset[str] | set[str] = frozenset(),
    ) -> str:
        if not cycle_reserved and self._budget is not None and not self._budget.reserve_cycle(self._limits.cycles):
            # W049-07: release live slots and record failure reason even when cycle budget rejects the batch.
            for child_id, role, _ in batch:
                self._finalize(child_id, ChildReport(child_id, role, "cycles_exhausted: нет свободного цикла review→fix", True, "cycles_exhausted", status="failed", reason="cycles_exhausted"))
            raise ToolError("cycles_exhausted: нет свободного цикла review→fix")
        results: dict[str, ChildReport] = {}
        held: set[str] = set()
        slots = threading.BoundedSemaphore(self._max_parallel)
        with self._lock:
            options_by_id = {cid: self._child_spawn.get(cid) for cid, _, _ in batch}
            tasks_by_id = {cid: self._child_tasks.get(cid) for cid, _, _ in batch}
            resume_by_id = {cid: self._child_resume.pop(cid, None) for cid, _, _ in batch}
            rights_by_id: dict[str, frozenset[str]] = {}
            for cid, role, _ in batch:
                saved_rights = self._child_rights.pop(cid, None)
                rights_by_id[cid] = (saved_rights if saved_rights is not None
                                     else child_rights(role, self._rights, registry=self._registry))

        def work(child_id: str, role: str, goal: str) -> None:
            try:
                options = options_by_id.get(child_id)
                kwargs: dict[str, Any] = {"limits": limits_by_id.get(child_id)}
                if child_id in models_by_id:
                    kwargs["per_invocation_model"] = models_by_id[child_id]
                if worktrees_by_id.get(child_id):
                    kwargs["worktree"] = True
                if options is not None and options.background and self._runner_accepts_kwarg("background"):
                    kwargs["background"] = True
                if options is not None:
                    # Saved options travel from SpawnOptions to the runner without changing
                    # ToolPort/ChildStrategy.spawn signatures.
                    if options.strict_worktree and self._runner_accepts_kwarg("strict_worktree"):
                        kwargs["strict_worktree"] = True
                    if options.isolation_note is not None and self._runner_accepts_kwarg("isolation_note"):
                        kwargs["isolation_note"] = options.isolation_note
                task_id = tasks_by_id.get(child_id)
                if task_id is not None:
                    kwargs["task_id"] = task_id
                resume_state = resume_by_id.get(child_id)
                if resume_state is not None:
                    kwargs["resume_state"] = resume_state
                zone = self._zone_children.get(child_id)
                if zone is not None:
                    # F-01: runner получает свой worktree и не создаёт вложенный.
                    kwargs["zone"] = zone
                if (child_id in self._child_mcp or self._parent_mcp_config is not None) and self._runner_accepts_kwarg("mcp_config"):
                    kwargs["mcp_config"] = self._child_mcp.pop(
                        child_id, inherit_mcp_config(self._parent_mcp_config),
                    )
                else:
                    self._child_mcp.pop(child_id, None)
                effective_rights = rights_by_id[child_id]
                report = self._runner(
                    child_id, role, goal, self._depth + 1,
                    effective_rights,
                    **kwargs,
                )
                if options is not None and options.parent_conversation_id is not None:
                    report = replace(report, parent_conversation_id=options.parent_conversation_id)
                if zone is not None:
                    report = self._finalize_zone(child_id, zone, report)
                results[child_id] = report
            except ResourceDeferred:
                held.add(child_id)
            except ToolError as exc:
                message = str(exc)
                if message.startswith("worktree_unavailable:"):
                    # Strict worktree refusal stays typed instead of becoming a generic crash.
                    failed = ChildReport(child_id, role, redact(message), True, "crash",
                                         status="failed", reason="worktree_unavailable")
                else:
                    failed = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash",
                                         status="failed", reason="crash")
                zone = self._zone_children.get(child_id)
                if zone is not None:
                    failed = self._finalize_zone(child_id, zone, failed)
                results[child_id] = failed
            except Exception as exc:  # noqa: BLE001 — падение ребёнка не валит родителя
                failed = ChildReport(child_id, role, f"ребёнок упал: {type(exc).__name__}", True, "crash",
                                     status="failed", reason="crash")
                zone = self._zone_children.get(child_id)
                if zone is not None:
                    failed = self._finalize_zone(child_id, zone, failed)
                results[child_id] = failed

        started: list[threading.Thread] = []

        def join_readers() -> None:
            for thread in started:
                thread.join()
            started.clear()

        def run_in_slot(child_id: str, role: str, goal: str) -> None:
            try:
                if not self._is_stopped(child_id):
                    work(child_id, role, goal)
            finally:
                slots.release()

        try:
            for item in batch:
                child_id, _, _ = item
                if self._is_stopped():
                    break
                if self._is_stopped(child_id):
                    continue
                if self.issue_limit is not None and self._issue_count() == 0:
                    held.add(child_id)
                    continue
                is_writer = is_workspace_writer(rights_by_id[child_id])
                if is_writer and child_id not in isolated and not worktrees_by_id.get(child_id):
                    # The full read/modify/write sequence owns the shared workspace.
                    join_readers()
                    if self.issue_limit is not None and self._issue_count() == 0:
                        held.add(child_id)
                    elif not self._is_stopped(child_id):
                        work(*item)
                    continue
                while not self._is_stopped(child_id):
                    if self.issue_limit is not None:
                        capacity = self._issue_count()
                        if capacity == 0:
                            held.add(child_id)
                            break
                        live = sum(thread.is_alive() for thread in started)
                        if live >= capacity:
                            for thread in started:
                                thread.join(timeout=0.02)
                            continue
                    if not slots.acquire(timeout=0.05):
                        continue
                    try:
                        thread = threading.Thread(target=run_in_slot, args=item, daemon=True)
                        thread.start()
                    except BaseException:
                        slots.release()
                        raise
                    started.append(thread)
                    break
        finally:
            join_readers()
            if self._budget is not None:
                if len(held) == len(batch):
                    self._budget.release_cycle()
                else:
                    self._budget.settle_cycle()
            # Resource-held entries have no effect/terminal receipt and retain their bindings.
            with self._lock:
                for child_id, role, goal in reversed(batch):
                    if child_id not in held:
                        continue
                    self._pending.insert(0, (child_id, role, goal))
                    options = self._child_spawn.get(child_id)
                    if options is not None and options.background:
                        self._child_spawn[child_id] = replace(options, background=False)
                        self._requeued_background.add(child_id)
                        self._reported_background.add(child_id)
                    if child_id in limits_by_id:
                        self._child_limits[child_id] = limits_by_id[child_id]
                    if child_id in models_by_id:
                        self._child_models[child_id] = models_by_id[child_id]
                    if child_id in worktrees_by_id:
                        self._child_worktrees[child_id] = worktrees_by_id[child_id]
                    self._child_resume[child_id] = resume_by_id[child_id]
                    self._child_rights[child_id] = rights_by_id[child_id]
                self._resource_held = self._resource_held or bool(held)
            # Every other unissued child still gets the existing cancellation/error receipt.
            for child_id, role, _ in batch:
                if child_id not in results and child_id not in held:
                    results[child_id] = ChildReport(child_id, role, "остановлено до запуска", True, "stopped")
            for child_id, report in list(results.items()):
                zone = self._zone_children.get(child_id)
                if zone is not None and report.status is None:
                    results[child_id] = self._finalize_zone(child_id, zone, report)
            for child_id, report in results.items():
                self._finalize(child_id, report)
        lines = []
        for child_id, _, _ in batch:
            if child_id in held:
                continue
            r = self._results[child_id]
            lines.append(_format_report(r))
        if held:
            lines.append("resource_wait: не начатые дети сохранены в очереди")
        return "\n".join(lines)


def _child_order(child_id: str) -> tuple[int, str]:
    tail = child_id.rsplit(".", 1)[-1]
    return (int(tail), child_id) if tail.isdigit() else (10**9, child_id)


def _limits_payload(limits: Limits | None) -> dict[str, Any] | None:
    """S134-18: only spawn-time physical limits are part of a recipe."""
    if limits is None:
        return None
    return {
        "steps": limits.steps,
        "seconds": limits.seconds,
        "cycles": limits.cycles,
    }


def _limits_from_payload(raw: object) -> Limits | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) - {"steps", "seconds", "cycles"}:
        raise ToolError("рецепт субагент-сессии: некорректные limits")
    clean: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            continue
        if key == "steps":
            if type(value) is not int or value <= 0:
                raise ToolError("рецепт субагент-сессии: некорректный steps")
        elif not finite_limit(value) or value <= 0:
            raise ToolError(f"рецепт субагент-сессии: некорректный {key}")
        clean[key] = value
    return Limits(**clean)


_LIMITS_FIELDS = {"steps", "minutes", "usd", "hard_usd", "max_children", "max_depth", "tokens", "seconds", "cycles",
                  "protocol_errors", "repeated_actions", "repeated_actions_read_only",
                  "no_progress_steps", "no_progress_read_only_steps", "denied_in_row"}
# S135-17 / S139-11: cycle-guard thresholds share the configured ranges; a snapshot
# outside them cannot have come from config, so the whole snapshot is ignored.
_LIMITS_RANGES = {
    "repeated_actions": (2, 10),
    "repeated_actions_read_only": (2, 10),
    "no_progress_steps": (3, 40),
    "no_progress_read_only_steps": (3, 40),
    "denied_in_row": (1, 10),
}


def _parse_child_limits(raw: object, known_ids: set[str]) -> dict[str, Limits] | None:
    """Лимиты детей из чекпоинта. Нет ключа — пусто; повреждённый — None (снимок игнорируется).

    `tokens` остаётся допустимым ключом: A20 закрывает только входные поверхности (конфиг,
    spawn-команда), а снимок сессии обязан восстанавливаться с теми лимитами, с которыми был записан."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        return None
    result: dict[str, Limits] = {}
    for cid, value in raw.items():
        if not isinstance(cid, str) or cid not in known_ids or not isinstance(value, dict):
            return None
        if set(value) - _LIMITS_FIELDS:
            return None
        clean: dict[str, Any] = {}
        for key, item in value.items():
            if item is None:
                continue
            if key == "max_depth":
                if type(item) is not int or item <= 0:
                    return None
            elif key == "protocol_errors":
                if type(item) is not int or item < 1:
                    return None
            elif key in _LIMITS_RANGES:
                low, high = _LIMITS_RANGES[key]
                if type(item) is not int or not low <= item <= high:
                    return None
            elif not finite_limit(item) or item <= 0:
                return None
            clean[key] = item
        result[cid] = Limits(**clean)
    return result
