"""Server ToolPort adapter; filesystem policy lives in dontdo.guards.harness_tools.

The runtime owns WorkspaceTools lifetime, independently of session/checkpoint IO.
This adapter is deliberately separate from the CLI's LocalPort.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from dontdo.guards.harness_tools import HarnessToolDenied, WorkspaceTools, unavailable

from sqwidix.children import ChildStrategy
from sqwidix.edit_blocks import EditProtocolError, SearchReplaceError, apply_search_replace, format_edit_error, normalize_edit_blocks
from sqwidix.port import ToolError, ToolPort


class ServerToolPort(ToolPort):
    def __init__(self, workspace: WorkspaceTools, children: ChildStrategy | None = None, *, allow_write: bool = False) -> None:
        self._workspace, self._children = workspace, children
        self._allow_write = allow_write

    @staticmethod
    def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except HarnessToolDenied as exc:
            raise ToolError(str(exc)) from None
        except OSError:
            raise ToolError("server_tool_io_failed") from None

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        return self._call(self._workspace.read, path, offset, limit, start_line=start_line, end_line=end_line)

    def grep(self, pattern: str, path: str = ".") -> str:
        from sqwidix.tools import untrusted

        return untrusted("grep", self._call(self._workspace.grep, pattern, path))

    def write(self, path: str, content: str) -> str:
        if not self._allow_write:
            raise ToolError("files.write is not granted")
        self._call(self._workspace.write, path, content)
        from sqwidix.tools import python_syntax_note

        # S136-09: синтаксис `.py` — в наблюдение после записи, запись не блокируется.
        note = python_syntax_note(path, content.encode("utf-8"))
        return f"записано {len(content)} символов в {path}" + (f"\n{note}" if note else "")

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._call(self._workspace.search_files, pattern, path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        # The workspace adapter has no file-content walk; fail closed instead of pretending.
        return self._call(unavailable)

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        if not self._allow_write:
            raise ToolError("files.write is not granted")
        try:
            block_params: dict[str, object] = {"search": search, "replace": replace}
            if blocks is not None:
                block_params["blocks"] = blocks
            block_list = normalize_edit_blocks(block_params)
        except EditProtocolError as exc:
            raise ToolError(str(exc)) from None
        text = self._call(self._workspace.read, path)
        try:
            new_text = apply_search_replace(text, block_list)
        except SearchReplaceError as exc:
            raise ToolError(format_edit_error(exc)) from None
        self._call(self._workspace.write, path, new_text)
        from sqwidix.tools import python_syntax_note

        note = python_syntax_note(path, new_text.encode("utf-8"))
        return (f"edit: применено блоков {len(block_list)} в {path} "
                f"({len(text)} -> {len(new_text)} символов)"
                + (f"\n{note}" if note else ""))

    def browser_open(self, url: str) -> str:
        return self._call(unavailable)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._call(unavailable)

    def browser_type(self, selector: str, text: str) -> str:
        return self._call(unavailable)

    def browser_screenshot(self) -> str:
        return self._call(unavailable)

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._call(unavailable)

    def web_fetch(self, url: str) -> str:
        return self._call(unavailable)

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        if limits is not None:
            raise ToolError("physical_tree_budget_unavailable")
        if target == "cloud":
            raise ToolError("target_unavailable: облачный транспорт не настроен")
        if isolation == "worktree" or brief is not None or isolation_note is not None:
            raise ToolError("worktree_unavailable: изоляция worktree доступна только локально")
        if parent_conversation_id is not None and not str(parent_conversation_id).strip():
            raise ToolError("parent_conversation_id должен быть непустой строкой")
        if self._children is None:
            return self._call(unavailable)
        return self._children.spawn(role, goal, model=model, worktree=worktree,
                                    background=background, task_id=task_id)

    def wait_children(self, child_id: str | None = None) -> str:
        if self._children is None:
            return self._call(unavailable)
        return self._children.wait_child(child_id) if child_id is not None else self._children.wait_children()
