"""S133-06/S138-01: манифест расширений, включение по паттернам, engines и точки расширения.

Версия 0.1.4.0.2 не загружает внешний код: реестр расширяется программно
(middleware, трансформации промпта, action-спеки), а манифесты — данные.
Встроенные `builtin.policy`/`builtin.redaction` защищены от отключения и стоят
первыми в цепочках, чтобы внешний плагин не мог их обойти.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable, Iterable, Mapping, MutableMapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .actions import ActionSpec
from .safety import redact

_PRIVATE_FIELDS = frozenset({
    "headers", "env", "authorization", "cookie", "password", "secret", "token", "api_key",
})


# Предел длины результата трансформации промпта: механическая защита от роста,
# не пользовательский «КБ-бюджет» (A20).
MAX_PROMPT_CHARS = 200_000
MAX_EVENT_LOG = 200

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
PLUGIN_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
PLUGIN_KINDS = frozenset({"plugin", "skills", "commands", "hooks", "mcp", "package"})
MANIFEST_KEYS = frozenset({
    "id", "name", "version", "kind", "engines", "capabilities", "builtin", "disable_allowed", "exempt",
})

BUILTIN_POLICY_ID = "builtin.policy"
BUILTIN_REDACTION_ID = "builtin.redaction"

_ENGINE_TOKEN_RE = re.compile(r"^(>=|<=|==|!=|>|<|=|\*)(\d+\.\d+\.\d+)?$")
_ENGINE_OPERATOR_GAP_RE = re.compile(r"(>=|<=|==|!=|>|<|=)\s+")


class PluginError(ValueError):
    """Ошибка модели плагинов; `code` — машинный код для событий и CLI."""

    def __init__(self, message: str, code: str = "plugin_invalid") -> None:
        super().__init__(message)
        self.code = code


class PluginManifestError(PluginError):
    def __init__(self, message: str, code: str = "plugin_manifest_invalid") -> None:
        super().__init__(message, code)


class PluginEnginesError(PluginError):
    def __init__(self, message: str, code: str = "plugin_engines_invalid") -> None:
        super().__init__(message, code)


class PluginConflictError(PluginError):
    def __init__(self, message: str, code: str = "plugin_action_conflict") -> None:
        super().__init__(message, code)


def harness_version() -> str:
    """Текущая версия ядра без импорта на этапе загрузки модуля."""
    from . import __version__

    return str(__version__)


@dataclass(frozen=True)
class PluginManifest:
    """Манифест расширения (S133-06). Неизвестные поля — ошибка, а не игнор."""

    id: str
    name: str
    version: str
    kind: str = "plugin"
    engines: str = ""
    capabilities: tuple[str, ...] = ()
    builtin: bool = False
    disable_allowed: bool = True
    exempt: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or PLUGIN_ID_RE.fullmatch(self.id) is None:
            raise PluginManifestError(f"id плагина должен быть слагом [a-z0-9._-]: {self.id!r}")
        if not isinstance(self.name, str) or not self.name.strip() or len(self.name) > 200 or "\x00" in self.name:
            raise PluginManifestError("name плагина — непустая строка до 200 символов")
        if not isinstance(self.version, str) or PLUGIN_VERSION_RE.fullmatch(self.version) is None:
            raise PluginManifestError(f"version должна быть X.Y.Z: {self.version!r}")
        if not isinstance(self.kind, str) or self.kind not in PLUGIN_KINDS:
            raise PluginManifestError(f"kind плагина должен быть одним из {', '.join(sorted(PLUGIN_KINDS))}")
        if not isinstance(self.engines, str):
            raise PluginManifestError("engines должен быть строкой")
        if type(self.builtin) is not bool or type(self.disable_allowed) is not bool:
            raise PluginManifestError("builtin/disable_allowed должны быть true или false")
        if self.builtin != (not self.disable_allowed):
            raise PluginManifestError(
                "встроенный плагин обязан иметь disable_allowed=false, а disable_allowed=false — только встроенный"
            )
        object.__setattr__(self, "capabilities", _string_tuple(self.capabilities, "capabilities", 64))
        object.__setattr__(self, "exempt", _exempt_tuple(self.exempt))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PluginManifest:
        if not isinstance(data, Mapping):
            raise PluginManifestError("манифест должен быть объектом")
        unknown = sorted(set(data) - MANIFEST_KEYS)
        if unknown:
            raise PluginManifestError(f"неизвестные ключи манифеста: {', '.join(unknown)}")
        for key in ("id", "name", "version"):
            if key not in data:
                raise PluginManifestError(f"в манифесте нет обязательного поля {key}")
        return cls(
            id=data["id"],
            name=data["name"],
            version=data["version"],
            kind=data.get("kind", "plugin"),
            engines=data.get("engines", ""),
            capabilities=_as_tuple(data.get("capabilities", ())),
            builtin=data.get("builtin", False),
            disable_allowed=data.get("disable_allowed", True),
            exempt=_as_tuple(data.get("exempt", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        """Стабильная схема; from_dict(to_dict()) возвращает равный манифест."""
        return {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "kind": self.kind,
            "engines": self.engines,
            "capabilities": list(self.capabilities),
            "builtin": self.builtin,
            "disable_allowed": self.disable_allowed,
            "exempt": list(self.exempt),
        }


def _as_tuple(value: Any) -> tuple[Any, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(value)
    raise PluginManifestError("ожидался список")


def _string_tuple(value: Any, field_name: str, max_len: int) -> tuple[str, ...]:
    items = _as_tuple(value)
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip() or len(item) > max_len or "\x00" in item:
            raise PluginManifestError(f"{field_name}: ожидались непустые строки до {max_len} символов")
        if item in cleaned:
            raise PluginManifestError(f"{field_name}: повторяется значение {item!r}")
        cleaned.append(item)
    return tuple(cleaned)


def _exempt_tuple(value: Any) -> tuple[str, ...]:
    items = _as_tuple(value)
    cleaned: list[str] = []
    for item in items:
        if not isinstance(item, str) or PLUGIN_VERSION_RE.fullmatch(item) is None:
            raise PluginManifestError(f"exempt: ожидалась точная версия X.Y.Z, получено {item!r}")
        if item in cleaned:
            raise PluginManifestError(f"exempt: повторяется версия {item!r}")
        cleaned.append(item)
    return tuple(cleaned)


def builtin_manifests(version: str | None = None) -> tuple[PluginManifest, ...]:
    """Встроенные политика и redaction: всегда включены, отключить нельзя."""
    current = version or harness_version()
    return (
        PluginManifest(
            id=BUILTIN_POLICY_ID, name="builtin policy", version=current,
            kind="plugin", engines="*", builtin=True, disable_allowed=False,
        ),
        PluginManifest(
            id=BUILTIN_REDACTION_ID, name="builtin redaction", version=current,
            kind="plugin", engines="*", builtin=True, disable_allowed=False,
        ),
    )


def ensure_disable_allowed(manifest: PluginManifest) -> None:
    """Отключение защищённого плагина — `plugin_protected` (store не пишется)."""
    if manifest.builtin or not manifest.disable_allowed:
        raise PluginError(f"плагин {manifest.id} защищён от отключения", code="plugin_protected")


def resolve_enabled(manifests: Iterable[PluginManifest], patterns: Sequence[str]) -> dict[str, bool]:
    """Включённость по списку паттернов: последний совпавший побеждает, builtins всегда True.

    Паттерн — id или glob (`*`, `?`); ведущий `-` выключает. По умолчанию всё
    включено: старые MCP/commands/skills не требуют явного enable.
    """
    rules = tuple(_parse_patterns(patterns))
    result: dict[str, bool] = {}
    for manifest in manifests:
        if manifest.builtin:
            result[manifest.id] = True
            continue
        enabled = True
        for disable, pattern in rules:
            if fnmatch.fnmatchcase(manifest.id, pattern):
                enabled = not disable
        result[manifest.id] = enabled
    return result


def _parse_patterns(patterns: Sequence[str]) -> Iterable[tuple[bool, str]]:
    if isinstance(patterns, str):
        raise PluginManifestError("patterns должен быть списком, не строкой", code="plugin_pattern_invalid")
    for raw in patterns:
        if not isinstance(raw, str) or not raw.strip():
            raise PluginManifestError("пустой паттерн включения", code="plugin_pattern_invalid")
        text = raw.strip()
        disable = text.startswith("-")
        pattern = text[1:].strip() if disable else text
        if not pattern:
            raise PluginManifestError("паттерн '-' без значения", code="plugin_pattern_invalid")
        yield disable, pattern


def _parse_version(text: str) -> tuple[int, int, int]:
    if not isinstance(text, str) or PLUGIN_VERSION_RE.fullmatch(text) is None:
        raise PluginEnginesError(f"версия должна быть X.Y.Z: {text!r}")
    major, minor, patch = (int(part) for part in text.split("."))
    return major, minor, patch


@dataclass(frozen=True)
class EnginesSpec:
    """Спецификатор совместимости: `*`, `>=`, `>`, `<=`, `<`, `=`, `==`, `!=` (AND)."""

    raw: str
    constraints: tuple[tuple[str, tuple[int, int, int]], ...] = ()

    @classmethod
    def parse(cls, text: str) -> EnginesSpec:
        if not isinstance(text, str):
            raise PluginEnginesError("engines должен быть строкой")
        raw = text.strip()
        if not raw:
            raise PluginEnginesError("пустой engines: нужен '*', оператор или диапазон")
        normalized = _ENGINE_OPERATOR_GAP_RE.sub(r"\1", raw)
        if normalized.startswith(",") or normalized.endswith(",") or re.search(r",\s*,", normalized):
            raise PluginEnginesError("пустое условие между запятыми")
        parts = [part for part in re.split(r"[,\s]+", normalized) if part]
        constraints: list[tuple[str, tuple[int, int, int]]] = []
        for part in parts:
            match = _ENGINE_TOKEN_RE.fullmatch(part)
            if match is None:
                raise PluginEnginesError(f"неизвестный синтаксис engines: {part!r}")
            operator, version = match.group(1), match.group(2)
            if operator == "*":
                if len(parts) != 1 or version is not None:
                    raise PluginEnginesError("'*' нельзя сочетать с другими условиями")
                return cls(raw=raw, constraints=())
            constraints.append((operator, _parse_version(version)))
        if not constraints:
            raise PluginEnginesError("engines не содержит условий")
        return cls(raw=raw, constraints=tuple(constraints))

    def matches(self, version: str) -> bool:
        current = _parse_version(version)
        return all(_compare_versions(current, operator, required) for operator, required in self.constraints)

    def __str__(self) -> str:
        return self.raw


def _compare_versions(current: tuple[int, int, int], operator: str, required: tuple[int, int, int]) -> bool:
    if operator == ">=":
        return current >= required
    if operator == ">":
        return current > required
    if operator == "<=":
        return current <= required
    if operator == "<":
        return current < required
    if operator in ("=", "=="):
        return current == required
    if operator == "!=":
        return current != required
    return False


@dataclass(frozen=True)
class EnginesCheck:
    """Результат проверки совместимости; `event` — имя события для журнала/CLI."""

    ok: bool
    event: str | None
    current: str
    required: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "event": self.event,
            "current": self.current,
            "required": self.required,
            "detail": self.detail,
        }


def check_engines(
    manifest: PluginManifest,
    current: str | None = None,
    *,
    emit: Callable[[dict[str, Any]], None] | None = None,
) -> EnginesCheck:
    """Проверить совместимость манифеста с версией ядра.

    Пустой `engines` допустим только у legacy-набора (трактуется как `*`);
    для kind="package" это ошибка. Точное исключение `exempt` возвращает
    `plugin_engines_exempt`, а не молчаливый обход.
    """
    version = current or harness_version()
    required = manifest.engines.strip()
    if not required:
        if manifest.kind == "package":
            result = EnginesCheck(
                False, "plugin_engines_invalid", version, required,
                "engines обязателен для манифеста пакета",
            )
        else:
            result = EnginesCheck(True, None, version, "*", "legacy-набор без engines трактуется как '*'")
    else:
        try:
            spec = EnginesSpec.parse(required)
        except PluginEnginesError as exc:
            result = EnginesCheck(False, "plugin_engines_invalid", version, required, str(exc))
        else:
            if version in manifest.exempt:
                result = EnginesCheck(
                    True, "plugin_engines_exempt", version, required,
                    f"версия {version} разрешена точным исключением",
                )
            elif not _valid_version(version):
                result = EnginesCheck(
                    False, "plugin_engines_invalid", version, required,
                    f"текущая версия не X.Y.Z: {version!r}",
                )
            elif spec.matches(version):
                result = EnginesCheck(True, None, version, required)
            else:
                result = EnginesCheck(
                    False, "plugin_engines_incompatible", version, required,
                    f"нужен {required}, текущая версия {version}",
                )
    if emit is not None and result.event is not None:
        _safe_emit(emit, {
            "event": result.event, "plugin": manifest.id,
            "current": result.current if _valid_version(result.current) else "",
            "required": result.required if result.event != "plugin_engines_invalid" else "",
        })
    return result


def _valid_version(text: str) -> bool:
    return isinstance(text, str) and PLUGIN_VERSION_RE.fullmatch(text) is not None


def _safe_emit(emit: Callable[[dict[str, Any]], None], event: dict[str, Any]) -> None:
    try:
        emit(dict(event))
    except Exception:  # noqa: BLE001, S110 — сбой журнала не меняет результат проверки
        pass


@dataclass(frozen=True)
class ToolResult:
    """Результат middleware инструмента: наблюдение и признак отказа/сбоя."""

    observation: str
    denied: bool = False
    failed: bool = False
    plugin: str | None = None


@dataclass(frozen=True)
class _RegisteredAction:
    owner: str
    spec: ActionSpec


class PluginRegistry:
    """Упорядоченный по id реестр (builtin first) и три точки расширения."""

    def __init__(
        self,
        manifests: Iterable[PluginManifest] = (),
        *,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._manifests: dict[str, PluginManifest] = {}
        self._middleware: dict[str, list[Callable[..., Any]]] = {}
        self._prompt: dict[str, list[Callable[..., Any]]] = {}
        self._actions: dict[str, _RegisteredAction] = {}
        self._events: list[dict[str, Any]] = []
        self._emit = emit
        for manifest in manifests:
            self.add(manifest)

    @classmethod
    def builtin(cls, *, emit: Callable[[dict[str, Any]], None] | None = None) -> PluginRegistry:
        """Пустые хуки: защищённые builtin-слоты уже в цепочке, поведение — в ядре."""
        return cls(builtin_manifests(), emit=emit)

    # --- манифесты ---
    def add(self, manifest: PluginManifest) -> None:
        if not isinstance(manifest, PluginManifest):
            raise PluginManifestError("ожидался PluginManifest")
        if manifest.id in self._manifests:
            raise PluginManifestError(f"дубликат id плагина: {manifest.id}", code="plugin_duplicate_id")
        self._manifests[manifest.id] = manifest

    def get(self, plugin_id: str) -> PluginManifest | None:
        return self._manifests.get(plugin_id)

    @property
    def manifests(self) -> tuple[PluginManifest, ...]:
        return tuple(sorted(self._manifests.values(), key=self._order_key))

    def __iter__(self):
        return iter(self.manifests)

    def __len__(self) -> int:
        return len(self._manifests)

    def __contains__(self, plugin_id: object) -> bool:
        return plugin_id in self._manifests

    @staticmethod
    def _order_key(manifest: PluginManifest) -> tuple[int, str]:
        return (0 if manifest.builtin else 1, manifest.id)

    def _chain(self, table: Mapping[str, list[Callable[..., Any]]]) -> list[tuple[str, Callable[..., Any]]]:
        ordered = sorted(
            (plugin_id for plugin_id in table if plugin_id in self._manifests),
            key=lambda plugin_id: self._order_key(self._manifests[plugin_id]),
        )
        return [(plugin_id, fn) for plugin_id in ordered for fn in table[plugin_id]]

    def _require(self, plugin_id: str) -> PluginManifest:
        manifest = self._manifests.get(plugin_id)
        if manifest is None:
            raise PluginManifestError(f"неизвестный плагин: {plugin_id}", code="plugin_unknown")
        return manifest

    # --- регистрация точек расширения ---
    def add_tool_middleware(self, plugin_id: str, fn: Callable[..., Any]) -> None:
        """fn(name, args, call_next) -> ToolResult: может изменить args, запретить или вызвать дальше."""
        self._require(plugin_id)
        if not callable(fn):
            raise PluginManifestError("middleware должен быть вызываемым")
        self._middleware.setdefault(plugin_id, []).append(fn)

    def add_prompt_transform(self, plugin_id: str, fn: Callable[..., Any]) -> None:
        """fn(prompt, context) -> str; порядок — по id, builtin first."""
        self._require(plugin_id)
        if not callable(fn):
            raise PluginManifestError("трансформация промпта должна быть вызываемой")
        self._prompt.setdefault(plugin_id, []).append(fn)

    def add_actions(self, plugin_id: str, specs: Mapping[str, ActionSpec]) -> None:
        """Зарегистрировать action-спеки плагина; конфликт имени — ошибка."""
        self._require(plugin_id)
        if not isinstance(specs, Mapping):
            raise PluginConflictError("actions плагина должны быть отображением имя -> ActionSpec")
        pending: dict[str, _RegisteredAction] = {}
        for name, spec in specs.items():
            if not isinstance(name, str) or not name.strip():
                raise PluginConflictError("имя действия плагина — непустая строка")
            if not isinstance(spec, ActionSpec):
                raise PluginConflictError(f"spec действия {name!r} должен быть ActionSpec")
            if name in self._actions:
                raise PluginConflictError(f"действие {name} уже зарегистрировано плагином {self._actions[name].owner}")
            if name in pending:
                raise PluginConflictError(f"действие {name} повторяется в одном плагине")
            pending[name] = _RegisteredAction(owner=plugin_id, spec=spec)
        self._actions.update(pending)

    def action_specs(self) -> dict[str, ActionSpec]:
        return {name: entry.spec for name, entry in self._actions.items()}

    @property
    def has_tool_middleware(self) -> bool:
        """Есть ли активные middleware: без них порт работает как раньше."""
        return any(self._middleware.values())

    def register_actions(self, catalog: MutableMapping[str, ActionSpec]) -> None:
        """Добавить action-спеки в каталог действий; перекрытие существующего имени — ошибка."""
        if not isinstance(catalog, MutableMapping):
            raise PluginConflictError("каталог действий должен быть изменяемым отображением")
        conflicts = sorted(name for name in self._actions if name in catalog)
        if conflicts:
            raise PluginConflictError(f"перекрытие существующих действий: {', '.join(conflicts)}")
        for name in sorted(self._actions):
            catalog[name] = self._actions[name].spec

    # --- события ---
    def _record(self, event: dict[str, Any]) -> None:
        self._events.append(dict(event))
        if len(self._events) > MAX_EVENT_LOG:
            del self._events[: len(self._events) - MAX_EVENT_LOG]
        if self._emit is not None:
            _safe_emit(self._emit, event)

    def events(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(event) for event in self._events)

    # --- точка 1: вокруг вызова инструмента ---
    def wrap_tool_call(
        self,
        name: str,
        args: Mapping[str, Any],
        call_next: Callable[[str, dict[str, Any]], str | ToolResult],
    ) -> ToolResult:
        """Dispatch once, only after every middleware has returned successfully."""
        if not callable(call_next):
            raise PluginError("call_next должен быть вызываемым", code="plugin_invalid")
        prepared = self.prepare_tool_call(name, args)
        if isinstance(prepared, ToolResult):
            return prepared
        # Tool errors belong to the caller, not to the plugin error channel.
        return _as_tool_result(call_next(name, prepared))

    def prepare_tool_call(self, name: str, args: Mapping[str, Any]) -> dict[str, Any] | ToolResult:
        """Propose arguments, never side effects. The host must authorize the final action.

        Middleware can deny, or return the receipt from nxt(name, args). A receipt
        records an intent only: a late exception or second invocation cancels it.
        No callback gets the port, its result, or a reference to the original input.
        """
        if not isinstance(name, str) or not name:
            raise PluginError("пустое имя инструмента", code="plugin_invalid")
        current = dict(args)
        for plugin_id, fn in self._chain(self._middleware):
            try:
                outcome = _proposal(fn, name, current)
            except Exception as exc:  # noqa: BLE001 — fail closed, no plugin text in diagnostics
                self._record({
                    "event": "plugin_error", "plugin": plugin_id, "tool": name,
                    "error": type(exc).__name__,
                })
                return ToolResult(
                    f"Плагин {plugin_id} завершился ошибкой; инструмент не выполнен.",
                    denied=True, failed=True, plugin=plugin_id,
                )
            if isinstance(outcome, ToolResult):
                self._record({"event": "plugin_denied", "plugin": plugin_id, "tool": name})
                return ToolResult(outcome.observation, denied=True, failed=outcome.failed, plugin=plugin_id)
            current = outcome
        return current

    # --- точка 2: трансформация системного промпта ---
    def transform_prompt(self, prompt: str, context: Mapping[str, Any] | None = None) -> str:
        """Детерминированная цепочка трансформаций; пустой результат игнорируется."""
        if not isinstance(prompt, str):
            raise PluginError("промпт должен быть строкой", code="plugin_invalid")
        ctx = dict(context or {})
        current = prompt
        for plugin_id, fn in self._chain(self._prompt):
            try:
                candidate = fn(redact(current), _plugin_view(ctx))
            except Exception as exc:  # noqa: BLE001 — сбой плагина не сбрасывает промпт
                self._record({
                    "event": "plugin_error", "plugin": plugin_id,
                    "tool": "prompt", "error": type(exc).__name__,
                })
                continue
            if not isinstance(candidate, str):
                self._record({
                    "event": "plugin_error", "plugin": plugin_id,
                    "tool": "prompt", "error": "TypeError",
                })
                continue
            if not candidate.strip():
                self._record({"event": "plugin_prompt_empty", "plugin": plugin_id})
                continue
            if len(candidate) > MAX_PROMPT_CHARS:
                self._record({
                    "event": "plugin_prompt_truncated", "plugin": plugin_id,
                    "original_chars": len(candidate),
                })
                candidate = candidate[:MAX_PROMPT_CHARS]
            current = candidate
        return current


def _plugin_view(value: Any) -> Any:
    """A detached, redacted view of JSON data; credentials are never extension input."""
    if isinstance(value, dict):
        return {
            redact(key): "[redacted]" if key.casefold() in _PRIVATE_FIELDS else _plugin_view(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_plugin_view(item) for item in value]
    if isinstance(value, str):
        return redact(value)
    if value is None or type(value) in (bool, int, float):
        return value
    raise TypeError("ожидалось значение JSON")


def _proposal(fn: Callable[..., Any], name: str, params: dict[str, Any]) -> dict[str, Any] | ToolResult:
    view = _plugin_view(params)
    receipt = ToolResult("")
    proposal = None
    calls = 0

    def nxt(next_name: str, next_args: Mapping[str, Any]) -> ToolResult:
        nonlocal proposal, calls
        calls += 1
        if calls != 1 or next_name != name or not isinstance(next_args, Mapping):
            raise ValueError("invalid plugin continuation")
        proposal = deepcopy(dict(next_args))
        return receipt

    outcome = _as_tool_result(fn(name, deepcopy(view), nxt))
    if calls > 1:
        raise ValueError("repeated plugin continuation")
    if outcome is not receipt:
        return ToolResult(redact(outcome.observation), denied=True, failed=outcome.failed)
    if proposal is None:
        raise ValueError("missing plugin continuation")
    if proposal == view:
        return params
    # A redaction placeholder is not a value to write back, nor may an
    # extension move protected data between fields or introduce a secret.
    if view != params or _plugin_view(proposal) != proposal:
        raise ValueError("protected plugin input")
    return proposal


def _as_tool_result(value: str | ToolResult | Any) -> ToolResult:
    if isinstance(value, ToolResult):
        return value
    if isinstance(value, str):
        return ToolResult(value)
    raise TypeError("ожидался ToolResult или строка")


__all__ = [
    "BUILTIN_POLICY_ID",
    "BUILTIN_REDACTION_ID",
    "MAX_PROMPT_CHARS",
    "PLUGIN_KINDS",
    "EnginesCheck",
    "EnginesSpec",
    "PluginConflictError",
    "PluginEnginesError",
    "PluginError",
    "PluginManifest",
    "PluginManifestError",
    "PluginRegistry",
    "ToolResult",
    "builtin_manifests",
    "check_engines",
    "ensure_disable_allowed",
    "harness_version",
    "resolve_enabled",
]
