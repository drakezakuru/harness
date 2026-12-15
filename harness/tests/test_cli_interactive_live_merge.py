"""Часть объединения двух сторон конфликта LIVE: внешний approval-gate (ultra/careful) + местный CLI.

Сторона LIVE: `harness.safety` с режимами ultra/careful и жёстким полом SAFETY.
Сторона пакета: `harness chat` / REPL с `/mode`, `/resume` и `turn_deps()`.
Ни одна сторона не подменяется заглушкой: проверяются настоящие функции, парсер и REPL.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, make_deps
from sqwidix.actions import Action
from sqwidix.cli import _build_parser
from sqwidix.loop import Report
from sqwidix.safety import APPROVAL_MODES, SELECTABLE_CHAT_MODES, guard_reason, needs_confirmation, secret_reason
from sqwidix.tui import APPROVAL_MODES as TUI_APPROVAL_MODES
from sqwidix.tui import chat_repl

EXTERNAL_MODES = {"ultra", "careful"}


def _chat_choices():
    parser = _build_parser()
    chat = next(action for action in parser._actions if getattr(action, "dest", None) == "cmd")
    chat_parser = chat.choices["chat"]
    # W045-04: approval modes moved to --approval; --mode is a legacy alias that also takes phases.
    return next(a for a in chat_parser._actions if a.dest == "approval").choices


def test_external_approval_gate_modes_reach_the_cli_parser_and_repl():
    assert APPROVAL_MODES == EXTERNAL_MODES
    assert TUI_APPROVAL_MODES is APPROVAL_MODES
    assert set(_chat_choices()) == SELECTABLE_CHAT_MODES
    assert "never" not in set(_chat_choices())


@pytest.mark.parametrize("mode", ["ultra", "careful"])
def test_interactive_mode_switch_and_status_accept_external_modes(cfg, mode):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    commands = iter([f"/mode {mode}", "/status", "/exit"])
    output = []

    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=lambda _: next(commands), out_fn=output.append
    )

    assert code == 0
    assert f"режим подтверждения: {mode}" in output
    assert any(f"режим: {mode}" in line for line in output if line.startswith("сессия:"))


def test_resume_in_external_ultra_mode_uses_current_mode_and_confirm(cfg, monkeypatch):
    seen = []

    def resume(_cfg, turn_deps, sid):
        seen.append((turn_deps.approval_mode, turn_deps.confirm))
        return Report("merged resume", False, "finish", 1, 0.1, sid)

    monkeypatch.setattr(chat_repl, "resume_task", resume)
    commands = iter(["/mode ultra", "/resume session-one", "/exit"])
    output = []

    code = chat_repl.run_chat_repl(
        cfg, make_deps(FakeModel([]), FakeBridge())[0],
        input_fn=lambda _: next(commands), out_fn=output.append,
        initial_session_id="session-one",
    )

    assert code == 0 and len(seen) == 1
    assert seen[0][0] == "ultra" and callable(seen[0][1])


def test_hard_safety_floor_is_kept_in_external_ultra_mode():
    secret_action = Action("read", {"path": ".env"})
    assert secret_reason(secret_action, Path(".")) == "работа с файлом секретов"
    assert guard_reason(secret_action, Path(".")) is not None
    assert needs_confirmation("ultra", secret_action, None, "работа с файлом секретов") is not None
    safe_action = Action("read", {"path": "docs/README.md"})
    assert needs_confirmation("ultra", safe_action, None, None) is None
    write_action = Action("write", {"path": "note.txt", "content": "x"})
    assert needs_confirmation("careful", write_action, None, None) is not None
