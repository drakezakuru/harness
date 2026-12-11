"""Tests for P2-2: universal autonomous task mode across two projects."""

from __future__ import annotations

import io
import json
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.cli import main as cli_main


def test_auto_mode_complete_prompt_asks_no_questions_across_two_projects(tmp_path: Path, trusted_tmp_workspace):
    for proj_name, task_text in (
        ("game-proj", "Исправь физику прыжка в игре и проверь тестами pytest"),
        ("cli-proj", "Добавь флаг --summary в CLI и подтверди тестами pytest"),
    ):
        ws = tmp_path / proj_name
        ws.mkdir()
        deps, _ = make_deps(FakeModel([act("finish", summary=f"done {proj_name}")]), FakeBridge())
        rc = cli_main(["run", "--offline", "--auto-mode", "--mode", "ultra", "--workdir", str(ws), task_text], deps=deps)
        assert rc == 0
        # Check task_contract.json was written with 0 questions
        contracts = list(ws.rglob("task_contract.json"))
        assert any(json.loads(c.read_text(encoding="utf-8"))["questions_asked"] == 0 and str(ws) in c.read_text(encoding="utf-8") for c in contracts)


def test_auto_mode_incomplete_prompt_asks_one_consolidated_set(tmp_path: Path, capsys, trusted_tmp_workspace):
    ws = tmp_path / "vague-proj"
    ws.mkdir()
    deps, _ = make_deps(FakeModel([act("finish", summary="done vague")]), FakeBridge())
    stdin = io.StringIO("прогнать vitest и build\n")
    rc = cli_main(["run", "--offline", "--auto-mode", "--mode", "ultra", "--workdir", str(ws), "почини"], deps=deps, stdin=stdin)
    assert rc == 0
    out = capsys.readouterr().out
    assert "Уточните перед стартом:" in out
    contracts = list(ws.rglob("task_contract.json"))
    data = [json.loads(c.read_text(encoding="utf-8")) for c in contracts]
    assert any(d["acceptance"] == "прогнать vitest и build" and d["dod"] == "прогнать vitest и build" and d["constraints"] for d in data)


def test_auto_mode_keeps_json_stdout_clean(tmp_path: Path, capsys, trusted_tmp_workspace):
    ws = tmp_path / "json-proj"
    ws.mkdir()
    deps, _ = make_deps(FakeModel([act("finish", summary="done json")]), FakeBridge())
    stdin = io.StringIO("проверить pytest\n")
    rc = cli_main(["run", "--offline", "--auto-mode", "--mode", "ultra", "--json", "--workdir", str(ws), "почини"], deps=deps, stdin=stdin)
    assert rc == 0
    captured = capsys.readouterr()
    assert "Уточните перед стартом:" in captured.err
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert any(e.get("type") == "thread.started" for e in events)


def test_auto_mode_asks_constraints_and_project_when_implicit_and_writes_0600_atomically(
    tmp_path: Path, monkeypatch, capsys, trusted_tmp_workspace,
) -> None:
    import stat

    monkeypatch.chdir(tmp_path)
    (tmp_path / "work").mkdir()
    deps, _ = make_deps(FakeModel([act("finish", summary="done implicit")]), FakeBridge())
    stdin = io.StringIO("прогнать pytest\nне менять IPC\n./custom-proj\n")
    rc = cli_main(["run", "--offline", "--auto-mode", "--mode", "ultra", "почини"], deps=deps, stdin=stdin)
    assert rc == 0
    out = capsys.readouterr().out
    assert "ограничения" in out.lower()
    assert "проект/каталог" in out.lower()
    contracts = list((tmp_path / "sessions").rglob("task_contract.json"))
    assert len(contracts) == 1
    assert stat.S_IMODE(contracts[0].stat().st_mode) == 0o600
    data = json.loads(contracts[0].read_text(encoding="utf-8"))
    assert data["acceptance"] == "прогнать pytest"
    assert data["constraints"] == "не менять IPC"
    assert data["project"] == "./custom-proj"
    assert data["questions_asked"] == 3
    assert data["defaults_used"] is False


def test_auto_mode_empty_non_tty_stdin_records_defaults_used_and_warns_stderr(tmp_path: Path, capsys, trusted_tmp_workspace) -> None:
    import stat

    ws = tmp_path / "non-tty"
    ws.mkdir()
    deps, _ = make_deps(FakeModel([act("finish", summary="done defaults")]), FakeBridge())
    stdin = io.StringIO("")
    rc = cli_main(
        ["run", "--offline", "--auto-mode", "--mode", "ultra", "--json", "--workdir", str(ws), "почини"],
        deps=deps, stdin=stdin,
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "defaults" in captured.err.lower() or "умолчанию" in captured.err.lower()
    events = [json.loads(line) for line in captured.out.splitlines() if line.strip()]
    assert any(e.get("type") == "turn.completed" for e in events)
    contracts = list(ws.rglob("task_contract.json"))
    assert len(contracts) == 1
    assert stat.S_IMODE(contracts[0].stat().st_mode) == 0o600
    data = json.loads(contracts[0].read_text(encoding="utf-8"))
    assert data["defaults_used"] is True
    assert data["constraints"]
    assert data["dod"] == data["acceptance"]
