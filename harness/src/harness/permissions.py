"""Единый детерминированный движок прав (S132-06, S133-02, S137-16).

Источники правил:

* ``[permissions].rules`` host-конфига — упорядоченные правила
  ``{action, resource, effect}``; внутри источника побеждает последнее совпавшее.
* ``.harness/policy.toml`` доверенной рабочей папки — правила
  ``{action, match, effect}``, где ``match`` это ``prefix:``/``glob:``/``regex:``.
  Файл недоверенной папки не применяется вовсе: его ``allow`` не может ослабить
  host-политику, а ``deny``/``ask`` не дают чужому репозиторию управлять владельцем.

Приоритет источников (3.3.2): любой ``deny`` побеждает; затем ``ask``; ``allow``
доверенной workspace-политики не перекрывает host ``deny``/``ask``. Host ``allow``
тоже не отменяет жёсткий пол SAFETY (`safety.danger_reason`/`secret_reason`) и JEV —
это проверяет вызывающая сторона (`approvals.ApprovalPolicy`, `loop`).

Модуль намеренно не импортирует конфиг, цикл и сессию: он получает уже разобранный
конфиг и возвращает решение. Секреты в журнал не попадают: текст причины проходит
через `safety.redact`, параметры действий не сохраняются.
"""

from __future__ import annotations

import logging
import re
import stat
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from harness.actions import ACTIONS
from harness.policy_rails import extract_action_texts, normalize_command_text
from harness.safety import outside_workspace, redact
from harness.trust import TrustStore

LOGGER = logging.getLogger(__name__)

MAX_RULES = 64
MAX_RULE_CHARS = 160
MAX_PATTERN_CHARS = 128
MAX_EVENTS = 512
PROMPT_USER_EFFECT = "prompt-user"
EFFECTS = frozenset({"allow", "deny", "ask", PROMPT_USER_EFFECT})
RESOURCE_KINDS = frozenset({"any", "path", "url", "skill", "role", "server", "tool"})
PATH_RESOURCE_ACTIONS = frozenset(
    {"read", "write", "edit", "grep", "search_text", "search_files", "code_search"}
)
URL_RESOURCE_ACTIONS = frozenset({"web_fetch", "web_search", "browser_open"})
POLICY_RELATIVE_PATH = Path(".harness") / "policy.toml"
EVENT_RULE_LOADED = "permission_rule_loaded"
EVENT_DENIED = "permission_denied"
EVENT_ASK = "permission_ask"
EVENT_PROMPT_USER = "permission_prompt_user"
EVENT_ALLOWED = "permission_allowed"
EVENT_RULE_ERROR = "permission_rule_error"
EVENT_ALLOW_IGNORED_UNTRUSTED = "policy_allow_ignored_untrusted"

# H08-S01-09: Critical actions that broad wildcard allow rules NEVER open
# without an explicit non-wildcard rule matching that specific action.
EXPLICIT_ACTIONS: frozenset[str] = frozenset({
    "publish",
    "git_push",
    "git push",
    "force_push",
    "delete_outside_workdir",
    "delete_outside_workspace",
    "write_outside_workdir",
    "deploy",
    "release",
    "destroy",
    "drop_database",
    "raw_disk_op",
    "catastrophic_delete",
})
explicitActions: frozenset[str] = EXPLICIT_ACTIONS

_CRITICAL_TOOL_RE = re.compile(
    r"(?:^|[._:/-])(?:publish|deploy|release|git[_-]?push|force[_-]?push|delete|destroy|drop|truncate)(?:$|[._:/-])",
    re.IGNORECASE,
)
_CRITICAL_CLICK_RE = re.compile(
    r"\b(?:publish|delete|remove|destroy|drop|erase|buy|purchase|pay|checkout|order|deploy|release)\b",
    re.IGNORECASE,
)
_CRITICAL_COMMAND_RE = re.compile(
    r"\bgit\s+push\b|\bnpm\s+publish\b|\bcargo\s+publish\b|\btwine\s+upload\b|"
    r"\bdocker\s+push\b|\b(?:terraform|pulumi)\s+destroy\b|\bdrop\s+(?:table|database)\b|"
    r"\brm\s+-[a-z]*[rf][a-z]*\s+(?:/(?:\*|\s|$|;|&|\|)|~(?:/|\s|$)|\.\.(?:/|\s|$))",
    re.IGNORECASE,
)

# H08-S03-09: ProtectedController floor — writes/edits to harness control files
# always require explicit confirmation and cannot be bypassed by auto-allow or saved always.
PROTECTED_CONTROLLER_PATTERNS: tuple[str, ...] = (
    ".harness/**",
    "**/.harness/**",
    "policy.toml",
    "**/policy.toml",
    "plugins.toml",
    "**/plugins.toml",
    "approvals.json",
    "**/approvals.json",
    "AGENTS.md",
    "**/AGENTS.md",
)
PROTECTED_CONTROLLER_BASENAMES: frozenset[str] = frozenset({
    "policy.toml",
    "plugins.toml",
    "approvals.json",
    "agents.md",
})
PROTECTED_WRITE_ACTIONS: frozenset[str] = frozenset({"write", "edit", "delete"})

EventSink = Callable[[dict[str, Any]], None]


class PermissionRuleError(ValueError):
    """Некорректное правило — ошибка загрузки, а не молчаливый пропуск."""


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


def path_glob(pattern: str, value: str) -> bool:
    """Glob пути: `*`/`?` в пределах сегмента, `**` — ноль и более сегментов.

    Итеративный DP: глубина пути не ограничена рекурсией интерпретатора.
    """
    pattern_parts = pattern.split("/")
    value_parts = value.split("/")
    width = len(value_parts)
    tail = [False] * (width + 1)
    tail[width] = True
    for part in reversed(pattern_parts):
        row = [False] * (width + 1)
        if part == "**":
            for index in range(width, -1, -1):
                row[index] = tail[index] or (index < width and row[index + 1])
        else:
            for index in range(width):
                row[index] = linear_glob(part, value_parts[index]) and tail[index + 1]
        tail = row
    return tail[0]


def workspace_relative_path(raw: object) -> str | None:
    """Относительный путь внутри workspace; абсолютный/`..` не нормализуется.

    Такие пути не участвуют в path-правилах (ни в `allow`, ни в `deny`): они
    уходят в жёсткий пол SAFETY, который сам решает вопрос записи вне папки.
    """
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    if raw.startswith(("/", "\\")) or "\\" in raw:
        return None
    if PureWindowsPath(raw).drive:
        return None
    parts = raw.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return raw


def _has_control(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def _validate_glob_pattern(pattern: str, *, what: str, allow_empty: bool = False) -> None:
    if not isinstance(pattern, str) or (not pattern and not allow_empty):
        raise PermissionRuleError(f"{what}: нужен непустой шаблон")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise PermissionRuleError(f"{what}: шаблон длиннее {MAX_PATTERN_CHARS} символов")
    if _has_control(pattern):
        raise PermissionRuleError(f"{what}: управляющие символы в шаблоне запрещены")
    if any(char in "[]{}" for char in pattern):
        raise PermissionRuleError(f"{what}: поддерживаются только '*' и '?', без классов и групп")


def _validate_path_pattern(pattern: str) -> None:
    _validate_glob_pattern(pattern, what="path-правило")
    if pattern.startswith("/") or "\\" in pattern:
        raise PermissionRuleError("path-правило: нужен относительный путь внутри workspace")
    if any(part in {"", ".", ".."} for part in pattern.split("/")):
        raise PermissionRuleError("path-правило: недопустимый сегмент пути ('..' и пустые сегменты запрещены)")


_ESCAPABLE = frozenset(" .^$*+?[]{}()|\\-".replace(" ", ""))


def validate_linear_regex(pattern: str) -> None:
    """Линейный поднабор: литералы, `.`, классы, якоря и `*`/`+`/`?` к символу.

    Запрещены группы, альтернация, backreference, lookaround, вложенные квантификаторы
    и `{m,n}`: такой шаблон не может вызвать ReDoS и разбирается однозначно.
    """
    if not isinstance(pattern, str) or not pattern:
        raise PermissionRuleError("regex-правило: нужен непустой шаблон")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise PermissionRuleError(f"regex-правило: шаблон длиннее {MAX_PATTERN_CHARS} символов")
    index, previous_is_atom = 0, False
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            if index + 1 >= len(pattern):
                raise PermissionRuleError("regex-правило: незавершённый escape")
            escaped = pattern[index + 1]
            if escaped.isdigit():
                raise PermissionRuleError("regex-правило: backreference (обратная ссылка) запрещён")
            if escaped not in _ESCAPABLE:
                raise PermissionRuleError(f"regex-правило: escape \\{escaped} не поддерживается")
            previous_is_atom = True
            index += 2
            continue
        if char in "()":
            if index + 1 < len(pattern) and pattern[index + 1] == "?":
                raise PermissionRuleError("regex-правило: lookaround запрещён")
            raise PermissionRuleError("regex-правило: группы запрещены")
        if char == "|":
            raise PermissionRuleError("regex-правило: альтернация запрещена")
        if char in "{}":
            raise PermissionRuleError("regex-правило: квантификатор {m,n} запрещён")
        if char == "[":
            cursor = index + 1
            if cursor < len(pattern) and pattern[cursor] == "^":
                cursor += 1
            if cursor < len(pattern) and pattern[cursor] == "]":
                cursor += 1
            content_start = cursor
            while cursor < len(pattern):
                current = pattern[cursor]
                if current == "\\":
                    if cursor + 1 >= len(pattern):
                        raise PermissionRuleError("regex-правило: незавершённый escape в классе символов")
                    if pattern[cursor + 1].isdigit():
                        raise PermissionRuleError("regex-правило: backreference (обратная ссылка) запрещён")
                    cursor += 2
                    continue
                if current == "]":
                    break
                if current == "[":
                    raise PermissionRuleError("regex-правило: вложенный класс символов запрещён")
                cursor += 1
            if cursor >= len(pattern):
                raise PermissionRuleError("regex-правило: незакрытый класс символов")
            if cursor == content_start:
                raise PermissionRuleError("regex-правило: пустой класс символов")
            previous_is_atom = True
            index = cursor + 1
            continue
        if char == "]":
            raise PermissionRuleError("regex-правило: лишняя ']'")
        if char in "*+?":
            if not previous_is_atom:
                raise PermissionRuleError("regex-правило: квантификатор без атома или вложенный квантификатор запрещён")
            previous_is_atom = False
            index += 1
            continue
        if char in "^$":
            previous_is_atom = False
            index += 1
            continue
        if char == ".":
            previous_is_atom = True
            index += 1
            continue
        if _has_control(char):
            raise PermissionRuleError("regex-правило: управляющие символы запрещены")
        previous_is_atom = True
        index += 1


@dataclass(frozen=True)
class LinearRegex:
    """Проверенный линейный regex; совпадение — полное (fullmatch)."""

    pattern: str
    _compiled: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        validate_linear_regex(self.pattern)
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:  # pragma: no cover - validator rejects these
            raise PermissionRuleError(f"regex-правило: шаблон не компилируется: {exc}") from None
        object.__setattr__(self, "_compiled", compiled)

    def fullmatch(self, value: str) -> bool:
        return self._compiled.fullmatch(value) is not None


def primary_values(action: Any) -> tuple[tuple[str, str], ...]:
    """Ресурсные поля действия для workspace-`match` (path/url/label/…)."""
    kind = getattr(action, "type", "")
    params = getattr(action, "params", {}) or {}
    if kind in PATH_RESOURCE_ACTIONS:
        rel = workspace_relative_path(params.get("path"))
        return (("path", rel),) if rel is not None else ()
    if kind in URL_RESOURCE_ACTIONS:
        url = params.get("url")
        if isinstance(url, str) and url:
            return (("url", url),)
        query = params.get("query")
        if kind == "web_search" and isinstance(query, str) and query:
            # У web_search нет URL: ресурсом правила считается поисковый запрос.
            return (("url", query), ("query", query))
        return ()
    if kind == "browser_click":
        values = [("label", params.get("label")), ("selector", params.get("selector"))]
    elif kind == "browser_type":
        values = [("text", params.get("text")), ("selector", params.get("selector"))]
    elif kind == "skill_view":
        values = [("name", params.get("name"))]
    elif kind == "spawn":
        values = [("role", params.get("role"))]
    elif kind == "mcp_call":
        values = [("tool", params.get("tool")), ("server", params.get("server"))]
    else:
        cmd = params.get("command")
        if isinstance(cmd, str) and cmd:
            return (("command", cmd),)
        return ()
    return tuple((name, value) for name, value in values if isinstance(value, str) and value)


def is_explicit_action(
    action: Any,
    workspace: Path | None = None,
    *,
    explicit_actions: frozenset[str] = EXPLICIT_ACTIONS,
) -> str | None:
    """Return critical action tag if ``action`` requires an explicit non-wildcard rule (H08-S01-09)."""
    kind = str(getattr(action, "type", "") or "")
    params = getattr(action, "params", {}) or {}
    if kind in explicit_actions:
        return kind
    if kind in {"write", "edit", "delete"}:
        raw_path = params.get("path")
        if isinstance(raw_path, str) and raw_path:
            is_outside = (
                outside_workspace(raw_path, workspace)
                if workspace is not None
                else workspace_relative_path(raw_path) is None
            )
            if is_outside:
                return "delete_outside_workdir" if kind == "delete" else "write_outside_workdir"
    if kind == "mcp_call":
        tool = str(params.get("tool", "") or "")
        if tool and (tool.casefold() in explicit_actions or _CRITICAL_TOOL_RE.search(tool)):
            return f"mcp:{tool}"
    if kind == "browser_click":
        label = str(params.get("label", "") or "") or str(params.get("selector", "") or "")
        if label and _CRITICAL_CLICK_RE.search(label):
            return "publish" if "publish" in label.casefold() else f"browser_click:{label[:40]}"
    if kind in {"browser_type", "write", "edit"} or "command" in params:
        for text in extract_action_texts(action):
            normalized = normalize_command_text(text)
            hit = _CRITICAL_COMMAND_RE.search(normalized)
            if hit is not None:
                matched = hit.group(0).casefold()
                if "git" in matched and "push" in matched:
                    return "git push"
                if "publish" in matched or "upload" in matched or "docker" in matched:
                    return "publish"
                if "rm" in matched:
                    return "delete_outside_workdir"
                return matched
    return None


class ProtectedController:
    """H08-S03-09: Mandatory confirmation floor for harness control/config files.

    Writes/edits to ``.harness/**``, ``policy.toml``, ``plugins.toml``,
    ``approvals.json``, and ``AGENTS.md`` always require explicit confirmation
    and can never be bypassed by saved ``always`` or auto-allow modes.
    """

    def __init__(self, patterns: Iterable[str] = PROTECTED_CONTROLLER_PATTERNS) -> None:
        self.patterns: tuple[str, ...] = tuple(patterns)

    def _normalized_candidates(self, raw_path: str, workspace: Path | None) -> tuple[str, ...]:
        cleaned = raw_path.replace("\\", "/").strip()
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        candidates: list[str] = []
        if cleaned:
            candidates.append(cleaned)
        if workspace is not None:
            try:
                root = workspace.resolve()
                target = Path(raw_path)
                resolved = target.resolve(strict=False) if target.is_absolute() else (root / target).resolve(strict=False)
                if resolved.is_relative_to(root):
                    rel = resolved.relative_to(root).as_posix()
                    if rel and rel not in candidates:
                        candidates.append(rel)
            except OSError:
                pass
        return tuple(candidates)

    def is_protected_path(self, raw_path: object, workspace: Path | None = None) -> bool:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return False
        for candidate in self._normalized_candidates(raw_path, workspace):
            parts = [part for part in candidate.split("/") if part and part != "."]
            if not parts:
                continue
            if any(part == ".harness" for part in parts):
                return True
            if parts[-1].casefold() in PROTECTED_CONTROLLER_BASENAMES:
                return True
            folded = candidate.casefold()
            for pattern in self.patterns:
                if path_glob(pattern.casefold(), folded):
                    return True
        return False

    def check(self, action: Any, workspace: Path | None = None) -> str | None:
        kind = getattr(action, "type", "")
        if kind not in PROTECTED_WRITE_ACTIONS:
            return None
        params = getattr(action, "params", {}) or {}
        if not isinstance(params, Mapping):
            return None
        raw_path = params.get("path")
        if self.is_protected_path(raw_path, workspace):
            return (
                f"защищённый контроллер ({raw_path}): требуется явное подтверждение владельца "
                "(ProtectedController)"
            )
        return None


DEFAULT_PROTECTED_CONTROLLER = ProtectedController()


def protected_controller_reason(action: Any, workspace: Path | None = None) -> str | None:
    """Check default ProtectedController floor for ``action``."""
    return DEFAULT_PROTECTED_CONTROLLER.check(action, workspace)


@dataclass(frozen=True)
class PermissionRule:
    """Одно правило; `order` — стабильный порядок внутри своего источника."""

    order: int
    action: str
    resource: str
    effect: str
    origin: str
    raw: str
    source: str = "host"  # host | workspace
    kind: str = "any"  # any | path | url | skill | role | server | tool | primary
    pattern: str = ""
    matcher: str = "glob"  # glob | prefix | regex
    regex: LinearRegex | None = field(default=None, repr=False, compare=False)

    def matches(self, action: Any, workspace: Path) -> bool:
        if self.action != "*" and self.action != getattr(action, "type", None):
            return False
        if self.kind == "any":
            return True
        if self.source == "workspace":
            if self.matcher == "prefix" and not self.pattern:
                return True
            # Workspace-правила матчятся без учёта регистра: пример `glob:*buy*`
            # должен ловить "Buy now"; для deny это строже, для allow — предсказуемее.
            # H08-S03-08: нормализуем комментарии/переносы/кавычки/бэкслеши до сопоставления,
            # чтобы обфускация вроде `r"m"` или `r\m` не обходила `policy.toml`.
            for _name, value in primary_values(action):
                if self._match_value(value, fold=True):
                    return True
                normalized = normalize_command_text(value)
                if normalized != value and self._match_value(normalized, fold=True):
                    return True
            return False
        if self.kind == "path":
            if getattr(action, "type", None) not in PATH_RESOURCE_ACTIONS:
                return False
            rel = workspace_relative_path((getattr(action, "params", {}) or {}).get("path"))
            return rel is not None and path_glob(self.pattern, rel)
        for name, value in primary_values(action):
            # Ресурс `skill:` относится к полю действия `name`.
            field = "name" if self.kind == "skill" else self.kind
            if name == field and self._match_value(value):
                return True
        return False

    def _match_value(self, value: str, *, fold: bool = False) -> bool:
        if self.matcher == "regex":
            return self.regex is not None and self.regex.fullmatch(value)
        if fold:
            value = value.casefold()
        if self.matcher == "prefix":
            return value.startswith(self.pattern.casefold() if fold else self.pattern)
        return linear_glob(self.pattern.casefold() if fold else self.pattern, value)

    def covers_all_resources(self) -> bool:
        """Правило применимо к любому ресурсу действия (для скрытия из prompt)."""
        if self.kind == "any":
            return True
        if self.source == "workspace":
            if self.matcher == "prefix" and not self.pattern:
                return True
            return self.matcher == "glob" and self.pattern in {"*", "**"}
        # `path:**`/`url:*`/`tool:*` покрывают все значения своего ресурса.
        return self.matcher == "glob" and self.pattern in {"*", "**"}

    def is_wildcard(self) -> bool:
        """Broad wildcard rule (``action="*"`` or wildcard resource covering all targets)."""
        return self.action == "*" or self.covers_all_resources()


def wildcard_blocked_by_explicit_actions(
    rule: PermissionRule,
    action: Any,
    workspace: Path | None = None,
    *,
    explicit_actions: frozenset[str] = EXPLICIT_ACTIONS,
) -> str | None:
    """Return critical action tag if ``rule`` is a wildcard allow blocked by ``explicitActions``."""
    if rule.effect != "allow" or not rule.is_wildcard():
        return None
    return is_explicit_action(action, workspace, explicit_actions=explicit_actions)


def _rule_problem(entry: Any, allowed_keys: frozenset[str], where: str) -> Mapping[str, Any]:
    if not isinstance(entry, Mapping):
        raise PermissionRuleError(f"{where}: нужна таблица правила")
    unknown = set(entry) - allowed_keys
    if unknown:
        raise PermissionRuleError(f"{where}: неизвестные ключи {', '.join(sorted(unknown))}")
    missing = allowed_keys - set(entry)
    if missing:
        raise PermissionRuleError(f"{where}: нет ключей {', '.join(sorted(missing))}")
    return entry


def _rule_action(value: Any, where: str) -> str:
    if not isinstance(value, str) or (value != "*" and value not in ACTIONS):
        raise PermissionRuleError(f"{where}: неизвестное действие {value!r}")
    return value


def _rule_effect(value: Any, where: str) -> str:
    if not isinstance(value, str) or value not in EFFECTS:
        raise PermissionRuleError(f"{where}: неизвестный эффект {value!r} (allow|deny|ask|prompt-user)")
    return value


def _check_raw(raw: str, where: str) -> None:
    if len(raw) > MAX_RULE_CHARS:
        raise PermissionRuleError(f"{where}: правило длиннее {MAX_RULE_CHARS} символов")


def parse_host_rules(entries: Any) -> tuple[PermissionRule, ...]:
    """Строго разобрать ``[permissions].rules`` (host-конфиг)."""
    if entries is None:
        return ()
    if not isinstance(entries, (list, tuple)):
        raise PermissionRuleError("[permissions].rules: нужен массив таблиц")
    if len(entries) > MAX_RULES:
        raise PermissionRuleError(f"[permissions].rules: не больше {MAX_RULES} правил")
    rules: list[PermissionRule] = []
    for order, item in enumerate(entries):
        where = f"[permissions].rules[{order}]"
        entry = _rule_problem(item, frozenset({"action", "resource", "effect"}), where)
        action = _rule_action(entry["action"], where)
        effect = _rule_effect(entry["effect"], where)
        resource = entry["resource"]
        if not isinstance(resource, str) or not resource:
            raise PermissionRuleError(f"{where}: resource — непустая строка")
        kind, pattern = "any", ""
        if resource != "any":
            kind, separator, pattern = resource.partition(":")
            if not separator or kind not in RESOURCE_KINDS or kind == "any":
                raise PermissionRuleError(
                    f"{where}: resource {resource!r} — ожидается any или <path|url|skill|role|server|tool>:<шаблон>"
                )
            if kind == "path":
                _validate_path_pattern(pattern)
            else:
                _validate_glob_pattern(pattern, what=f"{where}: resource")
        if kind == "any" and effect == "allow":
            raise PermissionRuleError(f'{where}: resource="any" допустим только для deny/ask')
        raw = f"{action} {resource} {effect}"
        _check_raw(raw, where)
        rules.append(PermissionRule(
            order=order, action=action, resource=resource, effect=effect,
            origin="path_glob" if kind == "path" else "host_permissions",
            raw=raw, source="host", kind=kind, pattern=pattern, matcher="glob",
        ))
    return tuple(rules)


def parse_workspace_rules(data: Any) -> tuple[PermissionRule, ...]:
    """Строго разобрать ``.harness/policy.toml`` (``[[rule]]``)."""
    if not isinstance(data, Mapping):
        raise PermissionRuleError("policy.toml: нужен TOML-раздел")
    unknown = set(data) - {"rule"}
    if unknown:
        raise PermissionRuleError(f"policy.toml: неизвестные ключи {', '.join(sorted(unknown))}")
    entries = data.get("rule", [])
    if not isinstance(entries, list):
        raise PermissionRuleError("policy.toml: [[rule]] должен быть массивом таблиц")
    if len(entries) > MAX_RULES:
        raise PermissionRuleError(f"policy.toml: не больше {MAX_RULES} правил")
    rules: list[PermissionRule] = []
    for order, item in enumerate(entries):
        where = f"policy.toml [[rule]] #{order + 1}"
        entry = _rule_problem(item, frozenset({"action", "match", "effect"}), where)
        action = _rule_action(entry["action"], where)
        effect = _rule_effect(entry["effect"], where)
        match = entry["match"]
        if not isinstance(match, str):
            raise PermissionRuleError(f"{where}: match — строка prefix:/glob:/regex:")
        kind, separator, pattern = match.partition(":")
        if not separator or kind not in {"prefix", "glob", "regex"}:
            raise PermissionRuleError(f"{where}: match {match!r} — ожидается prefix:, glob: или regex:")
        if len(pattern) > MAX_PATTERN_CHARS:
            raise PermissionRuleError(f"{where}: шаблон длиннее {MAX_PATTERN_CHARS} символов")
        if _has_control(pattern):
            raise PermissionRuleError(f"{where}: управляющие символы в шаблоне запрещены")
        regex: LinearRegex | None = None
        if kind == "glob":
            _validate_glob_pattern(pattern, what=f"{where}: glob")
        elif kind == "regex":
            regex = LinearRegex(pattern)
        raw = f"{action} {match} {effect}"
        _check_raw(raw, where)
        rules.append(PermissionRule(
            order=order, action=action, resource=f"match:{match}", effect=effect,
            origin="workspace_policy", raw=raw, source="workspace",
            kind="primary", pattern=pattern, matcher=kind, regex=regex,
        ))
    return tuple(rules)


def parse_policy_toml(text: str) -> tuple[PermissionRule, ...]:
    """Разобрать текст `policy.toml`; нарушение — `PermissionRuleError`."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PermissionRuleError(f"policy.toml не разобрался: {exc}") from None
    return parse_workspace_rules(data)


@dataclass(frozen=True)
class PermissionDecision:
    effect: str | None
    reason: str = ""
    rule: PermissionRule | None = None
    origin: str | None = None
    host_rule: PermissionRule | None = None
    workspace_rule: PermissionRule | None = None


def _last_match(rules: Iterable[PermissionRule], action: Any, workspace: Path) -> PermissionRule | None:
    matched: PermissionRule | None = None
    for rule in rules:
        if rule.matches(action, workspace):
            matched = rule
    return matched


class PermissionPolicy:
    """Разобранная политика одного запуска; журнал событий — на экземпляре."""

    def __init__(self, host_rules: Iterable[PermissionRule] = (),
                 workspace_rules: Iterable[PermissionRule] = (), *,
                 event_sink: EventSink | None = None,
                 explicit_actions: Iterable[str] | None = None) -> None:
        self.host_rules = tuple(sorted(host_rules, key=lambda rule: rule.order))
        self.workspace_rules = tuple(sorted(workspace_rules, key=lambda rule: rule.order))
        self.explicit_actions: frozenset[str] = (
            EXPLICIT_ACTIONS if explicit_actions is None else frozenset(explicit_actions)
        )
        self.events: list[dict[str, Any]] = []
        self._event_sink = event_sink
        for rule in (*self.host_rules, *self.workspace_rules):
            self._emit_loaded(rule)

    @classmethod
    def from_config(cls, cfg: Any, *, workspace: str | Path | None = None,
                    workspace_trusted: bool | None = None,
                    event_sink: EventSink | None = None) -> PermissionPolicy:
        raw_rules = getattr(getattr(cfg, "permissions", None), "rules", ())
        host_rules = parse_host_rules(raw_rules)
        root = Path(workspace if workspace is not None else getattr(getattr(cfg, "workspace", None), "root", "./work"))
        policy = cls(host_rules, (), event_sink=event_sink)
        policy._load_workspace(root, workspace_trusted)
        return policy

    # --- загрузка workspace-политики ---
    def _load_workspace(self, root: Path, trusted: bool | None) -> None:
        path = root / POLICY_RELATIVE_PATH
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            self._rule_error(path, f"policy.toml недоступен: {type(exc).__name__}")
            return
        if not stat.S_ISREG(info.st_mode):
            self._rule_error(path, "policy.toml не обычный файл (symlink/каталог запрещён)")
            return
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            self._rule_error(path, f"policy.toml не читается: {type(exc).__name__}")
            return
        try:
            rules = parse_policy_toml(text)
        except PermissionRuleError as exc:
            self._rule_error(path, str(exc))
            return
        if trusted is None:
            try:
                trusted = TrustStore().is_trusted(root)
            except Exception:  # noqa: BLE001 — повреждённое хранилище доверия = недоверие
                trusted = False
        if not trusted:
            for rule in rules:
                if rule.effect == "allow":
                    self._emit({
                        "event": EVENT_ALLOW_IGNORED_UNTRUSTED,
                        "scope": "workspace",
                        "action_type": rule.action,
                        "effect": rule.effect,
                        "rule": redact(rule.raw),
                        "reason": "рабочая папка не помечена доверенной",
                    })
            return
        self.workspace_rules = rules
        for rule in rules:
            self._emit_loaded(rule)

    # --- решение ---
    def decide(self, action: Any, workspace: Path) -> PermissionDecision:
        host = _last_match(self.host_rules, action, workspace)
        local = _last_match(self.workspace_rules, action, workspace)
        effects = {rule.effect for rule in (host, local) if rule is not None}
        if "deny" in effects:
            effect = "deny"
        elif PROMPT_USER_EFFECT in effects:
            effect = PROMPT_USER_EFFECT
        elif "ask" in effects:
            effect = "ask"
        elif "allow" in effects:
            effect = "allow"
        else:
            effect = None
        chosen = next((rule for rule in (local, host) if rule is not None and rule.effect == effect), None)
        parts = []
        if host is not None:
            parts.append(f"host[{host.effect}] {host.raw}")
        if local is not None:
            parts.append(f"workspace[{local.effect}] {local.raw}")
        if effect == "allow":
            critical = is_explicit_action(action, workspace, explicit_actions=self.explicit_actions)
            if critical is not None:
                explicit_allow = next(
                    (
                        rule
                        for rule in (local, host)
                        if rule is not None and rule.effect == "allow" and not rule.is_wildcard()
                    ),
                    None,
                )
                if explicit_allow is not None:
                    chosen = explicit_allow
                else:
                    parts.append(
                        f"explicitActions: wildcard allow cannot open critical action {critical!r}"
                    )
                    return PermissionDecision(
                        effect="ask",
                        reason="; ".join(parts),
                        rule=chosen,
                        origin="explicit_actions",
                        host_rule=host,
                        workspace_rule=local,
                    )
        return PermissionDecision(
            effect=effect,
            reason="; ".join(parts),
            rule=chosen,
            origin=chosen.origin if chosen is not None else None,
            host_rule=host,
            workspace_rule=local,
        )

    def advertised_actions(self, actions: Iterable[str] | None = None) -> frozenset[str]:
        """Действия, которые можно показывать модели: `deny` на все ресурсы скрывает."""
        available = frozenset(ACTIONS) if actions is None else frozenset(actions)
        hidden: set[str] = set()
        for rule in (*self.host_rules, *self.workspace_rules):
            if rule.effect != "deny" or not rule.covers_all_resources():
                continue
            if rule.action == "*":
                hidden.update(available)
            else:
                hidden.add(rule.action)
        return available - hidden

    # --- журнал ---
    def record_decision(self, action: Any, *, effect: str, source: str,
                        reason: str | None = None, rule: PermissionRule | None = None) -> None:
        name = {
            "allow": EVENT_ALLOWED,
            "ask": EVENT_ASK,
            "deny": EVENT_DENIED,
            PROMPT_USER_EFFECT: EVENT_PROMPT_USER,
        }.get(effect)
        if name is None:
            raise ValueError(f"неизвестный эффект решения {effect!r}")
        self._emit({
            "event": name,
            "action_type": getattr(action, "type", "?"),
            "effect": effect,
            "source": source,
            "origin": rule.origin if rule is not None else None,
            "rule": redact(rule.raw) if rule is not None else None,
            "reason": redact(str(reason))[:300] if reason else None,
        })

    def take_events(self) -> list[dict[str, Any]]:
        events, self.events = self.events, []
        return events

    def _emit_loaded(self, rule: PermissionRule) -> None:
        self._emit({
            "event": EVENT_RULE_LOADED,
            "scope": rule.source,
            "origin": rule.origin,
            "action_type": rule.action,
            "resource": rule.resource,
            "effect": rule.effect,
            "rule": redact(rule.raw),
        })

    def _rule_error(self, path: Path, reason: str) -> None:
        self._emit({"event": EVENT_RULE_ERROR, "scope": "workspace", "path": str(path),
                    "reason": redact(reason)[:300]})

    def _emit(self, event: dict[str, Any]) -> None:
        record = dict(event)
        # Журнал сессии использует `kind` для имени события; поддерживаем оба имени,
        # чтобы запись можно было писать в общий журнал без переименований.
        record.setdefault("kind", record.get("event"))
        self.events.append(record)
        if len(self.events) > MAX_EVENTS:
            del self.events[:len(self.events) - MAX_EVENTS]
        sink = self._event_sink
        if sink is not None:
            try:
                sink(dict(record))
            except Exception:  # noqa: BLE001 — сбой журнала не должен менять решение
                LOGGER.warning("Не удалось записать событие политики прав")
