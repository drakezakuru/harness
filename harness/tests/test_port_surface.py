"""Parity-тест порта (T-15/T-38): интерфейс `ToolPort` сверяется с каждой реализацией и обёрткой.

Класс бага, от которого защищает тест: в swarmdeck обёртка порта не получила новый метод
(`save_key`), прошла все тесты и упала в проде. Здесь так не выйдет: подклассы находятся
автоматически (импорт модулей порта и ядра), метод есть, не абстрактный, сигнатура та же,
каждое действие таблицы отображено на метод порта или обработчик цикла, а обёртки
действительно делегируют каждый вызов внутреннему порту."""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from typing import Any

import pytest

import sqwidix
from sqwidix.actions import ACTIONS, LOOP_ACTIONS, PORT_ACTIONS, validate
from sqwidix.port import JournalingPort, ToolPort, call


def _import_all_modules() -> None:
    # Optional ORM/WIRE workers do not implement ToolPort. Keep the reflection
    # tests (including ServerToolPort) runnable with the core dependencies.
    from pathlib import Path
    pkg_dir = Path(sqwidix.port.__file__).resolve().parent
    worker_modules = {"sqwidix.offline_worker", "sqwidix.persistent_worker"}
    for mod in pkgutil.walk_packages([str(pkg_dir)], "sqwidix."):
        if mod.name not in worker_modules:
            importlib.import_module(mod.name)


def _all_subclasses(base: type) -> list[type]:
    seen: list[type] = []
    stack = list(base.__subclasses__())
    while stack:
        cls = stack.pop()
        if cls not in seen:
            seen.append(cls)
            stack.extend(cls.__subclasses__())
    return seen


def port_methods() -> list[str]:
    return sorted(name for name in vars(ToolPort) if not name.startswith("_"))


def problems(cls: type) -> list[str]:
    """Чем реализация расходится с интерфейсом порта (пусто — расхождений нет)."""
    found: list[str] = []
    for name in port_methods():
        impl = getattr(cls, name, None)
        if impl is None:
            found.append(f"{cls.__name__}: нет метода {name}")
            continue
        if getattr(impl, "__isabstractmethod__", False):
            found.append(f"{cls.__name__}: метод {name} абстрактный")
            continue
        want = inspect.signature(getattr(ToolPort, name))
        have = inspect.signature(impl)
        if [(p.name, p.kind, p.default) for p in want.parameters.values()] != [
            (p.name, p.kind, p.default) for p in have.parameters.values()
        ]:
            found.append(f"{cls.__name__}.{name}: сигнатура {have} вместо {want}")
    return found


# Подставной порт для проверки обёрток и для тестов цикла.
class RecordingPort(ToolPort):
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _rec(self, name: str, **kw: Any) -> str:
        self.calls.append((name, kw))
        return f"ok:{name}"

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        return self._rec("read", path=path, offset=offset, limit=limit)

    def write(self, path: str, content: str) -> str:
        return self._rec("write", path=path, content=content)

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._rec("search_files", pattern=pattern, path=path)

    def grep(self, pattern: str, path: str = ".") -> str:
        return self._rec("grep", pattern=pattern, path=path)

    def search_text(self, pattern: str, path: str = ".") -> str:
        return self._rec("search_text", pattern=pattern, path=path)

    def code_map(self, query: str = "", path: str = ".", top: int = 20) -> str:
        return self._rec("code_map", query=query, path=path, top=top)

    def edit(self, path: str, search: str = "", replace: str = "",
             blocks: list[dict[str, str]] | None = None) -> str:
        return self._rec("edit", path=path, search=search, replace=replace, blocks=blocks)

    def browser_open(self, url: str) -> str:
        return self._rec("browser_open", url=url)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._rec("browser_click", selector=selector, label=label)

    def browser_type(self, selector: str, text: str) -> str:
        return self._rec("browser_type", selector=selector, text=text)

    def browser_screenshot(self) -> str:
        return self._rec("browser_screenshot")

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._rec("web_search", query=query, limit=limit)

    def web_fetch(self, url: str) -> str:
        return self._rec("web_fetch", url=url)

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        return self._rec("spawn", role=role, goal=goal, limits=limits, model=model, worktree=worktree,
                         background=background, task_id=task_id, target=target, isolation=isolation,
                         brief=brief, isolation_note=isolation_note,
                         parent_conversation_id=parent_conversation_id)

    def wait_children(self, child_id: str | None = None) -> str:
        return self._rec("wait_children", child_id=child_id)


SAMPLE_PARAMS: dict[str, dict[str, Any]] = {
    "read": {"path": "a.txt"},
    "write": {"path": "a.txt", "content": "x"},
    "search_files": {"pattern": "*.md"},
    "grep": {"pattern": "needle"},
    "search_text": {"pattern": "needle"},
    "code_map": {"query": "needle"},
    "edit": {"path": "a.txt", "search": "a", "replace": "b"},
    "browser_open": {"url": "https://example.test"},
    "browser_click": {"selector": "#b", "label": "ok"},
    "browser_type": {"selector": "#i", "text": "hi"},
    "browser_screenshot": {},
    "web_search": {"query": "q"},
    "web_fetch": {"url": "https://example.test"},
    "spawn": {"role": "researcher", "goal": "g", "limits": {"seconds": 20}},
    "wait_children": {},
}


def _wrappers() -> list[type]:
    """Обёртки: классы порта, которые принимают внутренний порт."""
    _import_all_modules()
    return [c for c in _all_subclasses(ToolPort) if "inner" in inspect.signature(c.__init__).parameters]


def _make_wrapper(cls: type, inner: ToolPort) -> ToolPort:
    kwargs: dict[str, Any] = {}
    for name, p in inspect.signature(cls.__init__).parameters.items():
        if name == "self" or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        if name == "inner":
            kwargs[name] = inner
        elif p.default is inspect.Parameter.empty:
            kwargs[name] = _default_for(name)
    return cls(**kwargs)


def _default_for(name: str) -> Any:
    if name == "sink":
        return lambda event: None
    pytest.fail(f"тест не знает, чем заполнить параметр обёртки {name!r}: добавьте его в _default_for")


def test_every_subclass_implements_every_method() -> None:
    _import_all_modules()
    subclasses = _all_subclasses(ToolPort)
    assert JournalingPort in subclasses
    broken = [p for cls in subclasses for p in problems(cls)]
    assert not broken, "\n".join(broken)


def test_checker_catches_a_wrapper_missing_a_method() -> None:
    """Страховка самого теста: класс без метода (как JournalingPort без save_key) ловится."""

    class Incomplete:  # намеренно не подкласс — проверяем только детектор
        def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
            return ""

    found = problems(Incomplete)
    assert any("нет метода write" in p for p in found)
    assert any("нет метода wait_children" in p for p in found)


def test_checker_catches_signature_drift() -> None:
    class Drift(RecordingPort):
        def read(self, path: str) -> str:  # type: ignore[override]
            return ""

    assert any("read: сигнатура" in p for p in problems(Drift))


def test_interface_matches_action_table() -> None:
    assert set(port_methods()) == set(PORT_ACTIONS)
    assert set(ACTIONS) == set(PORT_ACTIONS) | set(LOOP_ACTIONS)
    assert not set(PORT_ACTIONS) & set(LOOP_ACTIONS)


def test_shell_is_not_in_the_interface_or_the_table() -> None:
    assert "shell" not in ACTIONS
    assert not hasattr(ToolPort, "shell")


def test_action_params_match_method_signatures() -> None:
    for name in PORT_ACTIONS:
        spec = ACTIONS[name]
        sig = inspect.signature(getattr(ToolPort, name))
        params = {p for p in sig.parameters if p != "self"}
        assert set(spec.required) <= params, name
        assert set(spec.optional) <= params, name
        required_by_sig = {p for p, v in sig.parameters.items() if p != "self" and v.default is inspect.Parameter.empty}
        assert required_by_sig == set(spec.required), name


def test_sample_params_cover_all_port_actions() -> None:
    assert set(SAMPLE_PARAMS) == set(PORT_ACTIONS)


def test_found_wrappers_include_journaling_port() -> None:
    assert JournalingPort in _wrappers()


@pytest.mark.parametrize("action_name", sorted(PORT_ACTIONS))
def test_every_wrapper_delegates_every_action(action_name: str) -> None:
    for cls in _wrappers():
        inner = RecordingPort()
        wrapper = _make_wrapper(cls, inner)
        action = validate(action_name, SAMPLE_PARAMS[action_name])
        result = call(wrapper, action)
        assert result == f"ok:{action_name}", f"{cls.__name__}.{action_name}"
        assert [c[0] for c in inner.calls] == [action_name], f"{cls.__name__}.{action_name}: вызов не дошёл до inner"
        if action_name == "spawn":
            assert inner.calls[0][1]["limits"] == {"seconds": 20}
