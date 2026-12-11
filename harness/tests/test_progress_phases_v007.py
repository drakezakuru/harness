"""V7-R4 tests for unified 5-state progress formatting across observability, CLI and TUI."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from sqwidix.cli import main
from sqwidix.config import Config
from sqwidix.loop import Deps, Report
from sqwidix.observability import ProgressPhase, format_progress, render_progress_line


class _FakeModel:
    def check(self) -> bool:
        return True

    def generate(self, messages, **kw):  # pragma: no cover - patched via run_task
        raise NotImplementedError


def test_all_five_phases_format_and_render_with_redaction() -> None:
    assert [p.value for p in ProgressPhase] == [
        "question",
        "child_running",
        "waiting_model",
        "cancelled",
        "completed",
    ]
    synthetic_tok = "sk" + "-secret-12345678901234567890"
    q = format_progress(
        ProgressPhase.QUESTION,
        label=f"нужен ключ {synthetic_tok}",
        next_action="ответить",
    )
    assert q["phase"] == "question"
    assert synthetic_tok not in q["label"]
    assert "[вопрос]" in render_progress_line(q)
    assert "далее: ответить" in render_progress_line(q)

    c = format_progress(
        ProgressPhase.CANCELLED,
        step=4,
        label="прервано",
        reason="stopped",
        session_id="sess-1",
    )
    line_c = render_progress_line(c)
    assert "[отменено] шаг 4: прервано" in line_c
    assert "причина: stopped" in line_c
    assert "сессия: sess-1" in line_c

    done = format_progress(
        ProgressPhase.COMPLETED,
        step=5,
        label="готово",
        session_id="sess-1",
        report_path="/tmp/out.md",
        links={"session_dir": "/tmp/sess-1"},
    )
    line_done = render_progress_line(done)
    assert "[завершено] шаг 5: готово" in line_done
    assert "отчёт: /tmp/out.md" in line_done
    assert "session_dir: /tmp/sess-1" in line_done


def test_cli_json_and_text_emit_question_child_completed_and_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    trusted_tmp_workspace,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sess = tmp_path / "sess"
    sess.mkdir()
    out_file = tmp_path / "last.md"
    cfg_file = tmp_path / "sqwidix.toml"
    cfg_file.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{sess}"\n',
        encoding="utf-8",
    )

    def _fake_run_task(cfg: Config, deps: Deps, prompt: str, sid: str, **kw) -> Report:
        if deps.observer is not None:
            deps.observer(1, "child_running", "worker root.1 проверяет тесты")
        return Report(
            summary="готово",
            partial=False,
            stop_reason="finish",
            steps=2,
            usd=0.0,
            session=sid,
        )

    monkeypatch.setattr("sqwidix.cli.run_task", _fake_run_task)

    code = main(
        [
            "run",
            "сделай",
            "--offline",
            "--mode",
            "ultra",
            "--auto-mode",
            "--config",
            str(cfg_file),
            "--json",
            "-o",
            str(out_file),
        ],
        deps=Deps(model=_FakeModel()),
        stdin=io.StringIO("приёмка: тесты\nограничения: нет\n"),
    )
    assert code == 0
    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    progress = [e for e in events if e.get("type") == "progress"]
    phases = [e.get("phase") for e in progress]
    assert "question" in phases
    assert "child_running" in phases
    assert "completed" in phases
    completed_ev = [e for e in progress if e.get("phase") == "completed"][-1]
    assert completed_ev["links"]["output"] == str(out_file)
    assert "session_dir" in completed_ev["links"]

    # Cancelled path (aborted Report) in text mode
    def _fake_cancelled(cfg: Config, deps: Deps, prompt: str, sid: str, **kw) -> Report:
        return Report(
            summary="остановлено пользователем",
            partial=True,
            stop_reason="stopped",
            steps=1,
            usd=0.0,
            session=sid,
            aborted=True,
        )

    monkeypatch.setattr("sqwidix.cli.run_task", _fake_cancelled)
    code2 = main(
        ["run", "задача с проверкой и контекстом", "--offline", "--mode", "ultra", "--config", str(cfg_file)],
        deps=Deps(model=_FakeModel()),
        stdin=io.StringIO(""),
    )
    assert code2 == 1
    captured2 = capsys.readouterr()
    assert "[отменено]" in captured2.out
    assert "причина: stopped" in captured2.out
