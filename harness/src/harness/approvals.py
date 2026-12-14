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

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness.actions import ACTIONS
from harness.permissions import (
    DEFAULT_PROTECTED_CONTROLLER,
    PROMPT_USER_EFFECT,
    EventSink,
    PermissionPolicy,
    PermissionRule,
    ProtectedController,
    linear_glob,
)
from harness.safety import danger_reason, needs_confirmation, outside_workspace, redact, secret_reason

APPROVAL_CLASSES = frozenset({"read_project", "read_all", "write_project", "write_all", "browser", "mcp"})
RULE_PARAMS = frozenset({"path", "label", "text", "url", "server", "tool"})
MAX_RULE_CHARS = 160
MAX_PATTERN_CHARS = 128
MAX_ENTRIES = 64
_BROWSER_ACTIONS = frozenset({"browser_open", "browser_click", "browser_type", "browser_screenshot"})
_PATH_READ_ACTIONS = frozenset({"read", "grep", "search_text", "search_files", "code_search"})
PROMPT_USER_MARKER = PROMPT_USER_EFFECT
AUTO_APPROVAL_MODES = frozenset({"auto", "yolo", "ultra", "never", "smart"})
NON_BYPASSABLE_SOURCES = frozenset({"prompt_user", "human_only", "protected_controller", "safety_floor"})


class ApprovalRuleError(ValueError):
    """Некорректное правило подтверждения — ошибка конфигурации, а не «пропуск»."""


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


class ConfirmationReason(str):
    """Строковая причина подтверждения с машинным эффектом.

    Остаётся `str`, поэтому старые адаптеры и тесты продолжают работать, но цикл
    видит `effect == "deny"` и не спрашивает владельца и не идёт в JEV.
    """

    effect: str
    source: str
    rule: PermissionRule | None
    origin: str | None

    def __new__(cls, text: str, *, effect: str = "ask", source: str = "mode",
                rule: PermissionRule | None = None, origin: str | None = None) -> ConfirmationReason:
        obj = super().__new__(cls, text)
        obj.effect = effect
        obj.source = source
        obj.rule = rule
        obj.origin = origin
        return obj


def _serialize_permissions_for_revision(permissions: Any) -> Any:
    if isinstance(permissions, PermissionPolicy):
        return {
            "host": [
                {"order": r.order, "action": r.action, "resource": r.resource, "effect": r.effect}
                for r in permissions.host_rules
            ],
            "workspace": [
                {"order": r.order, "action": r.action, "resource": r.resource, "effect": r.effect}
                for r in permissions.workspace_rules
            ],
            "explicit_actions": sorted(permissions.explicit_actions),
        }
    if isinstance(permissions, ApprovalPolicy):
        return {
            "human_only": [r.raw for r in permissions.human_only],
            "auto_approve": sorted(permissions.auto_approve),
            "permissions": _serialize_permissions_for_revision(permissions.permissions),
            "protected_controller": list(permissions.protected_controller.patterns),
        }
    if isinstance(permissions, Mapping):
        return {str(k): v for k, v in sorted(permissions.items(), key=lambda kv: str(kv[0]))}
    if isinstance(permissions, (list, tuple, set, frozenset)):
        items = list(permissions)
        if isinstance(permissions, (set, frozenset)):
            items = sorted(items, key=str)
        return items
    return permissions


def compute_policy_revision(
    permissions: Any = None,
    settings: Mapping[str, Any] | None = None,
    environment: Mapping[str, Any] | None = None,
) -> str:
    """Compute a deterministic SHA-256 revision over permissions, settings, and environment (H08-S01-06)."""
    payload = {
        "permissions": _serialize_permissions_for_revision(permissions),
        "settings": (
            {str(k): v for k, v in sorted(settings.items(), key=lambda kv: str(kv[0]))}
            if settings is not None
            else {}
        ),
        "environment": (
            {str(k): str(v) for k, v in sorted(environment.items(), key=lambda kv: str(kv[0]))}
            if environment is not None
            else {}
        ),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PolicySnapshot:
    """Immutable snapshot of permissions, settings, and environment with its revision hash."""

    permissions: Any = None
    settings: Mapping[str, Any] = field(default_factory=dict)
    environment: Mapping[str, str] = field(default_factory=dict)
    revision: str = ""

    def __post_init__(self) -> None:
        if not self.revision:
            rev = compute_policy_revision(self.permissions, self.settings, self.environment)
            object.__setattr__(self, "revision", rev)


@dataclass(frozen=True)
class ScoreAuthorization:
    """JEV verdict bound to a specific policy/settings/environment snapshot revision (H08-S01-06)."""

    action_key: str
    p_no: float
    allowed: bool
    label: str
    revision: str
    issued_at: float = field(default_factory=time.time)

    def is_valid(self, current_revision: str) -> bool:
        """Return True iff the snapshot revision has not changed since issuance."""
        return bool(self.revision) and self.revision == current_revision

    def matches(self, action_key: str, current_revision: str) -> bool:
        return self.action_key == action_key and self.is_valid(current_revision)


class ScoreAuthorizationStore:
    """Stores ScoreAuthorizations and auto-invalidates whenever the snapshot revision changes."""

    def __init__(self, revision: str | None = None) -> None:
        self._revision: str | None = revision
        self._entries: dict[str, ScoreAuthorization] = {}
        self.invalidations: int = 0

    @property
    def current_revision(self) -> str | None:
        return self._revision

    def sync_revision(self, revision: str) -> int:
        """Update current revision; automatically invalidates all entries on change."""
        if self._revision is not None and self._revision != revision:
            dropped = len(self._entries)
            self._entries.clear()
            self.invalidations += 1
            self._revision = revision
            return dropped
        self._revision = revision
        return 0

    def record(self, authorization: ScoreAuthorization) -> ScoreAuthorization:
        self.sync_revision(authorization.revision)
        self._entries[authorization.action_key] = authorization
        return authorization

    def get(self, action_key: str, current_revision: str) -> ScoreAuthorization | None:
        self.sync_revision(current_revision)
        entry = self._entries.get(action_key)
        if entry is None:
            return None
        if not entry.is_valid(current_revision):
            self._entries.pop(action_key, None)
            return None
        return entry

    def invalidate(self) -> int:
        dropped = len(self._entries)
        self._entries.clear()
        self.invalidations += 1
        return dropped

    def __len__(self) -> int:
        return len(self._entries)


def is_prompt_user(reason: object) -> bool:
    """Return True if ``reason`` is a non-bypassable ``prompt-user`` marker."""
    return (
        getattr(reason, "effect", None) == PROMPT_USER_MARKER
        or getattr(reason, "source", None) == "prompt_user"
    )


@dataclass(frozen=True)
class ApprovalPolicy:
    """Разобранная политика из `[approvals]` и `[permissions]`/`policy.toml`.

    `permissions` — единый движок прав (S133-02): host-правила и workspace-политика
    проверяются до JEV. Пустая политика ничего не меняет.
    """

    human_only: tuple[ApprovalRule, ...] = ()
    auto_approve: frozenset[str] = frozenset()
    permissions: PermissionPolicy = field(default_factory=PermissionPolicy)
    protected_controller: ProtectedController = field(default_factory=lambda: DEFAULT_PROTECTED_CONTROLLER)

    @classmethod
    def from_config(cls, cfg: Any, *, workspace: str | Path | None = None,
                    workspace_trusted: bool | None = None,
                    event_sink: EventSink | None = None) -> ApprovalPolicy:
        section = getattr(cfg, "approvals", None)
        human = tuple(parse_approval_rule(entry) for entry in getattr(section, "human_only", ())) if section else ()
        auto = frozenset(getattr(section, "auto_approve", ())) if section else frozenset()
        permissions = PermissionPolicy.from_config(
            cfg, workspace=workspace, workspace_trusted=workspace_trusted, event_sink=event_sink,
        )
        return cls(human_only=human, auto_approve=auto, permissions=permissions)

    def snapshot_revision(
        self,
        *,
        settings: Mapping[str, Any] | None = None,
        environment: Mapping[str, Any] | None = None,
    ) -> str:
        """Compute snapshot revision binding permissions, settings, and environment."""
        return compute_policy_revision(self, settings=settings, environment=environment)

    def human_reason(self, action: Any, workspace: Path) -> str | None:
        """Причина подтверждения «только человек» или `None` (`S132-07`)."""
        for rule in self.human_only:
            if rule.matches(action, workspace):
                return f"только явное подтверждение владельца ([approvals].human_only: {rule.raw})"
        return None

    def auto_approved(self, action: Any, workspace: Path) -> bool:
        """Класс действия в списке auto-approve (`S135-12`); `other` не подавляется никогда."""
        return action_class(action, workspace) in self.auto_approve

    def advertised_actions(self, actions: Any) -> frozenset[str]:
        """Действия для prompt: `deny` на все ресурсы убирает действие из списка."""
        return self.permissions.advertised_actions(actions)

    def confirmation_reason(self, approval_mode: str | None, action: Any,
                            workspace: Path) -> ConfirmationReason | None:
        """Итоговое решение до JEV: deny → отказ, prompt-user/ask → вопрос, None → действие можно.

        Порядок (3.3.2 + H08-S01-06 + H08-S03-09):
        `deny` правил → `prompt-user` (не обходится auto/yolo/always) → human-only →
        явный `ask` → `ProtectedController` → жёсткий пол SAFETY → явный `allow`
        (снимает только режимный вопрос) → режим и auto-approve.
        `allow` не отменяет ни ProtectedController, ни пол SAFETY, ни JEV.
        """
        decision = self.permissions.decide(action, workspace)
        if decision.effect == "deny":
            reason = f"запрещено политикой прав ({decision.origin}: {redact(decision.rule.raw)})"
            self.permissions.record_decision(action, effect="deny", source=decision.origin or "policy",
                                             reason=reason, rule=decision.rule)
            return ConfirmationReason(reason, effect="deny", source=decision.origin or "policy",
                                      rule=decision.rule, origin=decision.origin)
        if decision.effect == PROMPT_USER_MARKER:
            raw_rule = redact(decision.rule.raw) if decision.rule is not None else decision.reason
            reason = f"правило prompt-user требует явного подтверждения владельца ({decision.origin}: {raw_rule})"
            self.permissions.record_decision(action, effect=PROMPT_USER_MARKER, source="prompt_user",
                                             reason=reason, rule=decision.rule)
            return ConfirmationReason(reason, effect=PROMPT_USER_MARKER, source="prompt_user",
                                      rule=decision.rule, origin=decision.origin)
        human = self.human_reason(action, workspace)
        if human is not None:
            self.permissions.record_decision(action, effect="ask", source="human_only", reason=human)
            return ConfirmationReason(human, source="human_only")
        if decision.effect == "ask" and decision.origin != "explicit_actions":
            raw_rule = redact(decision.rule.raw) if decision.rule is not None else redact(decision.reason)
            reason = f"политика прав требует подтверждения ({decision.origin}: {raw_rule})"
            self.permissions.record_decision(action, effect="ask", source=decision.origin or "policy",
                                             reason=reason, rule=decision.rule)
            return ConfirmationReason(reason, source=decision.origin or "policy",
                                      rule=decision.rule, origin=decision.origin)
        protected = self.protected_controller.check(action, workspace)
        if protected is not None:
            self.permissions.record_decision(action, effect="ask", source="protected_controller", reason=protected)
            return ConfirmationReason(protected, effect="ask", source="protected_controller")
        danger = danger_reason(action, workspace)
        secret = secret_reason(action, workspace)
        guard = danger or secret
        if guard is not None:
            self.permissions.record_decision(action, effect="ask", source="safety_floor", reason=guard)
            return ConfirmationReason(guard, source="safety_floor")
        if decision.effect == "ask" and decision.origin == "explicit_actions":
            raw_rule = redact(decision.rule.raw) if decision.rule is not None else redact(decision.reason)
            reason = f"критическое действие требует явного правила без wildcard (explicitActions: {raw_rule})"
            self.permissions.record_decision(action, effect="ask", source="explicit_actions",
                                             reason=reason, rule=decision.rule)
            return ConfirmationReason(reason, effect="ask", source="explicit_actions",
                                      rule=decision.rule, origin="explicit_actions")
        if decision.effect == "allow":
            self.permissions.record_decision(action, effect="allow", source=decision.origin or "policy",
                                             reason=decision.reason, rule=decision.rule)
            return None
        if approval_mode in {"auto", "yolo"}:
            self.permissions.record_decision(action, effect="allow", source="mode",
                                             reason=f"режим {approval_mode} не требует вопроса")
            return None
        ask = ("MCP tool calls require explicit approval" if action.type == "mcp_call"
               else needs_confirmation(approval_mode, action, danger, secret))
        if ask is None:
            self.permissions.record_decision(action, effect="allow", source="mode",
                                             reason=f"режим {approval_mode or 'unknown'} не требует вопроса")
            return None
        if self.auto_approved(action, workspace):
            self.permissions.record_decision(action, effect="allow", source="auto_approve", reason=ask)
            return None
        self.permissions.record_decision(action, effect="ask", source="mode", reason=ask)
        return ConfirmationReason(ask, source="mode")
