"""Real CLI and remote shell scripts, with SSH and systemd replaced at the boundary."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from test_self_install import _env

API_STOP_TIMEOUT = 5.0
WORKER_STOP_TIMEOUT = 5.0


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stop_api_server(server: ThreadingHTTPServer, thread: threading.Thread, *, timeout: float = API_STOP_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    stopper = threading.Thread(target=server.shutdown, daemon=True, name="model-endpoint-shutdown")
    stopper.start()
    stopper.join(timeout=max(0.0, deadline - time.monotonic()))
    thread.join(timeout=max(0.0, deadline - time.monotonic()))
    assert not stopper.is_alive(), "model endpoint shutdown blocked"
    assert not thread.is_alive(), "model endpoint thread did not stop"


def _stop_worker_group(worker: subprocess.Popen, *, timeout: float = WORKER_STOP_TIMEOUT) -> int | None:
    """Stop the worker's process group, escalate when needed, and reap its leader."""
    pgid = worker.pid
    if worker.poll() is None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            worker.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
    if worker.poll() is None or _process_group_exists(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if worker.poll() is None:
        try:
            worker.wait(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise AssertionError("worker was not reaped after SIGKILL") from exc
    deadline = time.monotonic() + timeout
    while _process_group_exists(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert worker.poll() is not None, "worker leader was not reaped"
    assert not _process_group_exists(pgid), "worker process group left live descendants"
    return worker.returncode


class ModelEndpoint(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.path in {"/", "/v1/models"}
        self.respond({"data": [{"id": "local"}]})

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/v1/classify":
            self.respond({"results": [{"scores": {"нет": 0}}]})
        else:
            assert self.path == "/v1/chat/completions"
            assert any("smoke test" in row["content"] for row in request["messages"])
            action = json.dumps({"action": "finish", "params": {"summary": "smoke completed"}})
            self.respond({"choices": [{"message": {"content": action}}]})

    def respond(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())


def test_both_modes_through_subprocess(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    remote = tmp_path / "remote"
    target, key, hosts = _env(tmp_path)
    ssh = tools / "ssh"
    ssh.write_text("#!/bin/sh\nwhile [ \"$1\" != 'worker@198.51.100.7' ]; do\n"
                   "  [ \"$#\" -gt 0 ] || exit 99\n  shift\ndone\nshift\nexec sh -c \"$*\"\n")
    systemctl = tools / "systemctl"
    systemctl.write_text("#!/bin/sh\nset -eu\n[ \"$1\" = --user ]\n"
                         "case \"$2\" in\n"
                         " enable) mkdir -p \"$HOME/.config/systemd/user\"; "
                         "ln -s \"$4\" \"$HOME/.config/systemd/user/harness-worker.service\"; touch \"$HOME/active\";;\n"
                         " disable) rm -f \"$HOME/active\";;\n"
                         " is-active) test -f \"$HOME/active\";;\n"
                         " show-environment|daemon-reload) exit 0;;\n"
                         " *) exit 98;;\nesac\n")
    ssh.chmod(0o700)
    systemctl.chmod(0o700)
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{tools}:/usr/bin:/bin",
        "PYTHONPATH": os.pathsep.join([
            str(Path(__file__).resolve().parents[1] / "src"),
            str(Path(__file__).resolve().parents[2] / "harness-remote" / "src"),
        ]),
    }
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("XDG_STATE_HOME", None)

    def cli(*args, rc=0):
        result = subprocess.run([sys.executable, "-m", "sqwidix.cli", *args], env=env, cwd=tmp_path,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == rc, (result.stdout, result.stderr)
        return result.stdout

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint) as server:
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            config = str(tmp_path / "local.toml")
            endpoints = ["--model-url", url + "/v1", "--jev-url", url]
            assert json.loads(cli("init", "--offline", "--config", config, "--json", *endpoints))["status"] == "created"
            doctor = json.loads(cli("doctor", "--offline", "--config", config, "--json"))
            assert doctor["ok"]
            assert doctor["checks"]["model.id"]["status"] == "ok"
            assert "smoke completed" in cli("run", "--offline", "--mode", "ultra", "--config", config, "local smoke test")

            common = ["--host", target.host, "--user", target.user, "--workspace", str(remote),
                      "--fingerprint", target.fingerprint, "--key-file", str(key), "--known-hosts", str(hosts), "--json"]
            assert json.loads(cli("self-install", "plan", *common, *endpoints))["status"] == "preview"
            assert not remote.exists()
            installed = json.loads(cli("self-install", "apply", *common, *endpoints))
            assert installed["status"] == "installed"
            assert (remote / "skills/swarmdeck/SKILL.md").is_file()
            assert json.loads(cli("self-install", "apply", *common, *endpoints))["status"] == "unchanged"
            ref = ["--install-id", installed["install_id"]]
            assert json.loads(cli("self-install", "verify", *common, *ref))["in_sync"]
            launch = remote / "bin/harness-worker"
            worker = subprocess.Popen([str(launch)], env={**env, "PYTHONPATH": ""}, cwd=home,
                                      start_new_session=True)
            pending = remote / "queue/pending"
            output = remote / "queue/finished/smoke.log"
            deadline = time.monotonic() + 10
            try:
                while not pending.is_dir() and time.monotonic() < deadline and worker.poll() is None:
                    time.sleep(0.05)
                (pending / "smoke.tmp").write_text("remote smoke test")
                (pending / "smoke.tmp").rename(pending / "smoke.txt")
                while not output.is_file() and time.monotonic() < deadline and worker.poll() is None:
                    time.sleep(0.05)
                assert "smoke completed" in output.read_text()
            finally:
                _stop_worker_group(worker)
            assert json.loads(cli("self-install", "rollback", *common, *ref))["status"] == "rolled_back"
            assert output.is_file() and not launch.exists()
            assert not json.loads(cli("self-install", "verify", *common, *ref, rc=1))["in_sync"]
        finally:
            _stop_api_server(server, server_thread)


def test_worker_cleanup_terminates_grandchild_group_and_reaps(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    child_code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(60)"
    )
    leader_code = (
        "import pathlib, signal, subprocess, sys, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"child = subprocess.Popen([{sys.executable!r}, '-I', '-c', {child_code!r}]); "
        f"pathlib.Path({str(pidfile)!r}).write_text(str(child.pid), encoding='utf-8'); "
        "time.sleep(60)"
    )
    worker = subprocess.Popen(
        [sys.executable, "-I", "-c", leader_code],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=env, start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if pidfile.is_file() and pidfile.read_text(encoding="utf-8").strip():
                break
            time.sleep(0.02)
        assert pidfile.is_file() and pidfile.read_text(encoding="utf-8").strip(), "fake worker did not spawn its child"
        child_pid = int(pidfile.read_text(encoding="utf-8"))
        started = time.monotonic()
        code = _stop_worker_group(worker, timeout=0.5)
        elapsed = time.monotonic() - started
    finally:
        if worker.poll() is None or _process_group_exists(worker.pid):
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if worker.poll() is None:
            worker.wait(timeout=5.0)
    assert elapsed < 5.0
    assert code == -signal.SIGKILL
    assert worker.poll() is not None
    assert not _process_group_exists(worker.pid)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)
