"""Stage B acceptance: project-level `harness` CLI commands via real subprocesses.

Every assertion here drives the actual console path (`python -m harness.cli` or the
installed `harness` script), the real filesystem and real exit codes — no in-process
calls to `main`. `run` goes through the genuine agent loop against a tiny local
OpenAI-compatible model server, so `init -> run -> status -> review -> cancel` is
exercised end to end rather than mocked away.
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

HARNESS_ROOT = Path(__file__).resolve().parents[1]
SRC = HARNESS_ROOT / "src"


def _cli_env() -> dict[str, str]:
    env = dict(os.environ)
    parts = [str(SRC)]
    if env.get("PYTHONPATH"):
        parts.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def cli(*args: str, timeout: int = 180, cwd: Path = HARNESS_ROOT) -> subprocess.CompletedProcess[str]:
    """Run the real CLI entry point (`python -m harness.cli`) in a child process."""
    return subprocess.run(
        [sys.executable, "-m", "sqwidix.cli", *args],
        cwd=cwd,
        env=_cli_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class _FakeModelHandler(http.server.BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible surface: `/models` and one `finish` action."""

    def _send(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.endswith("/models"):
            self._send({"object": "list", "data": [{"id": "fake-model"}]})
        else:
            self._send({"ok": True})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        self.rfile.read(length)
        message = json.dumps({"action": "finish", "params": {"summary": "готово (fake model)"}})
        self._send(
            {
                "choices": [{"message": {"content": message}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4},
            }
        )


@pytest.fixture
def model_server() -> int:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeModelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def write_project_config(tmp_path: Path, port: int | None = None) -> tuple[Path, Path]:
    """Write `<tmp>/harness.toml` so `--workdir` resolves workspace, sessions and model."""
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    lines = []
    if port is not None:
        lines += ["[model]", f'base_url = "http://127.0.0.1:{port}/v1"', 'model = "fake-model"', ""]
    lines += ["[workspace]", f'root = "{work}"', "", "[session]", f'dir = "{sessions}"', ""]
    (tmp_path / "harness.toml").write_text("\n".join(lines), encoding="utf-8")
    return tmp_path / "harness.toml", sessions


def seed_active_session(sessions: Path, session_id: str = "20260101-000000-abcdef",
                        goal: str = "seed task") -> Path:
    """Create a session that has started but never reported — a live/active session on disk."""
    session_dir = sessions / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "session.jsonl").write_text(
        json.dumps({"kind": "start", "task": goal, "agent": "root"}) + "\n", encoding="utf-8"
    )
    return session_dir


# --- init -------------------------------------------------------------------


def test_init_creates_project_and_is_idempotent(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    result = cli("init", "--workdir", str(project), "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["type"] == "init"
    assert payload["created"] is True
    assert payload["config_created"] is True
    assert payload["already_initialized"] is False
    assert Path(payload["config"]).is_file()
    assert Path(payload["workspace"]).is_dir()
    assert Path(payload["sessions"]).is_dir()
    assert (project / ".harness" / "project.json").is_file()

    again = cli("init", "--workdir", str(project), "--json")
    assert again.returncode == 0, again.stderr
    second = json.loads(again.stdout)
    assert second["created"] is False
    assert second["config_created"] is False
    assert second["already_initialized"] is True

    forced = cli("init", "--workdir", str(project), "--force", "--json")
    assert forced.returncode == 0, forced.stderr
    third = json.loads(forced.stdout)
    assert third["created"] is True
    assert third["config_created"] is True
    assert third["already_initialized"] is False


def test_init_human_output(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    first = cli("init", "--workdir", str(project))
    assert first.returncode == 0, first.stderr
    assert "проект инициализирован." in first.stdout
    assert "harness.toml" in first.stdout
    second = cli("init", "--workdir", str(project))
    assert second.returncode == 0, second.stderr
    assert "проект уже инициализирован." in second.stdout


def test_relative_init_and_implicit_project_config(tmp_path: Path) -> None:
    name = 'папка "с пробелом"'
    result = cli("init", "--workdir", name, "--json", cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    initialized = json.loads(result.stdout)
    for args, cwd in [((), tmp_path / name), (("--workdir", name), tmp_path)]:
        status = cli("status", *args, "--json", cwd=cwd)
        assert status.returncode == 0, status.stderr
        assert json.loads(status.stdout)["session_dir"] == initialized["sessions"]


# --- status / review before any run -----------------------------------------


def test_status_empty_and_review_without_sessions(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    assert cli("init", "--workdir", str(project)).returncode == 0

    human = cli("status", "--workdir", str(project))
    assert human.returncode == 0, human.stderr
    assert "активных сессий нет" in human.stdout

    as_json = cli("status", "--workdir", str(project), "--json")
    assert as_json.returncode == 0, as_json.stderr
    data = json.loads(as_json.stdout)
    assert data["type"] == "status"
    assert data["total"] == 0
    assert data["active_count"] == 0

    review = cli("review", "--workdir", str(project))
    assert review.returncode == 2
    assert "нет сессий для отчёта" in review.stderr

    review_json = cli("review", "--workdir", str(project), "--json")
    assert review_json.returncode == 2
    assert json.loads(review_json.stdout)["message"] == "no_sessions"


# --- real run -> status -> review -------------------------------------------


def test_run_status_review_end_to_end(tmp_path: Path, model_server: int) -> None:
    _, sessions = write_project_config(tmp_path, model_server)

    run = cli("run", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "--task", "реальный прогон")
    assert run.returncode == 0, run.stderr
    assert "итог:" in run.stdout
    assert "готово (fake model)" in run.stdout

    session_ids = [p.name for p in sessions.iterdir() if p.is_dir()]
    assert len(session_ids) == 1
    session_id = session_ids[0]
    assert (sessions / session_id / "session.jsonl").is_file()

    status = cli("status", "--workdir", str(tmp_path), "--all", "--json")
    assert status.returncode == 0, status.stderr
    status_data = json.loads(status.stdout)
    assert status_data["total"] == 1
    view = status_data["sessions"][0]
    assert view["session_id"] == session_id
    assert view["goal"] == "реальный прогон"
    assert view["finished"] is True
    assert view["active"] is False
    assert view["stop_reason"] == "finish"

    # Default status shows only active sessions; the finished one needs --all.
    active_only = cli("status", "--workdir", str(tmp_path))
    assert active_only.returncode == 0, active_only.stderr
    assert "активных сессий нет" in active_only.stdout

    all_human = cli("status", "--workdir", str(tmp_path), "--all")
    assert all_human.returncode == 0, all_human.stderr
    assert session_id in all_human.stdout
    assert "finished" in all_human.stdout

    review_json = cli("review", "--workdir", str(tmp_path), "--json")
    assert review_json.returncode == 0, review_json.stderr
    report = json.loads(review_json.stdout)
    assert report["type"] == "review"
    assert report["session_id"] == session_id
    assert report["report"].startswith("# Отчёт сессии")
    assert "реальный прогон" in report["report"]

    out_file = tmp_path / "report.md"
    saved = cli("review", "--workdir", str(tmp_path), "-o", str(out_file))
    assert saved.returncode == 0, saved.stderr
    assert "отчёт сохранён" in saved.stdout
    assert out_file.read_text(encoding="utf-8").startswith("# Отчёт сессии")

    human_report = cli("review", "--workdir", str(tmp_path))
    assert human_report.returncode == 0, human_report.stderr
    assert human_report.stdout.startswith("# Отчёт сессии")

    # A finished session has nothing to cancel and gets no marker.
    cancel = cli("cancel", session_id, "--workdir", str(tmp_path), "--json")
    assert cancel.returncode == 0, cancel.stderr
    cancelled = json.loads(cancel.stdout)
    assert cancelled["finished"] is True
    assert cancelled["cancelled"] is False


def test_run_positional_task(tmp_path: Path, model_server: int) -> None:
    _, sessions = write_project_config(tmp_path, model_server)
    run = cli("run", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "позиционная задача")
    assert run.returncode == 0, run.stderr
    assert "готово (fake model)" in run.stdout
    session_id = next(p.name for p in sessions.iterdir() if p.is_dir())
    view = cli("status", session_id, "--workdir", str(tmp_path), "--json")
    assert view.returncode == 0, view.stderr
    assert json.loads(view.stdout)["sessions"][0]["goal"] == "позиционная задача"


def test_run_json_emits_codex_compatible_events(tmp_path: Path, model_server: int) -> None:
    write_project_config(tmp_path, model_server)
    run = cli("run", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "--task", "json run", "--json")
    assert run.returncode == 0, run.stderr
    frames = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
    kinds = [frame["type"] for frame in frames]
    assert "thread.started" in kinds
    assert "turn.completed" in kinds
    completed = next(frame for frame in frames if frame["type"] == "turn.completed")
    assert completed["usage"]["steps"] == 1
    assert completed["session"]


def test_console_run_stdin_and_last_message(tmp_path: Path, model_server: int) -> None:
    write_project_config(tmp_path, model_server)
    output = tmp_path / "last.txt"
    console = str(Path(sys.executable).with_name("harness"))
    run = subprocess.run(
        [console, "run", "-", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "--json", "-o", str(output)],
        cwd=HARNESS_ROOT, env=_cli_env(), input="задача из stdin\n", capture_output=True, text=True, timeout=15,
    )
    assert run.returncode == 0, run.stderr
    frames = [json.loads(line) for line in run.stdout.splitlines()]
    assert frames[0]["type"] == "thread.started"
    assert frames[-1]["type"] == "turn.completed"
    assert output.read_text(encoding="utf-8").strip() == "готово (fake model)"
    review = cli("review", frames[0]["thread_id"], "--workdir", str(tmp_path), "--json")
    assert review.returncode == 0, review.stderr
    assert json.loads(review.stdout)["state"]["goal"].strip() == "задача из stdin"


def test_run_without_task_is_usage_error(tmp_path: Path) -> None:
    write_project_config(tmp_path)
    result = cli("run", "--offline", "--mode", "ultra", "--workdir", str(tmp_path))
    assert result.returncode == 2
    assert "пустая задача" in result.stderr


@pytest.mark.parametrize("args, diagnostic, message", [
    ((), "пустая задача", "invalid_prompt"),
    (("--task", ""), "пустая задача", "invalid_prompt"),
    (("новая задача", "--task", "другая"), "укажите задачу один раз", "invalid_prompt"),
    (("новая задача", "--resume", "old"), "--resume несовместим", "invalid_prompt"),
    (("--resume", "../old"), "недопустимое имя сессии", "invalid_session"),
])
def test_run_json_usage_error(tmp_path: Path, args: tuple[str, ...], diagnostic: str, message: str) -> None:
    _, sessions = write_project_config(tmp_path)
    result = cli("run", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "--json", *args)
    assert result.returncode == 2, result.stderr
    assert diagnostic in result.stderr
    assert json.loads(result.stdout) == {"type": "error", "message": message, "exit_code": 2}
    assert not sessions.exists()


def test_local_run_without_mode_fails_closed(tmp_path: Path, model_server: int) -> None:
    _, sessions = write_project_config(tmp_path, model_server)
    result = cli("run", "--offline", "--workdir", str(tmp_path), "task", "--json")
    assert result.returncode == 2, result.stderr
    error = json.loads(result.stdout)
    assert (error["type"], error["message"], error["exit_code"]) == ("error", "explicit_mode_required", 2)
    assert "--mode careful|ultra" in error["detail"]
    assert not sessions.exists()


def test_run_json_reports_unavailable_model_without_starting_session(tmp_path: Path) -> None:
    class UnavailableModel(_FakeModelHandler):
        def do_GET(self) -> None:
            self.send_error(503)

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), UnavailableModel) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            _, sessions = write_project_config(tmp_path, server.server_address[1])
            result = cli("run", "пробный запуск", "--offline", "--mode", "ultra", "--workdir", str(tmp_path), "--json")
            assert result.returncode == 2, result.stderr
            assert "модель недоступна" in result.stderr
            assert json.loads(result.stdout) == {"type": "error", "message": "model_unavailable", "exit_code": 2}
            assert not sessions.exists()
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_cancel_stops_running_console_process(tmp_path: Path) -> None:
    entered = threading.Event()
    release = threading.Event()

    class BlockingModel(_FakeModelHandler):
        def do_POST(self) -> None:
            entered.set()
            if not release.wait(timeout=15):
                self.send_error(504)
                return
            super().do_POST()

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), BlockingModel) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            console = str(Path(sys.executable).with_name("harness"))
            result = subprocess.run([console, "init", "--json"], cwd=tmp_path, env=_cli_env(),
                                    capture_output=True, text=True, timeout=10, check=False)
            assert result.returncode == 0, result.stderr
            write_project_config(tmp_path, server.server_address[1])
            with subprocess.Popen([console, "run", "живой запуск", "--offline", "--mode", "ultra", "--json"],
                                  cwd=tmp_path, env=_cli_env(), stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as run:
                try:
                    assert entered.wait(timeout=10)
                    status = cli("status", "--json", cwd=tmp_path)
                    assert status.returncode == 0, status.stderr
                    [sid] = json.loads(status.stdout)["active"]
                    cancel = cli("cancel", "--last", "--json", cwd=tmp_path)
                    assert cancel.returncode == 0, cancel.stderr
                    assert json.loads(cancel.stdout)["session_id"] == sid
                    release.set()
                    stdout, stderr = run.communicate(timeout=10)
                    assert run.returncode == 1, stderr
                    assert json.loads(stdout.splitlines()[-1])["type"] == "turn.failed"
                    review = cli("review", sid, "--json", cwd=tmp_path)
                    assert review.returncode == 0, review.stderr
                    state = json.loads(review.stdout)["state"]
                    assert state["stop_reason"] == "stopped"
                    assert state["steps"] == 0 and state["cancelled"] and not state["active"]
                    checkpoint = tmp_path / "sessions" / sid / "checkpoint.json"
                    assert json.loads(checkpoint.read_text(encoding="utf-8"))["tokens_total"] == 7
                    resumed = cli("run", "--offline", "--mode", "ultra", "--resume", sid, "--json", cwd=tmp_path)
                    assert resumed.returncode == 2, resumed.stderr
                    assert json.loads(resumed.stdout)["message"] == "session_cancelled"
                finally:
                    if run.poll() is None:
                        run.kill()
        finally:
            release.set()
            server.shutdown()
            thread.join(timeout=5)


def test_project_errors_are_machine_readable(tmp_path: Path) -> None:
    _, sessions = write_project_config(tmp_path)
    sid = seed_active_session(sessions).name
    cases = [
        (("cancel",), 2, "missing_target"),
        (("cancel", sid, "--last"), 2, "conflicting_target"),
        (("review", sid, "-o", str(tmp_path)), 4, None),
        (("status", "--config", str(tmp_path / "absent.toml")), 2, None),
    ]
    for args, code, message in cases:
        result = cli(*args, "--workdir", str(tmp_path), "--json")
        assert result.returncode == code, result.stderr
        payload = json.loads(result.stdout)
        assert payload["type"] == "error" and payload["exit_code"] == code
        assert "Traceback" not in result.stderr
        if message:
            assert payload["message"] == message


# --- active session: status + cancel ----------------------------------------


def test_status_and_cancel_active_session(tmp_path: Path) -> None:
    _, sessions = write_project_config(tmp_path)
    session_id = "20260101-000000-abcdef"
    session_dir = seed_active_session(sessions, session_id)

    status = cli("status", "--workdir", str(tmp_path), "--json")
    assert status.returncode == 0, status.stderr
    status_data = json.loads(status.stdout)
    assert status_data["active_count"] == 1
    assert status_data["active"] == [session_id]

    human = cli("status", "--workdir", str(tmp_path))
    assert human.returncode == 0, human.stderr
    assert session_id in human.stdout
    assert "активных: 1 из 1" in human.stdout

    cancel = cli("cancel", session_id, "--workdir", str(tmp_path), "--reason", "owner stop", "--json")
    assert cancel.returncode == 0, cancel.stderr
    outcome = json.loads(cancel.stdout)
    assert outcome["cancelled"] is True
    assert outcome["already_cancelled"] is False
    assert outcome["reason"] == "owner stop"
    assert (session_dir / ".cancelled").is_file()

    after = cli("status", "--workdir", str(tmp_path), "--all", "--json")
    assert after.returncode == 0, after.stderr
    after_data = json.loads(after.stdout)
    assert after_data["active_count"] == 0
    only = after_data["sessions"][0]
    assert only["cancelled"] is True
    assert only["cancel_reason"] == "owner stop"
    assert only["active"] is False

    again = cli("cancel", session_id, "--workdir", str(tmp_path), "--json")
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["already_cancelled"] is True

    last = cli("cancel", "--last", "--workdir", str(tmp_path), "--json")
    assert last.returncode == 2
    assert json.loads(last.stdout)["message"] == "no_active_sessions"


def test_cancel_without_target_is_usage_error(tmp_path: Path) -> None:
    write_project_config(tmp_path)
    result = cli("cancel", "--workdir", str(tmp_path))
    assert result.returncode == 2
    assert "укажите сессию или --last" in result.stderr


def test_status_unknown_session_is_usage_error(tmp_path: Path) -> None:
    write_project_config(tmp_path)
    result = cli("status", "nope", "--workdir", str(tmp_path), "--json")
    assert result.returncode == 2
    assert json.loads(result.stdout)["type"] == "error"


def test_review_unknown_session_is_usage_error(tmp_path: Path) -> None:
    write_project_config(tmp_path)
    result = cli("review", "nope", "--workdir", str(tmp_path), "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["type"] == "error"
    assert "не найдена" in result.stderr


def test_cancel_unknown_session_is_usage_error(tmp_path: Path) -> None:
    write_project_config(tmp_path)
    result = cli("cancel", "nope", "--workdir", str(tmp_path), "--json")
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["type"] == "error"
    assert "не найдена" in result.stderr


# --- entry point / parser ---------------------------------------------------


def test_console_entry_point_lists_new_commands() -> None:
    script = Path(sys.executable).with_name("harness")
    assert script.is_file(), f"console script not found: {script}"
    result = subprocess.run(
        [str(script), "--help"], cwd=str(HARNESS_ROOT), env=_cli_env(),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr
    for name in ("init", "run", "status", "review", "cancel"):
        assert name in result.stdout


def test_unknown_command_exits_usage() -> None:
    result = cli("definitely-not-a-command")
    assert result.returncode == 2
    assert "invalid choice" in result.stderr


def test_prompt_and_deps_keep_both_contracts_after_merge() -> None:
    """Ревизия конфликта: новая политика доделки и прежние контракты сосуществуют."""
    from dataclasses import fields

    from sqwidix.anti_lazy import ANTI_LAZY_TEXT
    from sqwidix.loop import Deps, system_prompt
    from sqwidix.safety import MODE_PROMPT_HINT, secret_reason
    from sqwidix.validation_policy import VALIDATION_POLICY_TEXT

    prompt = system_prompt("coder", frozenset({"finish"}), "careful")
    assert prompt.count(ANTI_LAZY_TEXT) == 1
    assert prompt.count(VALIDATION_POLICY_TEXT) == 1
    assert MODE_PROMPT_HINT["careful"] in prompt
    assert "action-first" in prompt and "Доступные действия:" in prompt
    assert callable(secret_reason)
    assert "session_factory" in {f.name for f in fields(Deps)}
