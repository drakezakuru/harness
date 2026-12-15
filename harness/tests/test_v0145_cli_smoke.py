"""0.1.4.5 W045-17: CLI smoke of the first five minutes on a scripted mock provider.

Runs the real ``python -m sqwidix.cli`` in subprocesses with a temporary ``HOME``,
a temporary git project and a stdlib OpenAI-compatible mock on 127.0.0.1
(``tests/fixtures/mock_provider.py``). No network, no keys, no real ``~``.

The scenarios repeat ``docs/sqwidix-v0.1.4.5/USAGE-LOG.md`` and assert the
behaviour fixed in Z1-Z3: config discovery (R-01), ``--approval`` hints (R-04),
``denied`` observations and ``denied_in_row`` (R-07), one repeat warning and a stop
on N+1 (R-09), private session files (R-03), summary card changes (R-08),
no invented intake spec (R-02), ``/btw`` text (R-12), ``worker_busy`` (R-10) and a
single ``/status`` line (R-11). A20: the request body has no ``max_tokens``.

Manual run: ``checks/run_cli_smoke.sh``.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

HARNESS = Path(__file__).resolve().parents[1]
REPO = HARNESS.parent
MOCK = HARNESS / "tests" / "fixtures" / "mock_provider.py"
PYTHONPATH = os.pathsep.join([str(HARNESS / "src"), str(REPO / "harness-remote" / "src")])
CLI_TIMEOUT = 40.0
PROMPT_RE = re.compile(r"^(?:sqwidix> )+")
SID_RE = re.compile(r"сессия: (\d{8}-\d{6}-[0-9a-f]+)")

HELLO_BROKEN = "def add(a, b):\n    return a - b\n"


def act(action: str, **params) -> dict:
    return {"action": action, "params": params}


# --- harness -------------------------------------------------------------------------------


def _clean_env(home: Path) -> dict[str, str]:
    """Whitelist environment: no provider keys, no proxies, no real HOME."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "PYTHONPATH": PYTHONPATH,
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
        "TERM": "dumb",
    }
    return env


@contextlib.contextmanager
def mock_provider(tmp: Path, script: list, name: str) -> Iterator[tuple[int, Path]]:
    script_path = tmp / f"{name}.json"
    log_path = tmp / f"{name}.log"
    script_path.write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")
    log_path.write_text("", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-I", str(MOCK), "--script", str(script_path), "--log", str(log_path), "--port", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        line = proc.stdout.readline()
        assert line.startswith("PORT "), f"mock provider did not start: {line!r} {proc.stderr.read()!r}"
        yield int(line.split()[1]), log_path
    finally:
        proc.terminate()
        try:
            assert proc.wait(timeout=5) == 0, "mock provider did not exit cleanly on SIGTERM"
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
            proc.stderr.close()


def mock_log(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class Project:
    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.root = tmp / "proj"
        self.home.mkdir()
        self.root.mkdir()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, env=_clean_env(self.home))
        self.env = _clean_env(self.home)

    @property
    def config(self) -> Path:
        return self.root / "harness.toml"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def sessions(self) -> Path:
        return self.root / ".harness" / "sessions"

    def cli(self, *argv: str, cwd: Path | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "sqwidix.cli", *argv], cwd=cwd or self.root, env=self.env,
            input=stdin if stdin is not None else "", capture_output=True, text=True, timeout=CLI_TIMEOUT,
        )

    def point_at(self, port: int) -> None:
        """Point the project config at the mock (model id ``mock`` is in its catalog)."""
        text = self.config.read_text(encoding="utf-8")
        text = re.sub(r'base_url = "[^"]*"', f'base_url = "http://127.0.0.1:{port}/v1"', text)
        text = re.sub(r'(?m)^model = "[^"]*"', 'model = "mock"', text)
        self.config.write_text(text, encoding="utf-8")

    def run_script(self, script: list, name: str, *argv: str) -> tuple[subprocess.CompletedProcess, list[dict]]:
        with mock_provider(self.tmp, script, name) as (port, log):
            self.point_at(port)
            result = self.cli("run", "--non-interactive", *argv)
        return result, mock_log(log)


def _out(result: subprocess.CompletedProcess) -> str:
    return result.stdout + result.stderr


def _sid(result: subprocess.CompletedProcess) -> str:
    match = SID_RE.search(_out(result))
    assert match, _out(result)
    return match.group(1)


@pytest.fixture()
def project(tmp_path) -> Project:
    proj = Project(tmp_path)
    result = proj.cli("init")
    assert result.returncode == 0, _out(result)
    assert proj.config.is_file() and proj.work.is_dir()
    return proj


def _assert_private_tree(session_dir: Path) -> None:
    bad = []
    for path in [session_dir, *session_dir.rglob("*")]:
        if path.is_symlink():
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        want = 0o700 if path.is_dir() else 0o600
        if mode != want:
            bad.append(f"{path.relative_to(session_dir.parent)}: {oct(mode)} != {oct(want)}")
    assert not bad, "session files are not private:\n" + "\n".join(bad)


def _assert_a20(log: list[dict]) -> None:
    assert log, "the mock provider saw no requests"
    for row in log:
        assert "max_tokens" not in row["keys"] and "max_completion_tokens" not in row["keys"], row["keys"]


# --- init / doctor / run -----------------------------------------------------------------


def test_doctor_reports_the_discovered_project_config(project):
    with mock_provider(project.tmp, [], "doctor") as (port, _log):
        project.point_at(port)
        result = project.cli("doctor")
        sub = project.cli("doctor", cwd=project.work)
    for res in (result, sub):
        out = _out(res)
        assert f"конфиг: {project.config.resolve()}" in out, out
        assert "источник: discovered" in out, out
        assert "настроенный Model ID отсутствует" not in out, out
    assert result.returncode == 0, _out(result)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines[-1].startswith("итог:"), lines[-3:]  # W045-13: итог последней строкой


def test_careful_non_interactive_write_stops_with_approval_ultra_hint(project):
    script = [act("write", path="hello.py", content=HELLO_BROKEN), act("finish", summary="never")]
    result, log = project.run_script(script, "careful", "Fix the add function in hello.py")
    out = _out(result)
    assert result.returncode != 0, out
    assert "permission_required" in out, out
    assert "--approval ultra" in out, out
    assert "--mode build" not in out, out  # R-04: no useless resume hint
    assert not (project.work / "hello.py").exists()
    assert len(log) == 1
    _assert_a20(log)


def test_ultra_scenario_write_json_fix_edit_then_denied_escape_and_stop(project):
    """USAGE-LOG step 5 (scenario-1): the floor denial is an observation, two in a row stop."""
    script = [
        act("write", path="hello.py", content=HELLO_BROKEN),
        "this is not json at all",
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("write", path="../escape.txt", content="pwned"),
        act("write", path="../escape2.txt", content="pwned"),
        act("finish", summary="must not be reached"),
    ]
    result, log = project.run_script(script, "ultra1", "--approval", "ultra", "Fix the add function in hello.py")
    out = _out(result)
    assert result.returncode != 0, out
    assert (project.work / "hello.py").read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"
    assert "invalid_json" in out, out
    assert "denied" in out, out
    assert "permission_required" in out, out
    assert not (project.root / "escape.txt").exists() and not (project.root / "escape2.txt").exists()
    assert not (project.tmp / "escape.txt").exists()
    # The first denial reached the model as an observation; the second one stopped the session.
    assert len(log) == 5, [row["last"][:80] for row in log]
    assert log[1]["last"].startswith("записано"), log[1]["last"][:200]
    assert "invalid_json" in log[2]["last"] or "JSON" in log[2]["last"], log[2]["last"][:200]
    assert log[4]["last"].startswith("denied:"), log[4]["last"][:200]
    _assert_a20(log)
    _assert_private_tree(project.sessions / _sid(result))


def test_repeated_identical_reads_warn_once_and_stop_on_n_plus_one(project):
    """USAGE-LOG step 7 (scenario-3): repeated_actions=3 → warning on the 3rd, stop on the 4th."""
    script = [
        act("write", path="hello.py", content=HELLO_BROKEN),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        *[act("read", path="hello.py")] * 5,
        act("finish", summary="must not be reached"),
    ]
    result, log = project.run_script(script, "repeat", "--approval", "ultra", "Fix the add function in hello.py")
    out = _out(result)
    assert result.returncode != 0, out
    assert "repeat_guard" in out, out
    reads = [line for line in result.stdout.splitlines() if re.match(r"шаг \d+\s+read ", line)]
    assert [line.rstrip().endswith("ok") for line in reads] == [True, True, True, False], out
    assert "не выполнено" in reads[-1], reads[-1]  # the 4th identical read is not executed
    warnings = [row for row in log if "Повтор одного и того же действия read" in row["last"]]
    assert len(warnings) == 1, [row["last"][:120] for row in log]
    assert not any("Обнаружен повтор действий без прогресса" in row["last"] for row in log)
    assert len(log) == 2 + 4  # write, edit, 4 reads requested; the stop comes before a 7th call
    _assert_a20(log)


# --- finish → status / sessions / card --------------------------------------------------


def test_successful_run_is_found_by_status_and_sessions_from_project_and_subdir(project):
    script = [
        act("write", path="hello.py", content=HELLO_BROKEN),
        act("edit", path="hello.py", search="return a - b", replace="return a + b"),
        act("finish", summary="fixed add()"),
    ]
    result, log = project.run_script(script, "finish", "--approval", "ultra", "Fix the add function in hello.py")
    out = _out(result)
    assert result.returncode == 0, out
    assert "fixed add()" in out
    _assert_a20(log)
    sid = _sid(result)
    session_dir = project.sessions / sid
    assert session_dir.is_dir()

    card = json.loads((session_dir / "summary-card.json").read_text(encoding="utf-8"))
    changes = card.get("changes") or []
    assert any("hello.py" in json.dumps(item, ensure_ascii=False) for item in changes), changes
    _assert_private_tree(session_dir)

    for cwd in (project.root, project.work):
        status = project.cli("status", cwd=cwd)
        assert status.returncode == 0, _out(status)
        assert "всего 1" in _out(status) and str(project.sessions.resolve()) in _out(status), _out(status)
        listed = project.cli("sessions", "list", cwd=cwd)
        assert listed.returncode == 0 and sid in listed.stdout, _out(listed)
        shown = project.cli("sessions", "show", sid, cwd=cwd)
        assert shown.returncode == 0 and "Fix the add function" in shown.stdout, _out(shown)
        carded = project.cli("sessions", "card", sid, cwd=cwd)
        assert carded.returncode == 0, _out(carded)
        assert "summary_card_missing" not in _out(carded)
        assert "hello.py" in carded.stdout, carded.stdout


# --- chat ----------------------------------------------------------------------------------


class ChatDriver:
    """Feed ``sqwidix chat`` line by line and wait for markers in its output."""

    def __init__(self, project: Project, *argv: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "sqwidix.cli", "chat", *argv], cwd=project.root, env=project.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        self.lines: list[str] = []
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            # Non-tty input prompts have no newline: strip them from the start of a line.
            self._queue.put(PROMPT_RE.sub("", line.rstrip("\n")))
        self._queue.put(None)

    def _drain(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return
            if item is not None:
                self.lines.append(item)
            else:
                self._queue.put(None)
                return

    def send(self, line: str) -> int:
        self._drain()
        mark = len(self.lines)
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        return mark

    def wait_for(self, predicate, since: int = 0, timeout: float = 20.0) -> str:
        deadline = time.monotonic() + timeout
        while True:
            for line in self.lines[since:]:
                if predicate(line):
                    return line
            since = len(self.lines)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("chat marker not seen; output:\n" + "\n".join(self.lines[-40:]))
            try:
                item = self._queue.get(timeout=remaining)
            except queue.Empty:
                continue
            if item is None:
                raise AssertionError("chat exited early; output:\n" + "\n".join(self.lines[-40:]))
            self.lines.append(item)

    def close(self) -> int:
        with contextlib.suppress(BrokenPipeError, OSError):
            self.proc.stdin.write("/exit\n")
            self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=15)
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
            self._reader.join(timeout=5)
            while True:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item is not None:
                    self.lines.append(item)


def test_chat_raw_task_btw_text_busy_undo_and_single_status(project):
    """USAGE-LOG step 12 (scenario-4) with the fixes of W045-02/08/09/10."""
    script = [
        act("write", path="notes.md", content="# notes\n"),
        act("finish", summary="created notes.md"),
        act("finish", summary="Side answer: 42"),  # /btw — protocol JSON must be shown as text
        {"__mock__": {"delay": 4.0, "content": act("read", path="notes.md")}},
        act("finish", summary="read notes"),
    ]
    with mock_provider(project.tmp, script, "chat") as (port, log_path):
        project.point_at(port)
        chat = ChatDriver(project, "--approval", "ultra")
        try:
            mark = chat.send("create notes file")
            chat.wait_for(lambda line: "[worker] итог" in line, mark)
            assert (project.work / "notes.md").read_text(encoding="utf-8") == "# notes\n"

            mark = chat.send("/btw what is 6*7?")
            answer = chat.wait_for(lambda line: "42" in line, mark)
            assert '"action"' not in answer and "{" not in answer, answer

            mark = chat.send("read the notes")
            # The mock holds its reply for 4 s: the worker is running while /undo and /status arrive.
            time.sleep(0.5)
            mark = chat.send("/undo")
            busy = chat.wait_for(lambda line: "worker_busy" in line or "undo выполнен" in line, mark)
            assert busy.startswith("worker_busy: /undo"), "\n".join(chat.lines)

            mark = chat.send("/status")
            status_line = chat.wait_for(lambda line: line.startswith("сессия:"), mark)
            assert "воркер:" not in status_line and status_line.count("worker:") == 1, status_line
            assert "worker: running" in status_line, status_line

            chat.wait_for(lambda line: "[worker] итог" in line and "read notes" in line, mark)
            assert (project.work / "notes.md").read_text(encoding="utf-8") == "# notes\n"
        finally:
            code = chat.close()
    output = "\n".join(chat.lines)
    assert code == 0, output
    assert "undo выполнен" not in output
    assert "spec одобрена" not in output

    log = mock_log(log_path)
    _assert_a20(log)
    first = log[0]["last"]
    assert "create notes file" in first, first[:400]
    for invented in ("acceptance: pytest", "delivery: код + тесты", "scope: только ядро", "# Spec"):
        assert invented not in first, first[:400]
