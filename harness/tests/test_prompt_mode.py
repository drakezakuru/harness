"""H-PROMPT-MODE — action-first базовый промпт и «циферблат» ultra/careful как approval-gate.

Режим меняет только политику подтверждений; секреты и разрушительные действия остаются
под жёстким полом безопасности в обоих режимах (harness-oss-and-distribution.md §8).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps
from harness.actions import Action
from harness.cli import _build_parser
from harness.loop import run_task, system_prompt
from harness.safety import (
    APPROVAL_MODES,
    contains_secret,
    danger_reason,
    guard_reason,
    needs_confirmation,
    secret_reason,
)
from harness.tui import APPROVAL_MODES as TUI_APPROVAL_MODES

ROUTINE = act("write", path="note.txt", content="привет")
DESTRUCTIVE = act("write", path="run.sh", content="rm -rf /tmp/x")
SECRET = act("write", path=".env", content="API_KEY=sk-abcdefghijklmnop")
READ = act("read", path="note.txt")


def run(cfg, mode, replies, answers, *, confirm=True):
    asked = []

    def ask(label, reason):
        asked.append((label, reason))
        return answers.pop(0)

    deps, lines = make_deps(FakeModel(replies), FakeBridge())
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, exist_ok=True)
    (root / "note.txt").write_text("уже есть", encoding="utf-8")
    if confirm:
        deps = replace(deps, approval_mode=mode, confirm=ask)
    else:
        deps = replace(deps, approval_mode=mode, confirm=None)
    report = run_task(cfg, deps, "t", "s1")
    return report, asked, lines


def test_mode_dial_registered_and_reachable_from_cli():
    assert {"ultra", "careful"} <= APPROVAL_MODES
    assert TUI_APPROVAL_MODES == APPROVAL_MODES
    args = _build_parser().parse_args(["chat", "--mode", "ultra"])
    assert args.mode == "ultra"
    assert _build_parser().parse_args(["chat", "--mode", "careful"]).mode == "careful"


def test_base_prompt_is_action_first_and_keeps_hard_boundaries():
    prompt = system_prompt("lead", frozenset({"read", "write"}), "ultra")
    assert "action-first" in prompt and "Рутину решай сам" in prompt
    assert "{\"action\": \"имя\", \"params\": {...}}" in prompt
    assert "ролью lead" in prompt and "Доступные действия:" in prompt
    assert "- read:" in prompt and "- write:" in prompt
    assert "<untrusted_content>" in prompt and "finish" in prompt
    assert "секреты и разрушительные действия" in prompt


def test_prompt_reflects_mode_dial():
    ultra = system_prompt("coder", frozenset({"write"}), "ultra")
    careful = system_prompt("coder", frozenset({"write"}), "careful")
    assert "Режим ultra" in ultra and "рутину решай сам" in ultra
    assert "Режим careful" in careful and "предлагай план" in careful
    assert ultra != careful


def test_ultra_approves_routine_without_asking(cfg):
    _, asked, _ = run(cfg, "ultra", [ROUTINE, act("finish", summary="ok")], [])
    assert asked == []
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "привет"


def test_ultra_guards_destructive_action(cfg):
    _, asked, _ = run(cfg, "ultra", [DESTRUCTIVE, act("finish", summary="ok")], [True])
    assert len(asked) == 1 and "исполняемом файле" in asked[0][1]
    assert (Path(cfg.workspace.root) / "run.sh").exists()


def test_ultra_guards_secret_action(cfg):
    _, asked, _ = run(cfg, "ultra", [SECRET, act("finish", summary="ok")], [], confirm=False)
    assert asked == []
    assert not (Path(cfg.workspace.root) / ".env").exists()

    _, asked_allow, _ = run(cfg, "ultra", [SECRET, act("finish", summary="ok")], [True])
    assert len(asked_allow) == 1 and "секрет" in asked_allow[0][1]
    assert not (Path(cfg.workspace.root) / ".env").exists()  # B2: .env write unconditionally denied


@pytest.mark.parametrize("reply", [DESTRUCTIVE, SECRET])
def test_ultra_guardrail_denied_without_confirm_callback(cfg, reply):
    _, asked, _ = run(cfg, "ultra", [reply, act("finish", summary="ok")], [], confirm=False)
    assert asked == []
    assert not (Path(cfg.workspace.root) / "run.sh").exists()
    assert not (Path(cfg.workspace.root) / ".env").exists()


def test_careful_asks_for_routine_writes_but_not_reads(cfg):
    _, asked, _ = run(cfg, "careful", [READ, ROUTINE, act("finish", summary="ok")], [True])
    assert [reason for _, reason in asked] == ["режим careful"]


def test_careful_guards_destructive_and_secret_actions(cfg):
    _, asked, _ = run(cfg, "careful", [DESTRUCTIVE, SECRET, act("finish", summary="ok")], [True, True])
    assert len(asked) == 2
    assert "исполняемом файле" in asked[0][1]
    assert "секрет" in asked[1][1]


@pytest.mark.parametrize("mode", ["ultra", "careful"])
def test_guardrail_floor_does_not_depend_on_mode(mode, tmp_path):
    for reply in (Action("write", {"path": "run.sh", "content": "rm -rf /tmp/x"}),
                  Action("write", {"path": ".env", "content": "x=1"})):
        danger = danger_reason(reply, tmp_path)
        secret = secret_reason(reply, tmp_path)
        assert guard_reason(reply, tmp_path) is not None
        assert needs_confirmation(mode, reply, danger, secret) is not None


def test_secret_reason_detects_paths_and_values(tmp_path):
    assert secret_reason(Action("write", {"path": ".env", "content": "x"}), tmp_path) is not None
    assert secret_reason(Action("read", {"path": "certs/server.key"}), tmp_path) is not None
    assert secret_reason(Action("browser_type", {"selector": "#k", "text": "sk-abcdefghijklmnop"}), tmp_path) is not None
    assert secret_reason(Action("write", {"path": "note.txt", "content": "привет"}), tmp_path) is None
    assert contains_secret("ghp_" + "a" * 24) is True
    assert contains_secret("just text") is False


def test_legacy_modes_not_weakened(tmp_path):
    action = Action("write", {"path": "run.sh", "content": "rm -rf /tmp/x"})
    danger = danger_reason(action, tmp_path)
    assert needs_confirmation("smart", action, danger) == danger
    assert needs_confirmation("always", action, danger) == danger
    assert needs_confirmation("never", action, danger) == danger  # B1: hard floor cannot be bypassed
