"""Positive launcher integration with the real scratch CLI and a recorded bwrap stub.

The bwrap stub models bind visibility for the inner readiness helper; no real
mounts, model calls, registry services, or host-agent processes are touched.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import signal
import socketserver
import sqlite3
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PYTHON = str(ROOT / "backend" / ".venv" / "bin" / "python")
REGISTRY = {"version": 1, "default": "zb/sonnet-5.5", "providers": {
    "zb": {"npm": "@ai-sdk/openai-compatible", "name": "test", "baseURL": "http://127.0.0.1:1/v1",
           "apiKey": "synthetic", "models": {"sonnet-5.5": {"name": "test"}}}}}


def executable(path, content):
    path.write_text(content)
    path.chmod(0o700)
    return path


def eventually(read, check=lambda value: bool(value)):
    for _ in range(100):
        try:
            result = read()
            if check(result):
                return result
        except (OSError, ValueError):
            pass
        time.sleep(0.03)
    raise AssertionError("expected launcher observation did not arrive")


@pytest.fixture
def flow():
    # Production disk checks stay enabled. /tmp on the developer machine is tmpfs.
    with tempfile.TemporaryDirectory(prefix="scratch-launch-test-", dir=ROOT) as temporary:
        root = Path(temporary)
        base = root / "base"
        base.mkdir()
        subprocess.run(["git", "init", "-q", str(base)], check=True)
        (base / ".git/info/exclude").write_text("# existing local excludes\nkeep-local\n")
        (base / "README").write_text("base")
        prompt = root / "prompt"
        prompt.write_text("original task with 'quotes' and $shell text")
        registry = root / "models.json"
        registry.write_text(json.dumps(REGISTRY))
        bins = root / "bin"
        bins.mkdir()
        executable(bins / "bwrap", f'''#!{PYTHON}
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["BWRAP_EVENTS"], "a") as stream:
    stream.write(json.dumps(args) + "\\n")
binds = {{}}
i = 0
while args[i] != "--":
    flag = args[i]
    if flag == "--bind":
        binds[args[i+2]] = args[i+1]; i += 3
    elif flag == "--setenv":
        os.environ[args[i+1]] = args[i+2]; i += 3
    elif flag == "--chdir":
        os.chdir(args[i+1]); i += 2
    else:
        i += 1
command = args[i+1:]
# Model successful mount visibility only inside the helper's readiness check.
helper = "import os\\n_original_stat = os.stat\\n_binds = " + repr(binds) + "\\nos.stat = lambda p, *a, **k: _original_stat(_binds.get(str(p), p), *a, **k)\\n"
command[command.index("-c")+1] = helper + command[command.index("-c")+1]
os.execvpe(command[0], command, os.environ)
''')
        executable(bins / "opencode", f'''#!{PYTHON}
import json, os, sys, time
record = {{"pid": os.getpid(), "cwd": os.getcwd(), "argv": sys.argv[1:],
          "home": os.environ["HOME"], "tmp": os.environ["TMPDIR"],
          "cache": os.environ["XDG_CACHE_HOME"]}}
with open(os.environ["OPENCODE_EVENTS"], "a") as stream:
    stream.write(json.dumps(record) + "\\n")
time.sleep(15)
''')
        env = {**os.environ, "PATH": f"{bins}:{os.environ['PATH']}",
               "ROY_BASE": str(base), "ROY_DIRPREFIX": str(root / "roy-"),
               "ROY_PREAMBLE": str(root / "no-preamble"), "ROY_SOCKET": str(root / "no.sock"),
               "ROY_MODELS_FILE": str(registry), "ROY_MODELS_BIN": str(ROOT / "deploy/roy-models"),
               "ROY_SCRATCH_BIN": str(ROOT / "deploy/swarm-scratch"),
               "ROY_BEAT_SEC": "0.1", "ROY_PID_FILE": str(root / "pid"),
               "OPENCODE_EVENTS": str(root / "opencode-events"), "BWRAP_EVENTS": str(root / "bwrap-events")}
        yield root, env
        if (root / "opencode-events").exists():
            for line in (root / "opencode-events").read_text().splitlines():
                pid = json.loads(line)["pid"]
                try:
                    # Only exact PIDs issued by our own local fixture target.
                    if os.readlink(f"/proc/{pid}/cwd").startswith(str(root) + "/"):
                        os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except FileNotFoundError:
                    pass
        time.sleep(0.15)


def records(root):
    return [json.loads(line) for line in (root / "opencode-events").read_text().splitlines()]


def assert_scratch(root, workspace, operation):
    argv = json.loads((root / "bwrap-events").read_text().splitlines()[-1])
    assert "--die-with-parent" not in argv  # detached launch survives the invoking shell
    binds = {argv[index+2]: argv[index+1] for index, arg in enumerate(argv) if arg == "--bind"}
    attempt = Path(binds["/tmp"]).parent
    assert attempt.parent == workspace / "scratch"
    assert attempt.name.startswith(operation + "-")
    assert Path(binds["/var/tmp"]) == attempt / "var-tmp"
    assert attempt.stat().st_dev == workspace.stat().st_dev
    assert (attempt / "cache").is_dir()
    record = records(root)[-1]
    assert record["tmp"] == "/tmp"
    assert record["cache"] == "/tmp/.cache"
    assert binds[record["cache"]] == str(attempt / "cache")
    assert record["home"] == str(workspace / ".home")
    assert record["cwd"] == str(workspace)
    assert int((root / "pid").read_text()) == record["pid"]
    assert not list((workspace / ".home").glob(".scratch-ready.*"))
    return attempt


def test_launch_uses_unique_disk_scratch_and_registers_actual_opencode_pid(flow):
    root, env = flow
    registered = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            registered.append((self.path, data))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"agent":{"agent_id":"test-agent"}}')

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"agent":{"status":"running"}}')

        def log_message(self, *args):
            pass

    socket = str(root / "registry.sock")
    with socketserver.UnixStreamServer(socket, Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        attempts = []
        prepared = subprocess.run([str(ROOT / "deploy/swarm-scratch"), "prepare", "--workspace", str(root / "base"),
                                   "--operation", "base-test"], env=env, capture_output=True, text=True, timeout=10)
        assert prepared.returncode == 0, prepared.stderr
        base_scratch = json.loads(prepared.stdout)
        (Path(base_scratch["tmp"]) / "not-product").write_text("old base runtime")
        try:
            for _ in range(2):
                done = subprocess.run(["bash", str(ROOT / "deploy/roy"), "launch", "a", str(root / "prompt")],
                                      env={**env, "ROY_SOCKET": socket}, capture_output=True, text=True, timeout=20)
                assert done.returncode == 0, done.stderr
                workspace = root / "roy-a"
                attempts.append(assert_scratch(root, workspace, "launch"))
                observed = records(root)[-1]
                eventually(lambda: registered, lambda rows, observed=observed: any(
                    path.endswith("/register") and data.get("pid") == observed["pid"] for path, data in rows))
                assert f"pid {observed['pid']} " in done.stdout
                argv = observed["argv"]
                assert argv[argv.index("--variant") + 1] == "high"
                assert argv[-1] == (root / "prompt").read_text()
                os.kill(observed["pid"], signal.SIGTERM)
                time.sleep(0.2)
            assert attempts[0] != attempts[1]
            assert not list((workspace / "scratch").glob("base-test-*"))
            assert (Path(base_scratch["tmp"]) / "not-product").read_text() == "old base runtime"
            exclude = (workspace / ".git/info/exclude").read_text()
            assert exclude == "# existing local excludes\nkeep-local\n/scratch/\n"
            untracked = subprocess.run(["git", "-C", str(workspace), "ls-files", "--others", "--exclude-standard"],
                                       capture_output=True, text=True, check=True).stdout
            assert "scratch/" not in untracked
        finally:
            server.shutdown()
            thread.join(timeout=2)


@pytest.mark.parametrize("action,session", [("restart_continue", True), ("restart_continue", False), ("restart_fresh", True)])
def test_watch_restart_preserves_continue_selection_and_uses_scratch(flow, action, session):
    root, env = flow
    workspace = root / "roy-watchtest"
    workspace.mkdir()
    (workspace / "PROMPT.txt").write_text("original watch task")
    if session:
        db = workspace / ".home/.local/share/opencode/opencode.db"
        db.parent.mkdir(parents=True)
        with sqlite3.connect(db) as connection:
            connection.execute("create table session (id text)")
            connection.execute("insert into session values ('old-session')")
    planner = executable(root / "watch-python", f'''#!{PYTHON}
import os, sys
if len(sys.argv) > 1 and sys.argv[1] == "-m":
    print("roy-watchtest\\t{action}\\ttest-restart")
else:
    os.execv("{PYTHON}", ["{PYTHON}", *sys.argv[1:]])
''')
    done = subprocess.run(["bash", str(ROOT / "deploy/roy-watch")],
                          env={**env, "ROY_WATCH_PYTHON": str(planner), "ROY_WATCH_LOG": str(root / "watch.log")},
                          capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    assert_scratch(root, workspace, "watch")
    argv = records(root)[-1]["argv"]
    assert ("--continue" in argv) is (session and action == "restart_continue")
    assert ("original watch task" in argv[-1]) is not (session and action == "restart_continue")
    assert (workspace / "PROMPT.txt").read_text() == "original watch task"
    assert f"pid {records(root)[-1]['pid']}" in (root / "watch.log").read_text()


def test_fixer_direct_restart_uses_scratch_after_model_config(flow, monkeypatch):
    root, env = flow
    loader = importlib.machinery.SourceFileLoader("scratch_test_fixer", str(ROOT / "deploy/fixer-run"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    fixer = importlib.util.module_from_spec(spec)
    loader.exec_module(fixer)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(fixer, "MODELS_BIN", str(ROOT / "deploy/roy-models"))
    monkeypatch.setattr(fixer, "PREAMBLE", str(root / "no-preamble"))
    monkeypatch.setattr(fixer, "LOG", str(root / "fixer.log"))
    workspace = root / "roy-fixer space'quote"
    workspace.mkdir()
    (workspace / "PROMPT.txt").write_text("original fixer task")
    assert fixer.launch(str(workspace), "extra 'quote' $text", model="zb/sonnet-5.5") is True
    assert_scratch(root, workspace, "fixer")
    assert records(root)[-1]["argv"][-1] == "original fixer task\n\nextra 'quote' $text"
    assert json.loads((workspace / "opencode.json").read_text())["provider"]["zb"]
