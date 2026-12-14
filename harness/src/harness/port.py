"""Порт инструментов: всё, что агент делает во внешнем мире. Цикл говорит только с портом.

Каждое действие таблицы с `handler == "port"` — метод `ToolPort` с тем же именем и
ключевыми параметрами из `ActionSpec`. Обёртки (`JournalingPort`, `RolePort`) обязаны
реализовать каждый метод — это проверяет `tests/test_port_surface.py` (T-15/T-38)."""

from __future__ import annotations

import abc
from collections.abc import Callable
from typing import Any

from harness.actions import Action
from .actions import LOCAL_ACTION_OPTIONS

# Длина текста ошибки инструмента в журнале шагов; полный текст — в наблюдении (transcript.jsonl).
ERROR_JOURNAL_CHARS = 200


class ToolError(RuntimeError):
    """Инструмент не смог выполнить действие; цикл превращает это в наблюдение агенту."""


class ToolPort(abc.ABC):
    """Интерфейс инструментов. Все методы возвращают текст наблюдения."""

    @abc.abstractmethod
    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str: ...

    @abc.abstractmethod
    def write(self, path: str, content: str) -> str: ...

    @abc.abstractmethod
    def search_files(self, pattern: str, path: str = ".") -> str: ...

    def grep(self, pattern: str, path: str = ".") -> str:
        raise ToolError("поиск по содержимому недоступен для этого порта")

    def search_text(self, pattern: str, path: str = ".") -> str:
        return self.grep(pattern, path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        raise ToolError("карта кода недоступна для этого порта")

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        raise ToolError("edit недоступен для этого порта")

    @abc.abstractmethod
    def browser_open(self, url: str) -> str: ...

    @abc.abstractmethod
    def browser_click(self, selector: str, label: str = "") -> str: ...

    @abc.abstractmethod
    def browser_type(self, selector: str, text: str) -> str: ...

    @abc.abstractmethod
    def browser_screenshot(self) -> str: ...

    @abc.abstractmethod
    def web_search(self, query: str, limit: int = 5) -> str: ...

    @abc.abstractmethod
    def web_fetch(self, url: str) -> str: ...

    @abc.abstractmethod
    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str: ...

    @abc.abstractmethod
    def wait_children(self, child_id: str | None = None) -> str: ...


def call(port: ToolPort, action: Action) -> str:
    """Исполнить действие через одноимённый метод порта."""
    if LOCAL_ACTION_OPTIONS.get(action.type, frozenset()).intersection(action.params):
        raise ToolError("local action options require the foreground loop dispatch")
    return getattr(port, action.type)(**action.params)


class JournalingPort(ToolPort):
    """Обёртка: делегирует каждый вызов внутреннему порту и пишет событие в журнал.

    В журнал уходит только тип действия и краткий итог — не тела файлов и страниц."""

    def __init__(self, inner: ToolPort, sink: Callable[[dict[str, Any]], None]) -> None:
        self._inner, self._sink = inner, sink

    def _run(self, name: str, **kwargs: Any) -> str:
        try:
            result = getattr(self._inner, name)(**kwargs)
        except ToolError as exc:
            # S132-13: усечение ошибки в журнале — явное (`truncated`), а не молчаливое;
            # полный текст остаётся в наблюдении шага (transcript.jsonl).
            message = str(exc)
            cut = message[:ERROR_JOURNAL_CHARS]
            self._sink({"tool": name, "ok": False, "error": cut,
                        **({"truncated": True, "full_text": "transcript.jsonl"} if len(message) > len(cut) else {})})
            raise
        self._sink({"tool": name, "ok": True, "chars": len(result)})
        return result

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        if start_line is not None or end_line is not None:
            return self._run("read", path=path, offset=offset, limit=limit, start_line=start_line, end_line=end_line)
        return self._run("read", path=path, offset=offset, limit=limit)

    def write(self, path: str, content: str) -> str:
        return self._run("write", path=path, content=content)

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._run("search_files", pattern=pattern, path=path)

    def grep(self, pattern: str, path: str = ".") -> str:
        return self._run("grep", pattern=pattern, path=path)

    def search_text(self, pattern: str, path: str = ".") -> str:
        return self._run("search_text", pattern=pattern, path=path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        return self._run("code_map", query=query, path=path, top=top)

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        kwargs: dict[str, Any] = {"path": path}
        if search:
            kwargs["search"] = search
        if replace:
            kwargs["replace"] = replace
        if blocks is not None:
            kwargs["blocks"] = blocks
        return self._run("edit", **kwargs)

    def browser_open(self, url: str) -> str:
        return self._run("browser_open", url=url)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._run("browser_click", selector=selector, label=label)

    def browser_type(self, selector: str, text: str) -> str:
        return self._run("browser_type", selector=selector, text=text)

    def browser_screenshot(self) -> str:
        return self._run("browser_screenshot")

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._run("web_search", query=query, limit=limit)

    def web_fetch(self, url: str) -> str:
        return self._run("web_fetch", url=url)

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        kwargs: dict[str, Any] = {"role": role, "goal": goal}
        if limits is not None:
            kwargs["limits"] = limits
        if model is not None:
            kwargs["model"] = model
        if worktree:
            kwargs["worktree"] = True
        if background:
            kwargs["background"] = True
        if task_id is not None:
            kwargs["task_id"] = task_id
        if target != "local":
            kwargs["target"] = target
        if isolation != "shared":
            kwargs["isolation"] = isolation
        if brief is not None:
            kwargs["brief"] = brief
        if isolation_note is not None:
            kwargs["isolation_note"] = isolation_note
        if parent_conversation_id is not None:
            kwargs["parent_conversation_id"] = parent_conversation_id
        return self._run("spawn", **kwargs)

    def wait_children(self, child_id: str | None = None) -> str:
        return self._run("wait_children", **({"child_id": child_id} if child_id is not None else {}))


__all__ = ["JournalingPort", "ToolError", "ToolPort", "call"]
