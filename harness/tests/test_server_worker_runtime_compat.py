"""Совместимость runtime, от которой зависит серверный worker после интеграции.

Конфликт интеграции H-SERVER-WORKER показал расхождение двух сторон: в LIVE обновлён
approval-gate (`harness.safety`), но вызовы из `harness.loop` остались старыми — промпт не знал
режима, секреты не попадали в подтверждение, `Deps` не принимал `session_factory`. Worker
запускает задачи именно через этот цикл, поэтому расхождение ломает реальный путь задачи,
а не только отдельные тесты. Здесь проверяется сама проводка, без подмены runtime.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_deps
from harness.loop import run_task, system_prompt
from harness.session import Session

SECRET = act("write", path=".env", content="API_KEY=sk-abcdefghijklmnop")
ROUTINE = act("write", path="note.txt", content="привет")


def _run(cfg, mode, replies, *, confirm):
    asked = []

    def ask(label, reason):
        asked.append(reason)
        return confirm

    deps, _ = make_deps(FakeModel(replies), FakeBridge())
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    deps = replace(deps, approval_mode=mode, confirm=ask)
    return run_task(cfg, deps, "t", "compat-session"), asked


def test_system_prompt_takes_mode_and_keeps_secret_floor():
    ultra = system_prompt("coder", frozenset({"write"}), "ultra")
    careful = system_prompt("coder", frozenset({"write"}), "careful")
    assert "Режим ultra" in ultra and "рутину решай сам" in ultra
    assert "Режим careful" in careful and "предлагай план" in careful
    assert ultra != careful
    assert "action-first" in ultra and "Рутину решай сам" in ultra
    assert "{\"action\": \"имя\", \"params\": {...}}" in ultra
    assert "секреты и разрушительные действия" in ultra
    assert "секреты и разрушительные действия" in careful
    assert system_prompt("coder", frozenset({"write"})) == system_prompt("coder", frozenset({"write"}), "smart")


def test_secret_action_is_confirmed_even_in_ultra(cfg):
    _, asked = _run(cfg, "ultra", [SECRET, act("finish", summary="ok")], confirm=True)
    assert len(asked) == 1 and "секрет" in asked[0]
    assert not (Path(cfg.workspace.root) / ".env").exists()  # B2: .env write unconditionally denied


def test_secret_action_without_confirm_callback_is_not_executed(cfg):
    deps, _ = make_deps(FakeModel([SECRET, act("finish", summary="ok")]), FakeBridge())
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    deps = replace(deps, approval_mode="ultra", confirm=None)
    run_task(cfg, deps, "t", "compat-denied")
    assert not (Path(cfg.workspace.root) / ".env").exists()


def test_ultra_does_not_ask_for_routine_write(cfg):
    _, asked = _run(cfg, "ultra", [ROUTINE, act("finish", summary="ok")], confirm=True)
    assert asked == []
    assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "привет"


def test_run_task_uses_injected_session_factory(cfg):
    calls = []

    def factory(base: Path, session_id: str) -> Session:
        calls.append((base, session_id))
        return Session(base, session_id)

    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    deps = replace(deps, session_factory=factory)
    run_task(cfg, deps, "t", "compat-session")
    assert len(calls) == 1
    assert calls[0][1] == "compat-session"
