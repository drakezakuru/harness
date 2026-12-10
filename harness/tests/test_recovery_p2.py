"""V12-P2: остановка до/после действия, повторное и конкурентное продолжение, старый checkpoint."""

from __future__ import annotations

import dataclasses
import fcntl
import io
import json
import shutil
import sys
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.cli import main
from sqwidix.exit_codes import EXIT_PARTIAL
from sqwidix.handoff import HandoffBusy
from sqwidix.loop import Deps, resume_task, run_task
from sqwidix.session import SessionError

V011_SESSION = "20261209-150733-48eeb9"
V011_FILES = ("checkpoint.json", "handoff-attempt.json", "handoff.json", "handoff.jsonl",
              "jev.log", "session.jsonl")


def _checkpoint(tmp_path: Path, session: str = "s1") -> dict:
    return json.loads((tmp_path / "sessions" / session / "checkpoint.json").read_text(encoding="utf-8"))


def _journal(tmp_path: Path, session: str = "s1") -> list[dict]:
    path = tmp_path / "sessions" / session / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _partial_after_write(tmp_path: Path) -> None:
    """Сессия с одной подтверждённой записью и сохранённым вопросом владельцу."""
    cfg = make_config(tmp_path)
    model = FakeModel([
        act("write", path="once.txt", content="v1\n"),
        act("ask_user", text="Какой профиль?", options=[{"id": "a", "label": "Первый"}, {"id": "b", "label": "Второй"}],
            default="a"),
    ])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True)
    report = run_task(cfg, deps, "задача", "s1")
    assert report.stop_reason == "input_required" and report.partial
    assert (tmp_path / "work" / "once.txt").read_text(encoding="utf-8") == "v1\n"


def _finishing_deps(tmp_path: Path) -> Deps:
    model = FakeModel([act("finish", summary="продолжено")])
    deps, _ = make_deps(model, FakeBridge())
    return dataclasses.replace(deps, resume_answer=lambda question: "b")


def test_stop_before_action_leaves_workspace_clean_and_checkpoint_open(tmp_path):
    cfg = make_config(tmp_path)
    model = FakeModel([act("write", path="out.txt", content="x")])
    deps, _ = make_deps(model, FakeBridge(), non_interactive=True, approval_mode="careful")
    report = run_task(cfg, deps, "задача", "s1")
    assert report.stop_reason == "permission_required" and report.partial
    assert not (tmp_path / "work" / "out.txt").exists()
    checkpoint = _checkpoint(tmp_path)
    assert checkpoint["finished"] is False and checkpoint["write_seq"] == 0
    assert [row for row in _journal(tmp_path) if row.get("tool") == "write" and row.get("ok")] == []


def test_confirmed_write_is_executed_once_across_resume(tmp_path):
    _partial_after_write(tmp_path)
    assert _checkpoint(tmp_path)["write_seq"] == 1

    report = resume_task(make_config(tmp_path), _finishing_deps(tmp_path), "s1")
    assert report.stop_reason == "finish" and not report.partial
    assert (tmp_path / "work" / "once.txt").read_text(encoding="utf-8") == "v1\n"
    writes = [row for row in _journal(tmp_path) if row.get("tool") == "write" and row.get("ok")]
    assert len(writes) == 1
    assert _checkpoint(tmp_path)["write_seq"] == 1


def test_repeated_resume_of_finished_session_is_refused(tmp_path):
    _partial_after_write(tmp_path)
    first = resume_task(make_config(tmp_path), _finishing_deps(tmp_path), "s1")
    assert first.stop_reason == "finish"
    with pytest.raises(SessionError, match="завершена штатно"):
        resume_task(make_config(tmp_path), _finishing_deps(tmp_path), "s1")


@pytest.mark.skipif(sys.platform == "win32", reason="проверка блокировки через fcntl")
def test_concurrent_resume_has_single_executor(tmp_path):
    _partial_after_write(tmp_path)
    lock_path = tmp_path / "sessions" / "s1" / ".handoff-run.lock"
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(HandoffBusy, match="другим запуском"):
            resume_task(make_config(tmp_path), _finishing_deps(tmp_path), "s1")
    report = resume_task(make_config(tmp_path), _finishing_deps(tmp_path), "s1")
    assert report.stop_reason == "finish"
    writes = [row for row in _journal(tmp_path) if row.get("tool") == "write" and row.get("ok")]
    assert len(writes) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="проверка блокировки через fcntl")
def test_cli_resume_of_busy_session_reports_single_executor(tmp_path):
    _partial_after_write(tmp_path)
    config = tmp_path / "profile.toml"
    config.write_text(
        f'[workspace]\nroot = "{tmp_path / "work"}"\n[session]\ndir = "{tmp_path / "sessions"}"\n',
        encoding="utf-8",
    )
    lock_path = tmp_path / "sessions" / "s1" / ".handoff-run.lock"
    out, err = io.StringIO(), io.StringIO()
    with lock_path.open("a+b") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = main(["run", "--offline", "--resume", "s1", "--config", str(config), "--json"],
                    deps=_finishing_deps(tmp_path),
                    stdin=io.StringIO(), stdout=out, stderr=err, input_fn=lambda _prompt: "b")
    assert code == EXIT_PARTIAL
    assert "другим запуском" in err.getvalue()
    assert json.loads(out.getvalue().splitlines()[-1])["message"] == "session_busy"


def test_v011_checkpoint_resumes_and_does_not_repeat_work(tmp_path):
    fixture = Path(__file__).parent / "fixtures" / "v011_session"
    target = tmp_path / "sessions" / V011_SESSION
    target.mkdir(parents=True)
    for name in V011_FILES:
        shutil.copy(fixture / name, target / name)

    cfg = make_config(tmp_path)
    model = FakeModel([act("finish", summary="возобновлено после v0.1.1")])
    deps, _ = make_deps(model, FakeBridge())
    report = resume_task(cfg, deps, V011_SESSION)
    assert report.stop_reason == "finish" and not report.partial
    checkpoint = _checkpoint(tmp_path, V011_SESSION)
    assert checkpoint["finished"] is True and checkpoint["write_seq"] == 0
    writes = [row for row in _journal(tmp_path, V011_SESSION) if row.get("tool") == "write" and row.get("ok")]
    assert writes == []
