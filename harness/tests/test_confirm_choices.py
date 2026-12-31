"""S133-03/A1-Z2: выбор once/always/reject в CLI/TUI, bool-совместимость и журнал."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.cli import _confirm_callback
from sqwidix.loop import run_task
from sqwidix.saved_approvals import (
    CHOICE_ALWAYS,
    CHOICE_ONCE,
    CHOICE_REJECT,
    CHOICE_SESSION,
    CONFIRM_PROMPT,
    normalize_choice,
    parse_confirm_choice,
)
from sqwidix.tui.chat_repl import _confirm_with


class _Stdin:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class _Env:
    """Минимальный env CLI: только stdin/err/input_fn, которые нужны колбэку."""

    def __init__(self, answers=(), tty: bool = True) -> None:
        self.stdin = _Stdin(tty)
        self.errors: list[str] = []
        self.prompts: list[str] = []
        self._answers = list(answers)

    def input_fn(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise EOFError
        return self._answers.pop(0)

    def err(self, text: str) -> None:
        self.errors.append(text)


def run_with(cfg, replies, *, mode: str = "careful", confirm=None, confirm_action=None,
             non_interactive: bool = False, session_id: str = "s1"):
    deps, lines = make_deps(FakeModel(replies), FakeBridge())
    deps = replace(deps, approval_mode=mode, confirm=confirm, confirm_action=confirm_action,
                   non_interactive=non_interactive)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    return run_task(cfg, deps, "t", session_id), lines


def session_records(cfg, session_id: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / session_id / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- ответы и старый bool ---


@pytest.mark.parametrize(("answer", "expected"), [
    ("o", CHOICE_ONCE), ("once", CHOICE_ONCE), ("y", CHOICE_ONCE), ("yes", CHOICE_ONCE),
    ("д", CHOICE_ONCE), ("да", CHOICE_ONCE), ("1", CHOICE_ONCE),
    ("a", CHOICE_ALWAYS), ("always", CHOICE_ALWAYS), ("всегда", CHOICE_ALWAYS), ("2", CHOICE_ALWAYS),
    ("r", CHOICE_REJECT), ("reject", CHOICE_REJECT), ("отклонить", CHOICE_REJECT),
    ("s", CHOICE_SESSION), ("session", CHOICE_SESSION),
    ("n", None), ("no", None), ("", None), ("мусор", None),
    (True, CHOICE_ONCE), (False, None), (None, None),
])
def test_choice_answers(answer, expected) -> None:
    assert normalize_choice(answer) == expected
    if isinstance(answer, str):
        assert parse_confirm_choice(answer) == expected


def test_cli_callback_offers_o_a_r_and_keeps_y() -> None:
    for answer, expected in (("o", CHOICE_ONCE), ("a", CHOICE_ALWAYS), ("r", CHOICE_REJECT),
                             ("y", True), ("да", True), ("n", False), ("", False)):
        env = _Env([answer])
        confirm = _confirm_callback(env)
        assert confirm("write note.txt", "режим careful") == expected
        assert env.prompts == [CONFIRM_PROMPT]
        assert env.errors and "Подтвердите действие" in env.errors[0]


@pytest.mark.parametrize("surface", ["cli", "tui"])
def test_session_scope_is_visible_and_not_reused_for_another_path(tmp_path, surface):
    cfg = make_config(tmp_path)
    env = _Env(["s", "n"])
    confirm = _confirm_callback(env) if surface == "cli" else _confirm_with(env.input_fn, env.err)
    _, lines = run_with(cfg, [act("write", path="note.txt", content="first"),
                              act("write", path="note.txt", content="second"),
                              act("write", path="other.txt", content="unapproved"),
                              act("finish", summary="ok")], confirm=confirm)
    assert len(env.prompts) == 2 and all("s=на сеанс" in p and "ресурс" in p for p in env.prompts)
    assert "note.txt" in env.errors[0] and "other.txt" in env.errors[1]
    assert any("допуск" in line and "сеанс" in line and "note.txt" in line for line in lines)
    assert not any("second" in line for line in lines)
    assert (Path(cfg.workspace.root) / "note.txt").read_text() == "second"
    assert not (Path(cfg.workspace.root) / "other.txt").exists()
    assert not (Path(cfg.workspace.root) / ".harness/approvals.json").exists()


def test_session_request_cannot_hide_a_human_only_question(tmp_path):
    cfg = make_config(tmp_path, approvals={"human_only": ["write"]})
    env = _Env(["s", "n"])
    _, lines = run_with(cfg, [act("write", path="note.txt", content="first"),
                              act("write", path="note.txt", content="second"),
                              act("finish", summary="ok")], confirm=_confirm_callback(env))
    assert len(env.prompts) == 2
    assert any("только на один раз" in line and "не сохранено" in line for line in lines)
    assert (Path(cfg.workspace.root) / "note.txt").read_text() == "first"


def test_cli_callback_does_not_ask_without_a_tty() -> None:
    env = _Env(["a"], tty=False)
    assert _confirm_callback(env)("write note.txt", "режим careful") is False
    assert env.prompts == [] and env.errors == []


def test_cli_callback_eof_is_a_refusal() -> None:
    env = _Env([])
    assert _confirm_callback(env)("write note.txt", "режим careful") is False


def test_tui_callback_offers_the_same_menu() -> None:
    out: list[str] = []
    inputs = ["a", "o", "r", "y", "да", "n"]
    confirm = _confirm_with(lambda prompt: inputs.pop(0), out.append)
    assert confirm("write note.txt", "режим careful") == CHOICE_ALWAYS
    assert confirm("write note.txt", "режим careful") == CHOICE_ONCE
    assert confirm("write note.txt", "режим careful") == CHOICE_REJECT
    assert confirm("write note.txt", "режим careful") is True  # старый bool-ответ "y"
    assert confirm("write note.txt", "режим careful") is True  # "да"
    assert confirm("write note.txt", "режим careful") is False
    assert out and "требуется подтверждение" in out[0]


def test_tui_callback_eof_is_a_refusal() -> None:
    def eof(prompt: str) -> str:
        raise EOFError

    assert _confirm_with(eof, lambda text: None)("write note.txt", "режим careful") is False


def test_legacy_bool_true_is_once_and_is_not_persisted(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    asked: list[str] = []

    def confirm(label: str, reason: str) -> bool:
        asked.append(label)
        return True

    report, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="a"), act("write", path="note.txt", content="b"),
         act("finish", summary="ok")],
        confirm=confirm,
    )
    assert report.stop_reason == "finish"
    assert len(asked) == 2, "bool True — только текущий вызов, не always"
    assert not (Path(cfg.workspace.root) / ".harness" / "approvals.json").exists()


def test_legacy_bool_false_only_refuses_the_current_action(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    asked: list[str] = []

    def confirm(label: str, reason: str) -> bool:
        asked.append(label)
        return False

    report, _ = run_with(
        cfg,
        [act("write", path="a.txt", content="a"), act("write", path="b.txt", content="b"),
         act("finish", summary="ok")],
        confirm=confirm,
    )
    assert report.stop_reason == "finish"
    assert len(asked) == 2, "bool False не включает reject сессии"
    assert not (Path(cfg.workspace.root) / "a.txt").exists()


def test_confirm_action_bool_adapter_still_works(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    seen: list[str] = []

    def confirm_action(action, label: str, reason: str) -> bool:
        seen.append(label)
        return True

    report, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        confirm_action=confirm_action,
    )
    assert report.stop_reason == "finish"
    assert len(seen) == 1
    assert (Path(cfg.workspace.root) / "note.txt").exists()


def test_non_interactive_never_asks(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    calls: list[str] = []
    report, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        confirm=lambda label, reason: calls.append(label) or True,
        non_interactive=True,
    )
    assert report.stop_reason == "permission_required"
    assert calls == []
    assert not (Path(cfg.workspace.root) / "note.txt").exists()


# --- журнал сессии ---


def test_permission_policy_events_reach_the_session_journal(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, permissions={"rules": [
        {"action": "write", "resource": "path:blocked.txt", "effect": "deny"},
        {"action": "read", "resource": "path:note.txt", "effect": "allow"},
    ]})
    report, _ = run_with(
        cfg,
        [act("write", path="blocked.txt", content="secret-body"), act("finish", summary="ok")],
        mode="ultra",
    )
    assert report.stop_reason == "finish"
    records = session_records(cfg)
    kinds = [record.get("kind") for record in records]
    assert "permission_rule_loaded" in kinds
    assert "permission_denied" in kinds
    denied = next(record for record in records if record.get("kind") == "permission_denied")
    assert denied["action_type"] == "write" and denied["effect"] == "deny"
    assert "secret-body" not in json.dumps(records, ensure_ascii=False)


def test_saved_approval_events_reach_the_session_journal(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    report, _ = run_with(
        cfg,
        [act("write", path="note.txt", content="x"), act("finish", summary="ok")],
        confirm=lambda label, reason: "always",
    )
    assert report.stop_reason == "finish"
    records = session_records(cfg)
    saved = [record for record in records if record.get("kind") == "approval_saved"]
    assert saved and saved[0]["pattern"] == "note.txt"
    assert "content" not in saved[0]
    assert all(value != "x" for record in saved for value in record.values())
