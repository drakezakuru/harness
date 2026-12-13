"""The CLI as an INSTALLED package, outside the checkout, without PYTHONPATH or user site, against a real TLS socket.

Two layers, both executed (no skip):
* always: a private venv gets a regular (non-editable) copy of the `harness` package in its site-packages; the CLI runs
  from there with `-I`. This is the same layout a wheel install produces and proves nothing is imported from the checkout.
* when HARNESS_INSTALLED_PYTHON points to the trusted package-gate venv (a real built and installed wheel with the
  console script), the same scenario runs against it as well (`package` mode).
The core venv has no backend: `--help` and the server commands need only the standard library.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

import pytest
from sqwidix._env import getenv
from test_cli_server_e2e import TlsOwnerServer
from test_cli_server_wiring import NODE, ROOT, FakeOwnerServer, write_cfg

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl CLI is needed for the loopback TLS certificate")

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "harness"
SQWIDIX_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "sqwidix"
REMOTE_PACKAGE = Path(__file__).resolve().parents[2] / "harness-remote" / "src" / "harness_remote"
CHECKOUT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def copied_install(tmp_path_factory):
    """A private venv with a plain copy of the packages in site-packages (what a non-editable install lays down)."""
    root = tmp_path_factory.mktemp("installed-venv")
    venv.EnvBuilder(with_pip=False, clear=True, symlinks=True).create(root)
    python = root / "bin" / "python"
    site = next((root / "lib").glob("python*/site-packages"))
    shutil.copytree(PACKAGE, site / "harness", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(SQWIDIX_PACKAGE, site / "sqwidix", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REMOTE_PACKAGE, site / "harness_remote", ignore=shutil.ignore_patterns("__pycache__"))
    return python


def interpreters(copied_install):
    found = [("copied", copied_install)]
    wheel = getenv("BACKEND_INSTALLED_PYTHON") or getenv("REMOTE_INSTALLED_PYTHON")
    if wheel:
        found.append(("wheel", Path(wheel).absolute()))
    return found


def run(python, argv, *, cwd, env_extra=None, input_text=None, timeout=60):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")}
    env.update({"PYTHONNOUSERSITE": "1", "HOME": cwd})
    env.update(env_extra or {})
    return subprocess.run([str(python), "-I", "-m", "harness.cli", *argv], cwd=cwd, env=env, text=True, input=input_text,
                          capture_output=True, timeout=timeout)


def test_installed_module_comes_from_the_environment_not_the_checkout(copied_install):
    for _, python in interpreters(copied_install):
        _module_provenance(python)


def _module_provenance(python):
    with tempfile.TemporaryDirectory(prefix="harness-installed-cli-") as cwd:
        assert not Path(cwd).resolve().is_relative_to(CHECKOUT)
        result = subprocess.run([str(python), "-I", "-c",
                                 "import harness.cli, harness.client_session, sys, pathlib;"
                                 "p = pathlib.Path(harness.cli.__file__).resolve(); print(p); print(sys.prefix)"],
                                cwd=cwd, env={"PATH": os.environ.get("PATH", ""), "PYTHONNOUSERSITE": "1"}, text=True,
                                capture_output=True, timeout=60)
        assert result.returncode == 0, result.stderr
        module, prefix = result.stdout.splitlines()
        # The trusted package gate builds its venv under the checkout (.gate-build), so "outside the checkout" is
        # checked as: inside the interpreter's own prefix and not the source tree (harness/src) of the checkout.
        assert Path(module).is_relative_to(Path(prefix).resolve())
        assert not Path(module).is_relative_to(PACKAGE.resolve().parent)


COMMANDS = [(), ("run",), ("chat",), ("doctor",), ("sync",), ("sessions",), ("server",),
            ("sync", "rollback"), ("sync", "download"), ("sessions", "resume"), ("sessions", "fork"),
            ("sessions", "archive"), ("sessions", "unarchive"), ("sessions", "steer"), ("sessions", "cancel"),
            ("sessions", "events"), ("sessions", "status"), ("sessions", "pause"), ("sessions", "unpause")]


def test_help_needs_no_backend(copied_install):
    for name, python in interpreters(copied_install):
        for command in COMMANDS:
            with tempfile.TemporaryDirectory(prefix="harness-installed-help-") as cwd:
                result = run(python, [*command, "--help"], cwd=cwd)
                assert result.returncode == 0 and "usage: sqwidix" in result.stdout, (name, command, result.stderr)
        run_help = run(python, ["run", "--help"], cwd=tempfile.gettempdir()).stdout
        assert "--json" in run_help and "--output-last-message" in run_help and "--offline" in run_help


@pytest.fixture
def tls(tmp_path):
    fake = FakeOwnerServer()
    fake.result_files = {}  # no rsync/ssh in this scenario: the result manifest is empty
    server = TlsOwnerServer(fake, tmp_path)
    yield server
    server.close()


def installed_env(server):
    return {"SSL_CERT_FILE": str(server.cert), "SQWIDIX_OWNER_PASSWORD": "synthetic-owner-password"}


def config(tmp_path, server):
    path, key, hosts = write_cfg(tmp_path)
    Path(path).write_text(Path(path).read_text().replace("https://owner.invalid", server.url))
    return path


def test_installed_cli_server_scenario_json_exit_codes_and_no_secret_leak(copied_install, tls, tmp_path):
    for name, python in interpreters(copied_install):
        tls.fake.state, tls.fake.physical, tls.fake.visible = "running", "running", 2
        scenario(python, tls, tmp_path / name)


def scenario(python, tls, tmp_path):
    tmp_path.mkdir()
    cfg = config(tmp_path, tls)
    env = installed_env(tls)
    cwd = str(tmp_path)
    tls.fake.step = 2
    # run --resume of an existing server task: events -> result -> JSONL; stdout is ONLY machine events
    last = tmp_path / "last.txt"
    res = run(python, ["run", "--resume", ROOT, "--json", "-o", str(last), "--config", cfg], cwd=cwd, env_extra=env)
    assert res.returncode == 0, res.stderr
    events = [json.loads(line) for line in res.stdout.splitlines()]
    assert events[0] == {"type": "thread.started", "thread_id": ROOT} and events[-1]["type"] == "turn.completed"
    assert any(e["type"] == "item.completed" and e["item"]["type"] == "agent_message" for e in events)
    assert last.read_text() == "готово: файлы записаны"
    assert "synthetic-owner-password" not in res.stdout + res.stderr
    # doctor --json: stable checks dictionary, metrics are not model readiness
    res = run(python, ["doctor", "--json", "--config", cfg], cwd=cwd, env_extra=env)
    checks = json.loads(res.stdout)["checks"]
    assert checks["server.auth"]["status"] == "ok" and checks["server.model"]["status"] == "warn"
    # unsupported server operations are a distinct exit code, never emulated
    res = run(python, ["server", "worker", "restart", "--config", cfg], cwd=cwd, env_extra=env)
    assert res.returncode == 4 and "unsupported_by_server" in res.stderr
    # wrong password -> auth exit code
    res = run(python, ["sessions", "list", "--config", cfg], cwd=cwd, env_extra={**env, "SQWIDIX_OWNER_PASSWORD": "wrong"})
    assert res.returncode == 5
    # steer a child by label through the real task tree
    res = run(python, ["sessions", "steer", ROOT, "не трогай README", "--agent", "root.1", "--config", cfg, "--json"],
              cwd=cwd, env_extra=env)
    assert res.returncode == 0, res.stderr
    assert tls.fake.steers[-1]["text"] == "не трогай README"
    # a missing owner section with a server profile never falls back to a local model
    (tmp_path / "bare").mkdir()
    bare, _, _ = write_cfg(tmp_path / "bare", owner=False)
    res = run(python, ["run", "x", "--config", bare], cwd=cwd, env_extra=env)
    assert res.returncode == 2 and "no local fallback" in res.stderr and res.stdout == ""
    assert not [c for c in tls.fake.calls if c[1].endswith("/cancel")]
