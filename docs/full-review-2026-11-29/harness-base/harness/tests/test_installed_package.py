"""Opt-in checks of preinstalled wheels; pytest itself never installs dependencies.

Set HARNESS_INSTALLED_PYTHON for the core-only venv and
HARNESS_BACKEND_INSTALLED_PYTHON for a venv with snapshot backend/dontdo.
See README for build/install commands. Both must be ordinary, non-editable installs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

import pytest


def _python(variable: str) -> Path:
    value = os.environ.get(variable)
    if not value:
        pytest.skip(f"set {variable} to a prepared wheel-install venv (see harness/README.md)")
    python = Path(value).absolute()
    assert python.is_file(), f"missing installed interpreter: {python}"
    return python


def _run(argv: list[str], cwd: str) -> str:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["PYTHONNOUSERSITE"] = "1"
    result = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, f"{argv!r}\n{result.stdout}\n{result.stderr}"
    return result.stdout


def _check_imports(python: Path, cwd: str, modules: list[str], distributions: list[str]) -> None:
    # -I also excludes cwd/user site; inspect provenance, not just exit status.
    script = f"""
import importlib, importlib.metadata as md, json, os, pathlib, sys
assert 'PYTHONPATH' not in os.environ
assert sys.prefix != sys.base_prefix
prefix = pathlib.Path(sys.prefix).resolve()
for name in {modules!r}:
    module = importlib.import_module(name)
    path = pathlib.Path(module.__file__).resolve()
    assert path.is_relative_to(prefix), (name, str(path))
    print(name, path)
for name in {distributions!r}:
    dist = md.distribution(name)
    direct = json.loads(dist.read_text('direct_url.json'))
    assert not direct.get('dir_info', {{}}).get('editable', False), direct
    assert 'archive_info' in direct and direct['url'].endswith('.whl'), direct
    print(name, dist.version, direct['url'])
"""
    _run([str(python), "-I", "-c", script], cwd)


def test_installed_core_cli_and_modules():
    python = _python("HARNESS_INSTALLED_PYTHON")
    cli = python.parent / "harness"
    assert cli.is_file(), "console entry point was not installed"
    with tempfile.TemporaryDirectory(prefix="harness-installed-") as cwd:
        # This directory is outside the checkout, even when pytest uses --basetemp.
        checkout = Path(__file__).resolve().parents[2]
        assert not Path(cwd).resolve().is_relative_to(checkout)
        _check_imports(python, cwd, [
            "harness.cli", "harness.tui", "harness.tui.chat_repl",
             "harness.sync_preview", "harness.sync_transport",
             "harness.desktop_resources", "harness.execution_policy",
        ], ["harness"])
        output = _run([str(python), "-I", "-c", """
import importlib.util, json
print(json.dumps({n: importlib.util.find_spec(n) is not None
                  for n in ('swarmdeck', 'dontdo', 'sqlalchemy', 'pydantic')}))
"""], cwd)
        assert not any(json.loads(output).values()), "core venv must not borrow backend dependencies"
        commands = [(), ("run",), ("chat",), ("doctor",), ("sync",),
                    ("sessions",), ("server",)]
        commands += [("sync", name) for name in ("preview", "upload", "download", "diff", "apply")]
        commands += [("sessions", name) for name in ("list", "show", "export")]
        commands += [("server", name) for name in ("status", "worker", "check", "clean")]
        commands += [("desktop-resources", name) for name in ("show", "set")]
        commands += [("execution-policy", name) for name in ("show", "models", "set")]
        for command in commands:
            output = _run([str(cli), *command, "--help"], cwd)
            assert "usage: harness" in output and "--help" in output, command


def test_installed_snapshot_worker_imports():
    python = _python("HARNESS_BACKEND_INSTALLED_PYTHON")
    with tempfile.TemporaryDirectory(prefix="harness-workers-installed-") as cwd:
        _check_imports(python, cwd, [
            "harness.offline_worker", "harness.persistent_worker",
            "swarmdeck.services.harness_bindings", "dontdo.guards", "aiosqlite",
        ], ["harness", "swarmdeck", "swarmdeck-dontdo"])
