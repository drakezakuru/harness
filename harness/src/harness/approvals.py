"""Политика подтверждений по классам действий (`S132-07`, `S135-12`).

`S132-07` — класс «только человек»: правило `[approvals].human_only` не может
удовлетворить ни JEV, ни авто-ревьюер, ни `--unsafe-auto`; единственный путь —
явное подтверждение владельца. В non-interactive режиме такой запрос даёт
`permission_required` и остановку (см. `loop._approval_block`).

`S135-12` — политика auto-approve по классам (`read_project`, `read_all`,
`write_project`, `write_all`, `browser`, `mcp`). Auto-approve снимает только
«режимное» подтверждение (`ultra`/`careful`); жёсткий пол SAFETY (опасное
действие или секрет) по-прежнему спрашивается, а JEV для опасного остаётся.
Правило human-only сильнее auto-approve всегда.

Правило: `<класс|действие>` либо `<класс|действие>:<параметр>=<glob>`, где
параметр — `path`, `label`, `text`, `url`, `server` или `tool`, а glob — только
`*`/`?` (линейное совпадение, без классов символов и регэкспов).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.actions import ACTIONS
from harness.safety import danger_reason, needs_confirmation, outside_workspace, secret_reason

APPROVAL_CLASSES = frozenset({"read_project", "read_all", "write_project", "write_all", "browser", "mcp"})
RULE_PARAMS = frozenset({"path", "label", "text", "url", "server", "tool"})
MAX_RULE_CHARS = 160
MAX_PATTERN_CHARS = 128
MAX_ENTRIES = 64
_BROWSER_ACTIONS = frozenset({"browser_open", "browser_click", "browser_type", "browser_screenshot"})
_PATH_READ_ACTIONS = frozenset({"read", "grep", "search_text", "search_files", "code_search"})


class ApprovalRuleError(ValueError):
    """Некорректное правило подтверждения — ошибка конфигурации, а не «пропуск»."""


def linear_glob(pattern: str, value: str) -> bool:
    """`*` и `?` без регэкспов и классов символов: предсказуемо и линейно."""
    p = v = 0
    star = -1
    mark = 0
    while v < len(value):
        if p < len(pattern) and (pattern[p] == "?" or pattern[p] == value[v]):
            p += 1
            v += 1
        elif p < len(pattern) and pattern[p] == "*":
            star, mark = p, v
            p += 1
        elif star != -1:
            p = star + 1
            mark += 1
            v = mark
        else:
            return False
    while p < len(pattern) and pattern[p] == "*":
        p += 1
    return p == len(pattern)


def action_class(action: Any, workspace: Path) -> str:
    """Класс действия для auto-approve (`S135-12`); всё неперечисленное — `other`."""
    kind = action.type
    if kind in _BROWSER_ACTIONS:
        return "browser"
    if kind == "mcp_call":
        return "mcp"
    if kind in _PATH_READ_ACTIONS:
        path = action.params.get("path")
        return "read_all" if isinstance(path, str) and outside_workspace(path, workspace) else "read_project"
    if kind == "skill_view":
        return "read_project"
    if kind == "write":
        return "write_all" if outside_workspace(str(action.params.get("path", "")), workspace) else "write_project"
    return "other"


@dataclass(frozen=True)
class ApprovalRule:
    raw: str
    selector: str
    param: str | None = None
    pattern: str | None = None

    def matches(self, action: Any, workspace: Path) -> bool:
        if self.selector in APPROVAL_CLASSES:
            if action_class(action, workspace) != self.selector:
                return False
        elif action.type != self.selector:
            return False
        if self.param is None:
            return True
        value = action.params.get(self.param)
        # Human-only rules are matched case-insensitively: "BUY"/"Buy" must not slip past
        # an owner rule; only `*`/`?` are wildcards.
        return isinstance(value, str) and linear_glob((self.pattern or "").casefold(), value.casefold())


def parse_approval_rule(entry: str) -> ApprovalRule:
    """Разобрать и строго проверить одно правило; любое отклонение — `ApprovalRuleError`."""
    if not isinstance(entry, str) or not entry or entry != entry.strip() or len(entry) > MAX_RULE_CHARS:
        raise ApprovalRuleError(f"правило подтверждения: нужна непустая строка без пробелов по краям (до {MAX_RULE_CHARS})")
    selector, sep, rest = entry.partition(":")
    if selector not in APPROVAL_CLASSES and selector not in ACTIONS:
        raise ApprovalRuleError(
            f"правило {entry!r}: неизвестный класс или действие {selector!r}; "
            f"классы: {', '.join(sorted(APPROVAL_CLASSES))}"
        )
    if not sep:
        return ApprovalRule(entry, selector)
    param, eq, pattern = rest.partition("=")
    if not eq or not param or not pattern:
        raise ApprovalRuleError(f"правило {entry!r}: ожидается <параметр>=<glob>")
    if param not in RULE_PARAMS:
        raise ApprovalRuleError(f"правило {entry!r}: параметр {param!r} не поддерживается ({', '.join(sorted(RULE_PARAMS))})")
    if len(pattern) > MAX_PATTERN_CHARS or any(char in pattern for char in "[]\n\r\x00"):
        raise ApprovalRuleError(f"правило {entry!r}: glob до {MAX_PATTERN_CHARS} символов, только '*' и '?'")
    return ApprovalRule(entry, selector, param, pattern)


def validate_approval_entry(entry: str) -> None:
    """Проверка правила для строгого разбора конфига (без хранения производных структур)."""
    parse_approval_rule(entry)


def validate_auto_class(name: str) -> None:
    if name not in APPROVAL_CLASSES:
        raise ApprovalRuleError(
            f"auto-approve {name!r}: неизвестный класс; допустимы {', '.join(sorted(APPROVAL_CLASSES))}"
        )


@dataclass(frozen=True)
class ApprovalPolicy:
    """Разобранная политика из `[approvals]`; пустая политика ничего не меняет."""

    human_only: tuple[ApprovalRule, ...] = ()
    auto_approve: frozenset[str] = frozenset()

    @classmethod
    def from_config(cls, cfg: Any) -> ApprovalPolicy:
        section = getattr(cfg, "approvals", None)
        if section is None:
            return cls()
        human = tuple(parse_approval_rule(entry) for entry in getattr(section, "human_only", ()))
        auto = frozenset(getattr(section, "auto_approve", ()))
        return cls(human_only=human, auto_approve=auto)

    def human_reason(self, action: Any, workspace: Path) -> str | None:
        """Причина подтверждения «только человек» или `None` (`S132-07`)."""
        for rule in self.human_only:
            if rule.matches(action, workspace):
                return f"только явное подтверждение владельца ([approvals].human_only: {rule.raw})"
        return None

    def auto_approved(self, action: Any, workspace: Path) -> bool:
        """Класс действия в списке auto-approve (`S135-12`); `other` не подавляется никогда."""
        return action_class(action, workspace) in self.auto_approve

    def confirmation_reason(self, approval_mode: str | None, action: Any, workspace: Path) -> str | None:
        """Итоговая причина вопроса владельцу с учётом human-only и auto-approve.

        Порядок: human-only (неподавляем) → жёсткий пол SAFETY (опасное/секрет,
        auto-approve его не снимает) → режим подтверждения, который auto-approve
        может снять только для класса действия.
        """
        danger = danger_reason(action, workspace)
        secret = secret_reason(action, workspace)
        guard = danger or secret
        human = self.human_reason(action, workspace)
        if human is not None:
            return human
        ask = guard or ("MCP tool calls require explicit approval" if action.type == "mcp_call"
                        else needs_confirmation(approval_mode, action, danger, secret))
        if ask is not None and guard is None and self.auto_approved(action, workspace):
            return None
        return ask
