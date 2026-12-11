"""Import-time реестр инструментов с декларативной проверкой доступности `check_fn` (порт идей Hermes).

Позволяет инструментам саморегистрироваться при импорте модуля и динамически
отключаться через `check_fn()` без жёстких статических списков.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_CHECK_FN_TTL_SECONDS = 30.0
_CHECK_FN_GRACE_SECONDS = 60.0


@dataclass(frozen=True)
class ToolEntry:
    name: str
    toolset: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[..., Any] | None = None
    check_fn: Callable[[], bool] | None = None
    requires_env: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_openai_definition(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Потокобезопасный реестр инструментов с кэшированием `check_fn` и grace-окном."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._tools: dict[str, ToolEntry] = {}
        self._generation = 0
        self._check_cache: dict[tuple[str, Callable[[], bool]], tuple[bool, float]] = {}
        self._last_good: dict[Callable[[], bool], float] = {}

    def register(
        self,
        name: str,
        *,
        toolset: str = "core",
        description: str = "",
        parameters: dict[str, Any] | None = None,
        handler: Callable[..., Any] | None = None,
        check_fn: Callable[[], bool] | None = None,
        requires_env: tuple[str, ...] = (),
        override: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> ToolEntry:
        if not name or not name.strip():
            raise ValueError("имя инструмента не может быть пустым")
        schema = parameters if parameters is not None else {"type": "object", "properties": {}}
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ValueError(f"некорректная JSON-схема параметров для {name}")
        entry = ToolEntry(
            name=name.strip(),
            toolset=toolset,
            description=description,
            parameters=schema,
            handler=handler,
            check_fn=check_fn,
            requires_env=tuple(requires_env),
            metadata=dict(metadata or {}),
        )
        with self._lock:
            if entry.name in self._tools and not override:
                raise ValueError(f"инструмент {entry.name!r} уже зарегистрирован")
            self._tools[entry.name] = entry
            self._generation += 1
        return entry

    def _eval_check(self, name: str, fn: Callable[[], bool], scope: str = "default") -> bool:
        now = self._clock()
        cache_key = (scope, fn)
        with self._lock:
            cached = self._check_cache.get(cache_key)
            if cached is not None and (now - cached[1]) < _CHECK_FN_TTL_SECONDS:
                return cached[0]
        try:
            ok = bool(fn())
        except Exception:  # noqa: BLE001
            ok = False

        with self._lock:
            if ok:
                self._last_good[fn] = now
                self._check_cache[cache_key] = (True, now)
                return True
            last_ok = self._last_good.get(fn)
            if last_ok is not None and (now - last_ok) < _CHECK_FN_GRACE_SECONDS:
                # Transient failure grace window: не кэшируем True, чтобы следующий вызов перепроверил.
                return True
            self._check_cache[cache_key] = (False, now)
            return False

    def is_available(self, name: str, *, scope: str = "default") -> bool:
        with self._lock:
            entry = self._tools.get(name)
        if entry is None:
            return False
        if entry.check_fn is None:
            return True
        return self._eval_check(entry.name, entry.check_fn, scope=scope)

    def get_definitions(
        self,
        tool_names: list[str] | tuple[str, ...] | None = None,
        *,
        toolsets: set[str] | frozenset[str] | None = None,
        scope: str = "default",
    ) -> list[dict[str, Any]]:
        with self._lock:
            names = sorted(tool_names) if tool_names is not None else sorted(self._tools)
            entries = [self._tools[n] for n in names if n in self._tools]
        out: list[dict[str, Any]] = []
        for entry in entries:
            if toolsets is not None and entry.toolset not in toolsets:
                continue
            if entry.check_fn is not None and not self._eval_check(entry.name, entry.check_fn, scope=scope):
                continue
            out.append(entry.to_openai_definition())
        return out

    def available_names(self, *, scope: str = "default") -> tuple[str, ...]:
        return tuple(d["function"]["name"] for d in self.get_definitions(scope=scope))

    def clear_cache(self) -> None:
        with self._lock:
            self._check_cache.clear()
            self._last_good.clear()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation


registry = ToolRegistry()


def _has_playwright() -> bool:
    try:
        import playwright  # type: ignore[import-not-found]  # noqa: F401
        return True
    except ImportError:
        return False


def _register_builtin_tools() -> None:
    builtins = (
        ("read", "fs", "Прочитать файл из рабочей области", {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["path"]}, None),
        ("write", "fs", "Записать файл в рабочую область", {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}, None),
        ("search_files", "fs", "Найти файлы по glob-маске", {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}, None),
        ("grep", "fs", "Найти буквальную подстроку в файлах", {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}, None),
        ("search_text", "fs", "Найти буквальную подстроку в файлах", {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}, None),
        ("code_search", "fs", "AST + BM25 поиск символов и функций в проекте", {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}, None),
        ("code_map", "fs", "Ранжированная карта символов и ссылок проекта (PageRank)", {"type": "object", "properties": {"query": {"type": "string"}, "path": {"type": "string"}, "top": {"type": "integer"}}}, None),
        ("edit", "fs", "Правка файла блоками SEARCH/REPLACE", {"type": "object", "properties": {"path": {"type": "string"}, "search": {"type": "string"}, "replace": {"type": "string"}, "blocks": {"type": "array"}}, "required": ["path"]}, None),
        ("browser_open", "browser", "Открыть URL в браузере", {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, _has_playwright),
        ("browser_click", "browser", "Кликнуть по CSS-селектору", {"type": "object", "properties": {"selector": {"type": "string"}}, "required": ["selector"]}, _has_playwright),
        ("browser_type", "browser", "Ввести текст в поле", {"type": "object", "properties": {"selector": {"type": "string"}, "text": {"type": "string"}}, "required": ["selector", "text"]}, _has_playwright),
        ("browser_screenshot", "browser", "Снять скриншот страницы в артефакты", {"type": "object", "properties": {}}, _has_playwright),
        ("web_search", "web", "Поиск в интернете", {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]}, None),
        ("web_fetch", "web", "Скачать страницу по HTTP(S)", {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, None),
        ("spawn", "orchestration", "Запустить дочернего агента", {"type": "object", "properties": {"role": {"type": "string"}, "goal": {"type": "string"}}, "required": ["role", "goal"]}, None),
        ("wait_children", "orchestration", "Дождаться завершения дочерних агентов", {"type": "object", "properties": {}}, None),
    )
    for name, toolset, desc, params, check_fn in builtins:
        if name not in registry._tools:  # noqa: SLF001
            registry.register(name, toolset=toolset, description=desc, parameters=params, check_fn=check_fn)


_register_builtin_tools()
