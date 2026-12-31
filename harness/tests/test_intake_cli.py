"""CLI/REPL подключение intake skill: careful опрашивает, ultra — без вопросов."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_deps

import sqwidix.cli as cli_module
from sqwidix.cli import main
from sqwidix.loop import Report
from sqwidix.tui import chat_repl


def write_cfg(tmp_path: Path) -> str:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    path = tmp_path / "local.toml"
    path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path}/sessions"\n', encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("answer,flags,selected", [
    ("2\n", [], "second/bot.py"), ("first/bot.py\n", [], "first/bot.py"),
    ("", [], None), ("3\n", [], None), ("", ["--non-interactive"], None),
])
def test_auto_disambiguates_target_before_generation(tmp_path, trusted_tmp_workspace, answer, flags, selected):
    cfg = write_cfg(tmp_path)
    work = tmp_path / "work"
    for folder in ("first", "second", ".hidden"):
        (work / folder).mkdir()
        (work / folder / "bot.py").write_text("# private fixture content\n")
    (work / "alias").symlink_to(work / "first", target_is_directory=True)
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    out, err = io.StringIO(), io.StringIO()
    rc = main(["run", "--config", cfg, "--intake", "auto", "--json", *flags, "Исправь бота, проверь тесты"],
              deps=deps, stdin=io.StringIO(answer), stdout=out, stderr=err)
    diagnostic = err.getvalue()
    assert "first/bot.py" in diagnostic and "second/bot.py" in diagnostic
    assert "стек" not in diagnostic.lower() and "alias" not in diagnostic and ".hidden" not in diagnostic
    if not selected:
        assert rc == 2 and not model.calls
        assert json.loads(out.getvalue().splitlines()[-1])["message"] == "input_required"
        return
    assert rc == 0 and len(model.calls) == 1
    assert diagnostic.count("Уточните перед стартом:") == 1
    contract, = (tmp_path / "sessions").glob("*/task_contract.json")
    data = json.loads(contract.read_text())
    assert data["questions_asked"] == 1 and data["target"] == selected
    assert data["facts"] == ["first/bot.py", "second/bot.py"] and not data["assumptions"]
    task = next(m["content"] for m in model.calls[0] if "Исправь бота" in m["content"])
    assert selected in task and "private fixture content" not in task


def test_explicit_target_and_unrelated_request_do_not_need_a_choice():
    from sqwidix.project_intake import target_candidates

    def unexpected_scan():
        pytest.fail("no named target: do not scan the project")
        yield ""

    assert not target_candidates("Исправь расчёт, добавь граничные тесты", unexpected_scan())
    files = ["first/bot.py", "second/bot.py"]
    assert not target_candidates("Исправь бота в second/bot.py, проверь тесты", files)
    assert target_candidates("Исправь bot.py, проверь тесты", files) == tuple(files)


def test_direct_fix_preserves_requested_check_in_one_turn(tmp_path, trusted_tmp_workspace):
    cfg = write_cfg(tmp_path)
    target = tmp_path / "work/calc.py"
    target.write_text("def price(n): return n // 100 * 90\n")
    goal = "Исправь расчёт в calc.py, проверь price(199) == 179"
    model = FakeModel([act("read", path="calc.py"),
                       act("write", path="calc.py", content="def price(n): return n * 90 // 100\n"),
                       act("finish", summary="Исправлено")])
    deps, _ = make_deps(model, FakeBridge())
    assert main(["run", "--config", cfg, "--intake", "auto", "--approval", "ultra", goal],
                deps=deps, stdin=io.StringIO(), input_fn=lambda _: pytest.fail("unexpected question")) == 0
    assert target.read_text() == "def price(n): return n * 90 // 100\n"
    assert len(model.calls) == 3
    contract, = (tmp_path / "sessions").glob("*/task_contract.json")
    data = json.loads(contract.read_text())
    assert data["questions_asked"] == 0 and not data["defaults_used"]
    assert data["objective"] == "Исправь расчёт в calc.py" and data["target"] == "calc.py"
    assert data["acceptance"] == data["dod"] == "проверь price(199) == 179"
    assert any(goal in m["content"] for m in model.calls[0])


@pytest.mark.parametrize("flags", [[], ["--intake", "auto"]])
def test_explain_only_denies_model_write_even_in_ultra(tmp_path, trusted_tmp_workspace, flags):
    cfg = write_cfg(tmp_path)
    target = tmp_path / "work/calc.py"
    target.write_text("# unchanged\n")
    model = FakeModel([act("read", path="calc.py"), act("write", path="calc.py", content="# changed\n"),
                       act("finish", summary="Описание расчёта")])
    deps, _ = make_deps(model, FakeBridge())
    assert main(["run", "--config", cfg, "--approval", "ultra", *flags, "Только объясни calc.py"],
                deps=deps, stdin=io.StringIO(), input_fn=lambda _: pytest.fail("unexpected question")) == 0
    assert target.read_text() == "# unchanged\n"
    assert len(model.calls) == 3
    if flags:
        contract, = (tmp_path / "sessions").glob("*/task_contract.json")
        assert json.loads(contract.read_text())["questions_asked"] == 0


def spy_run_task(monkeypatch, goals: list[str], module) -> None:
    def run(cfg, deps, task, sid, **kwargs):
        goals.append(task)
        return Report("ok", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(module, "run_task", run)


def cli_run(tmp_path: Path, monkeypatch, mode: str, inputs: list[str], goals: list[str]) -> tuple[int, str]:
    cfg = write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    spy_run_task(monkeypatch, goals, cli_module)
    queue = iter(inputs)
    stderr = io.StringIO()
    code = main(
        ["run", "сделать API", "--offline", "--config", cfg, "--intake", mode],
        deps=deps,
        input_fn=lambda _prompt: next(queue),
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=stderr,
    )
    return code, stderr.getvalue()


def test_cli_intake_careful_interviews_approves_then_builds(tmp_path: Path, monkeypatch):
    goals: list[str] = []
    code, err = cli_run(tmp_path, monkeypatch, "careful", ["ответ"] * 10 + ["y", "n", "y", "y"], goals)

    assert code == 0 and len(goals) == 1
    assert "# Spec: сделать API" in goals[0] and "## Исследование" in goals[0]
    approved, rejected = goals[0].split("## Отклонённые идеи")
    assert "- verification:" not in approved and "- verification:" in rejected
    assert err.count("intake-вопрос") == 10
    assert err.count("feature-идея") == 4
    assert "spec одобрена (режим=careful, идей=4)" in err
    stored = list((tmp_path / "sessions").glob("intake-*.json"))
    assert len(stored) == 1 and '"phase": "implement"' in stored[0].read_text(encoding="utf-8")


def test_cli_intake_ultra_never_asks_owner(tmp_path: Path, monkeypatch):
    goals: list[str] = []

    def no_input(_prompt: str) -> str:
        raise AssertionError("ultra не должен запрашивать ввод")

    cfg = write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    spy_run_task(monkeypatch, goals, cli_module)
    stderr = io.StringIO()
    code = main(
        ["run", "сделать API", "--offline", "--config", cfg, "--intake", "ultra"],
        deps=deps, input_fn=no_input, stdin=io.StringIO(""), stdout=io.StringIO(), stderr=stderr,
    )
    assert code == 0 and len(goals) == 1
    assert "## Одобренные feature-идеи" in goals[0]
    assert "intake-вопрос" not in stderr.getvalue() and "feature-идея" not in stderr.getvalue()
    assert "режим=ultra" in stderr.getvalue()


def test_cli_intake_careful_blocks_build_when_every_idea_rejected(tmp_path: Path, monkeypatch):
    goals: list[str] = []
    code, err = cli_run(tmp_path, monkeypatch, "careful", ["ответ"] * 10 + ["n"] * 4, goals)

    assert code == 2 and goals == []
    assert "хотя бы одно одобрение" in err


def test_cli_intake_rejects_resume_and_server_mode(tmp_path: Path, monkeypatch):
    cfg = write_cfg(tmp_path)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    stderr = io.StringIO()
    code = main(["run", "--resume", "some-session", "--config", cfg, "--intake", "careful"],
                deps=deps, stdin=io.StringIO(""), stdout=io.StringIO(), stderr=stderr)
    assert code == 2 and "несовместим с --resume" in stderr.getvalue()


def test_chat_repl_careful_mode_conducts_intake_before_task(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "intake-session")
    goals: list[str] = []
    spy_run_task(monkeypatch, goals, chat_repl)
    inputs = iter(["сделать API"] + ["ответ"] * 10 + ["y"] * 4 + ["/exit"])
    output: list[str] = []

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=lambda _p: next(inputs), out_fn=output.append,
                                   approval_mode="careful", intake_mode="careful", blocking_turn=True)

    assert code == 0 and len(goals) == 1 and "# Spec: сделать API" in goals[0]
    assert sum("intake-вопрос" in line for line in output) == 10
    assert any(line.startswith("spec одобрена") for line in output)
    assert (Path(cfg.session.dir) / "intake-intake-session.json").is_file()


def test_chat_repl_ultra_intake_skips_questions(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "ultra-session")
    goals: list[str] = []
    spy_run_task(monkeypatch, goals, chat_repl)
    inputs = iter(["сделать API", "/exit"])
    output: list[str] = []

    def input_fn(_prompt: str) -> str:
        return next(inputs)

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=input_fn, out_fn=output.append, approval_mode="ultra",
                                   intake_mode="ultra", blocking_turn=True)
    assert code == 0 and len(goals) == 1 and "## Одобренные feature-идеи" in goals[0]
    assert not any("intake-вопрос" in line for line in output)


def test_intake_mode_reaches_run_task_approval_gate(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "gate-session")
    seen: list[str] = []

    def run(cfg, deps, task, sid, **kwargs):
        seen.append(deps.approval_mode)
        return Report("ok", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", run)
    inputs = iter(["сделать API"] + ["ответ"] * 10 + ["y"] * 4 + ["/exit"])
    code = chat_repl.run_chat_repl(cfg, deps, input_fn=lambda _p: next(inputs), out_fn=lambda _x: None,
                                   approval_mode="careful", intake_mode="careful", blocking_turn=True)
    assert code == 0 and seen == ["careful"]


def test_chat_repl_intake_slash_command_enables_intake(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "slash-session")
    goals: list[str] = []
    spy_run_task(monkeypatch, goals, chat_repl)
    inputs = iter(["/intake careful", "сделать API"] + ["ответ"] * 10 + ["y"] * 4 + ["/exit"])
    output: list[str] = []

    code = chat_repl.run_chat_repl(cfg, deps, input_fn=lambda _p: next(inputs), out_fn=output.append,
                                   blocking_turn=True)
    assert code == 0 and len(goals) == 1 and "# Spec" in goals[0]
    assert any(line.startswith("intake: careful") for line in output)


def test_local_resume_uses_current_mode_and_the_same_confirmation_prompt(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    inputs = iter(["/mode always", "/resume draft", "да", "/exit"])
    output = []

    def resume(_cfg, turn_deps, sid):
        assert turn_deps.approval_mode == "always" and sid == "draft"
        assert turn_deps.confirm("write note.txt", "режим always") is True
        return Report("ok", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "resume_task", resume)
    assert chat_repl.run_chat_repl(cfg, deps, input_fn=lambda _: next(inputs), out_fn=output.append) == 0
    assert "требуется подтверждение: write note.txt (режим always)" in output
    assert deps.confirm is None


@pytest.mark.parametrize("mode", ["careful", "ultra"])
def test_intake_modes_keep_hard_safety_floor(mode):
    """§8: жёсткий пол SAFETY одинаково подтверждается в careful и ultra."""
    from sqwidix.actions import Action
    from sqwidix.safety import needs_confirmation

    destructive = Action("write", {"path": "run.sh", "content": "rm -rf /tmp/x"})
    assert needs_confirmation(mode, destructive, "опасная команда в исполняемом файле") == "опасная команда в исполняемом файле"
    secret = Action("read", {"path": ".env"})
    assert needs_confirmation(mode, secret, None, "работа с файлом секретов") == "работа с файлом секретов"


def test_careful_confirms_every_write_ultra_only_guards():
    """Интеграция с approval-gate: careful спрашивает каждое изменение, ultra — только пол SAFETY."""
    from sqwidix.actions import Action
    from sqwidix.safety import needs_confirmation

    write = Action("write", {"path": "note.txt", "content": "привет"})
    read = Action("read", {"path": "note.txt"})
    assert needs_confirmation("careful", write, None) == "режим careful"
    assert needs_confirmation("careful", read, None) is None
    assert needs_confirmation("ultra", write, None) is None
