"""Opt-in checks of preinstalled wheels; pytest itself never installs dependencies.

Set SQWIDIX_INSTALLED_PYTHON for the core-only venv and
SQWIDIX_BACKEND_INSTALLED_PYTHON for a venv with snapshot backend/dontdo.
The legacy HARNESS_ environment names also work.
See README for build/install commands. Both must be ordinary, non-editable installs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile

import pytest
from sqwidix._env import getenv


def _python(suffix: str) -> Path:
    value = getenv(suffix)
    if not value:
        pytest.skip(f"set SQWIDIX_{suffix} to a prepared wheel-install venv (see harness/README.md)")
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
    python = _python("INSTALLED_PYTHON")
    cli, legacy_cli = (python.parent / name for name in ("sqwidix", "harness"))
    assert cli.is_file() and legacy_cli.is_file(), "both console entry points must be installed"
    with tempfile.TemporaryDirectory(prefix="harness-installed-") as cwd:
        # This directory is outside the checkout, even when pytest uses --basetemp.
        checkout = Path(__file__).resolve().parents[2]
        assert not Path(cwd).resolve().is_relative_to(checkout)
        _check_imports(python, cwd, [
            "sqwidix", "sqwidix.cli", "sqwidix.tui", "sqwidix.tui.chat_repl",
            "harness", "harness.cli", "harness.tui", "harness.tui.chat_repl",
            "harness.sync_preview", "harness.sync_transport",
            "harness.desktop_resources", "harness.execution_policy",
        ], ["sqwidix"])
        for first, second in (("sqwidix", "harness"), ("harness", "sqwidix")):
            _run([str(python), "-I", "-c", f"""
import importlib, importlib.metadata as md, importlib.resources, sys
first, second = {first!r}, {second!r}
for suffix in ('', '.config', '.distributed.errors', '.tui.chat_repl', '.cli'):
    left = importlib.import_module(first + suffix)
    right = importlib.import_module(second + suffix)
    assert left is right is sys.modules[first + suffix] is sys.modules[second + suffix]
    assert left.__spec__.name == 'harness' + suffix
assert sys.modules[first].__path__ is sys.modules[second].__path__
try:
    md.distribution('harness')
except md.PackageNotFoundError:
    pass
else:
    raise AssertionError('legacy distribution unexpectedly installed')
entries = {{ep.name: ep for ep in md.distribution('sqwidix').entry_points if ep.group == 'console_scripts'}}
assert entries['sqwidix'].load() is entries['harness'].load() is sys.modules['harness.cli'].main
for name in ('secret_paths.json', 'redaction-rules.json', 'rust_supervisor.rs'):
    assert importlib.resources.files('sqwidix').joinpath(name).is_file(), name
"""], cwd)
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
            assert "usage: sqwidix" in output and "--help" in output, command
            assert _run([str(legacy_cli), *command, "--help"], cwd) == output, command
        for module in ("sqwidix.cli", "harness.cli"):
            assert _run([str(python), "-I", "-m", module, "--help"], cwd) == _run([str(cli), "--help"], cwd)


def test_installed_snapshot_worker_imports():
    python = _python("BACKEND_INSTALLED_PYTHON")
    with tempfile.TemporaryDirectory(prefix="harness-workers-installed-") as cwd:
        assert not Path(cwd).resolve().is_relative_to(Path(__file__).resolve().parents[2])
        _check_imports(python, cwd, [
            "sqwidix.offline_worker", "sqwidix.persistent_worker",
            "harness.offline_worker", "harness.persistent_worker",
            "swarmdeck.services.harness_bindings", "dontdo.guards", "aiosqlite",
        ], ["sqwidix", "swarmdeck", "swarmdeck-dontdo"])
