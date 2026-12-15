"""W045-16: scripts/unwired_guard.py on a synthetic two-package tree."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "unwired_guard.py"


@pytest.fixture(scope="module")
def guard():
    spec = importlib.util.spec_from_file_location("unwired_guard_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(root: Path, rel: str, text: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture()
def tree(tmp_path) -> Path:
    h, r = "harness/src/harness", "harness-remote/src/harness_remote"
    _write(tmp_path, "harness/pyproject.toml", '[project]\nname = "x"\n[project.scripts]\nsqwidix = "sqwidix.cli:main"\n')
    _write(tmp_path, "harness-remote/pyproject.toml",
           '[project]\nname = "y"\n[project.entry-points."sqwidix.cli_plugins"]\nsidecar = "harness_remote.cli_plugins:p"\n')
    _write(tmp_path, f"{h}/__init__.py")
    _write(tmp_path, f"{h}/cli.py",
           "from . import relative_mod\nfrom .pkg import sub\nimport harness.absolute_mod\n"
           "def lazy():\n    from .inside_function import x\n"
           "    import importlib\n    importlib.import_module('harness.by_literal')\n"
           "    importlib.import_module('.relative_literal', __package__)\n"
           "    __import__('sqwidix.via_alias')\n    from sqwidix.remote_only import y\n")
    for name in ("relative_mod", "absolute_mod", "inside_function", "by_literal", "via_alias",
                 "acp", "cron_runner", "orphan", "allowed_orphan"):
        _write(tmp_path, f"{h}/{name}.py")
    _write(tmp_path, f"{h}/relative_literal.py", "from .deep.leaf import z\n")
    _write(tmp_path, f"{h}/deep/__init__.py")
    _write(tmp_path, f"{h}/deep/leaf.py", "from ..absolute_mod import q\n")
    _write(tmp_path, f"{h}/pkg/__init__.py")
    _write(tmp_path, f"{h}/pkg/sub.py")
    _write(tmp_path, f"{h}/pkg/unused.py")
    _write(tmp_path, f"{r}/__init__.py")
    _write(tmp_path, f"{r}/cli_plugins.py", "from .sidecar import run\n")
    _write(tmp_path, f"{r}/sidecar.py")
    _write(tmp_path, f"{r}/web_gateway.py")
    _write(tmp_path, f"{r}/remote_only.py")
    _write(tmp_path, f"{r}/server_x.py")
    allow = {
        "harness.allowed_orphan": {"reason": "kept for a test", "since": "0.1.4.5", "wire_by": None},
        "harness.orphan": {"reason": "kept", "since": "0.1.4.5", "wire_by": "0.1.x"},
        "harness.pkg.unused": {"reason": "kept", "since": "0.1.4.5", "wire_by": None},
        "harness_remote.server_x": {"reason": "backend only", "since": "0.1.4.5", "wire_by": None},
    }
    _write(tmp_path, "scripts/unwired-allowlist.json", json.dumps(allow))
    return tmp_path


def _allow(tree: Path) -> dict:
    return json.loads((tree / "scripts/unwired-allowlist.json").read_text(encoding="utf-8"))


def _save(tree: Path, data: dict) -> None:
    (tree / "scripts/unwired-allowlist.json").write_text(json.dumps(data), encoding="utf-8")


def test_all_import_forms_are_followed(guard, tree, capsys):
    assert guard.main(["--root", str(tree)]) == 0, capsys.readouterr().err
    errors, stats = guard.check(tree, tree / "scripts/unwired-allowlist.json")
    assert errors == []
    assert stats["unreached"] == ["harness.allowed_orphan", "harness.orphan", "harness.pkg.unused",
                                  "harness_remote.server_x"]


def test_unreachable_module_outside_allowlist_fails(guard, tree, capsys):
    data = _allow(tree)
    del data["harness.orphan"]
    _save(tree, data)
    assert guard.main(["--root", str(tree)]) == 1
    err = capsys.readouterr().err
    assert "unwired module: harness.orphan" in err
    assert "harness.allowed_orphan" not in err


def test_stale_entry_for_reachable_module_fails(guard, tree, capsys):
    _write(tree, "harness/src/harness/acp.py", "from . import orphan\n")
    assert guard.main(["--root", str(tree)]) == 1
    assert "stale allowlist entry: harness.orphan — module is reachable now" in capsys.readouterr().err


def test_stale_entry_for_missing_module_fails(guard, tree, capsys):
    (tree / "harness/src/harness/allowed_orphan.py").unlink()
    assert guard.main(["--root", str(tree)]) == 1
    assert "stale allowlist entry: harness.allowed_orphan — module does not exist" in capsys.readouterr().err


@pytest.mark.parametrize("entry", [
    {"reason": "", "since": "0.1.4.5", "wire_by": None},
    {"reason": "x", "since": "0.1.4.5"},
    {"reason": "x", "since": "0.1.4.5", "wire_by": 5},
])
def test_malformed_allowlist_is_a_usage_error(guard, tree, entry, capsys):
    data = _allow(tree)
    data["harness.orphan"] = entry
    _save(tree, data)
    assert guard.main(["--root", str(tree)]) == 2
    assert "unwired-guard: ERROR" in capsys.readouterr().err


def test_entry_points_come_from_both_pyprojects(guard, tree):
    roots = guard.entry_points(tree)
    assert roots == ["sqwidix.cli", "harness_remote.cli_plugins"]


def test_repository_guard_is_green():
    """The committed allowlist matches the real tree (same check as the docs-and-guards job)."""
    result = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
