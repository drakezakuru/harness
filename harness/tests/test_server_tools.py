"""Server adapter and loop-factory contract tests with synthetic work trees."""
from pathlib import Path

import pytest
from conftest import FakeModel, act
from dontdo.guards.harness_tools import WorkspaceTools
from sqwidix.children import ROLES
from sqwidix.loop import Deps, _build
from sqwidix.port import ToolError, ToolPort
from sqwidix.server_tools import ServerToolPort
from sqwidix.session import Session
from sqwidix.tools import LocalPort


def test_port_covers_actual_tool_surface(tmp_path):
    with WorkspaceTools(tmp_path) as workspace:
        port = ServerToolPort(workspace)
        assert isinstance(port, ToolPort)
        for method in ToolPort.__abstractmethods__:
            assert callable(getattr(port, method))


def test_normal_read_write_search_unicode_and_modes(tmp_path):
    with WorkspaceTools(tmp_path) as workspace:
        port = ServerToolPort(workspace, allow_write=True)
        assert "6" in port.write("nested/a.py", "привет")
        assert port.read("nested/a.py", 1, 3) == "рив"
        assert port.search_files("*.py") == "nested/a.py"
        assert port.search_files("nested/*.py") == "nested/a.py"
        assert port.search_files("**/*.py") == "nested/a.py"
        assert port.search_files("*.py", "nested") == "a.py"
        (tmp_path / "nested/a.py").chmod(0o755)
        port.write("nested/a.py", "changed")
        assert (tmp_path / "nested/a.py").stat().st_mode & 0o777 == 0o755
        assert port.search_files("*.none") == "ничего не найдено"
        assert not list(tmp_path.rglob(".harness-write-*"))


@pytest.mark.parametrize("method,args", [
    ("web_fetch", ("http://127.0.0.1",)), ("web_search", ("query",)),
    ("browser_open", ("http://127.0.0.1",)), ("browser_click", ("a",)),
    ("browser_type", ("input", "text")), ("browser_screenshot", ()),
])
def test_unavailable_tools_return_tool_error_without_drivers(tmp_path, method, args):
    with WorkspaceTools(tmp_path) as workspace, pytest.raises(ToolError, match="server_tool_unavailable"):
        getattr(ServerToolPort(workspace), method)(*args)


def test_io_error_does_not_disclose_os_path(tmp_path):
    with WorkspaceTools(tmp_path) as workspace:
        with pytest.raises(ToolError) as exc:
            ServerToolPort(workspace).read("missing")
        assert str(tmp_path) not in str(exc.value)
        assert "missing" not in str(exc.value) or str(exc.value) == "unsafe_or_missing_entry"


def test_default_cli_port_unchanged_and_factory_inherited_by_local_child(cfg):
    root = Path(cfg.workspace.root)
    root.mkdir()
    session = Session(Path(cfg.session.dir), "factory").create()
    outside = root.parent / "synthetic-outside.txt"
    outside.write_text("SYNTHETIC_CHILD_MUST_NOT_OBSERVE")
    model = FakeModel([act("read", path=str(outside)), act("finish", summary="child complete")])
    deps = Deps(model=model, out=lambda _: None, approval_mode="careful")
    assert deps.port_factory is None
    assert isinstance(_build(cfg, deps, session).port._inner, LocalPort)
    with WorkspaceTools(root) as workspace:
        ports = []
        def factory(children):
            port = ServerToolPort(workspace, children)
            ports.append(port)
            return port
        deps.port_factory = factory
        loop = _build(cfg, deps, session)
        report = loop._run_child("root.1", "coder", "child", 1, ROLES["coder"])
        assert report.stop_reason == "finish"
        assert len(model.calls) == 2
        assert "SYNTHETIC_CHILD_MUST_NOT_OBSERVE" not in str(model.calls)
        assert "Ошибка инструмента" in model.calls[1][-1]["content"]
        assert len(ports) == 2
        assert loop.port._inner is ports[0]
        assert all(p._workspace is workspace for p in ports)
