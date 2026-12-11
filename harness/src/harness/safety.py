"""Правила опасного (контракт, раздел 3), секретов и режима подтверждений (approval-gate).

Режимы `ultra`/`careful` (и легаси `smart`/`always`) управляют подтверждениями;
разрушительные действия и работа с секретами — жёсткий пол SAFETY и подтверждаются
независимо от режима. Неизвестный или пустой режим работает fail-closed (B1).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from harness.actions import Action
from harness.secret_paths import (
    SECRET_COMPONENTS,
    SECRET_PREFIXES,
    SECRET_SUFFIXES,
    is_secret_path,
)

APPROVAL_MODES: frozenset[str] = frozenset({"ultra", "careful"})
LEGACY_APPROVAL_MODES: frozenset[str] = frozenset({"smart", "always"})
TEST_ONLY_APPROVAL_MODES: frozenset[str] = frozenset({"never"})
SELECTABLE_CHAT_MODES: frozenset[str] = APPROVAL_MODES | LEGACY_APPROVAL_MODES

UI_PERMISSION_MODES: frozenset[str] = frozenset({"read_only", "ask", "full"})
READ_ONLY_TOOLS: frozenset[str] = frozenset({"read", "search_files", "grep", "search_text", "skill_view", "code_search",
                                             "code_map", "wait_children", "todo_write", "todo_read"})

MODE_PROMPT_HINT: dict[str, str] = {
    "ultra": "Режим ultra: действуй инициативно, рутину решай сам, не переспрашивай; разрушительные действия и работа с секретами всё равно требуют подтверждения владельца.",
    "careful": "Режим careful: предлагай план и запрашивай подтверждение перед каждым изменяющим действием; без согласия владельца состояние не меняй.",
    "smart": "Режим smart: рутину решай сам, спрашивай только про опасные действия.",
    "always": "Режим always: запрашивай подтверждение перед любым действием, кроме чтения.",
}

DANGEROUS_LABEL = re.compile(
    r"delete|remove|destroy|drop|erase|buy|purchase|pay|checkout|order|subscribe|publish|post\b|submit|confirm|"
    r"удал|купить|оплат|заказ|опублик|отправ|подтверд",
    re.IGNORECASE,
)
DANGEROUS_TEXT = re.compile(
    r"\brm\s+-[a-z]*[rf]|\bgit\s+push\b|\bgit\s+reset\s+--hard|\bdrop\s+(table|database)\b|\btruncate\s+table\b|"
    r"\bsudo\b|\bmkfs\b|\bdd\s+if=|(curl|wget)[^|\n]*\|\s*(ba)?sh|\bchmod\s+-R\b|>\s*/dev/sd|"
    r"\bkillall\b|\bpkill\s+-9|\b(terraform|pulumi)\s+destroy\b",
    re.IGNORECASE,
)

_REDACTION_RULES_PATH = Path(__file__).with_name("redaction-rules.json")


def _load_redaction_patterns() -> tuple[tuple[re.Pattern[str], str], ...]:
    data = json.loads(_REDACTION_RULES_PATH.read_text(encoding="utf-8"))
    default_repl = str(data.get("replacement", "[секрет вырезан]"))
    compiled: list[tuple[re.Pattern[str], str]] = []
    for item in data.get("patterns", []):
        flags = 0
        for flag_name in item.get("flags", []):
            flags |= getattr(re, flag_name, 0)
        compiled.append((re.compile(item["regex"], flags), str(item.get("replace", default_repl))))
    return tuple(compiled)


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = _load_redaction_patterns()


def redact(text: str, *, extra_literals: tuple[str, ...] = (), strip_paths: tuple[str, ...] = ()) -> str:
    """Вырезать распознаваемые секреты по единым правилам `redaction-rules.json`."""
    out = text
    for literal in extra_literals:
        if literal and len(literal) >= 4:
            out = out.replace(literal, "[секрет вырезан]")
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    for host_path in strip_paths:
        if host_path:
            out = out.replace(host_path, "<workspace>")
    return out


def contains_secret(value: str) -> bool:
    """Похоже ли значение на секрет (ключ, токен, пароль). Консервативная шаблонная проверка."""
    return any(pattern.search(value) for pattern, _ in _SECRET_PATTERNS)


def looks_like_secret_path(path: str) -> bool:
    """Путь к файлу/каталогу секретов по каноническому списку `secret_paths`."""
    return is_secret_path(path)


def _action_text(action: Action) -> str:
    """Text the action writes: `content` for write, replacement blocks for edit."""
    params = action.params
    if action.type == "edit":
        parts = [params.get("search", ""), params.get("replace", "")]
        for block in params.get("blocks") or []:
            if isinstance(block, dict):
                parts.extend(str(block.get(key, "")) for key in ("search", "replace"))
        return "\n".join(str(part) for part in parts if isinstance(part, str))
    return str(params.get("content", ""))


def secret_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие работает с секретами (причина для журнала) или `None`.

    Жёсткий пол безопасности: срабатывает в любом режиме, включая `ultra` и `never`.
    """
    p = action.params
    if action.type in {"read", "write", "edit"} and looks_like_secret_path(str(p.get("path", ""))):
        return "работа с файлом секретов"
    for value in p.values():
        if isinstance(value, str) and contains_secret(value):
            return "секрет в параметрах действия"
    if action.type == "edit" and contains_secret(_action_text(action)):
        return "секрет в параметрах действия"
    return None


def outside_workspace(path: str, workspace: Path) -> bool:
    root = workspace.resolve()
    target = (root / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
    return target != root and root not in target.parents


def danger_reason(action: Action, workspace: Path) -> str | None:
    """Почему действие опасное (текст для журнала) или `None`."""
    t, p = action.type, action.params
    if t == "write" and outside_workspace(str(p.get("path", "")), workspace):
        return "запись вне рабочей папки"
    if t == "browser_click":
        label = str(p.get("label", "")) or str(p.get("selector", ""))
        if DANGEROUS_LABEL.search(label):
            return f"опасная подпись клика: {label[:60]}"
    if t == "browser_type" and DANGEROUS_TEXT.search(str(p.get("text", ""))):
        return "опасная команда в тексте ввода"
    if t in {"write", "edit"} and DANGEROUS_TEXT.search(_action_text(action)) and str(p.get("path", "")).endswith((".sh", ".bash", ".yml", ".yaml")):
        return "опасная команда в исполняемом файле"
    return None


# Network actions (`web_search`, `web_fetch`, `browser_*`) are gated by network_gate, NOT READ_ONLY_ACTIONS.
READ_ONLY_ACTIONS = frozenset({"read", "search_files", "grep", "search_text", "skill_view", "code_search",
                               "code_map", "wait_children"})


def guard_reason(action: Action, workspace: Path) -> str | None:
    """Жёсткий пол SAFETY: разрушительное действие или работа с секретами. Не зависит от режима."""
    return danger_reason(action, workspace) or secret_reason(action, workspace)


def map_ui_permission(
    permission: str,
    *,
    engine_approval: str | None = None,
) -> tuple[str, frozenset[str] | None]:
    """Map typed UI `PermissionMode` (`read_only|ask|full`) to `(engine_approval, tool_floor)`."""
    if permission not in UI_PERMISSION_MODES:
        raise ValueError(f"недопустимый UI-режим прав {permission!r}; ожидается read_only|ask|full")
    expected_engine = "ultra" if permission == "full" else "careful"
    if engine_approval is not None and engine_approval != expected_engine:
        raise ValueError(f"конфликт прав: {permission} требует engine_approval={expected_engine!r}, получено {engine_approval!r}")
    floor = READ_ONLY_TOOLS if permission == "read_only" else None
    return expected_engine, floor


def needs_confirmation(mode: str | None, action: Action, danger: str | None, secret: str | None = None) -> str | None:
    """Причина вопроса владельцу или `None`.

    Порядок (B1):
    1. Жёсткий пол `guard = danger or secret` — всегда спрашивается, даже в `ultra`/`never`.
    2. `read_only` действия (без сети) — разрешены, если не сработал `guard`.
    3. `never` (только test harness `--unsafe-auto`) — разрешает рутину, но НЕ отменяет `guard`.
    4. `ultra`/`smart` — разрешает рутину.
    5. `careful`/`always` — спрашивает перед любым изменяющим/сетевым действием.
    6. Неизвестный/`None` режим — fail-closed (всегда требует подтверждения).
    """
    guard = danger or secret
    if guard:
        return guard
    if not mode or not isinstance(mode, str):
        return f"неизвестный режим {mode!r}: требуется подтверждение"
    if mode == "never":
        return None
    if mode in {"smart", "ultra"}:
        return None
    if mode in {"always", "careful"}:
        if action.type in READ_ONLY_ACTIONS:
            return None
        return f"режим {mode}"
    return f"неизвестный режим {mode!r}: требуется подтверждение"
