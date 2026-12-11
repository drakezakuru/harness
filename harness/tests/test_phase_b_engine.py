"""Фаза B (0.1.4.0): цикловые guard'ы и протокольные тексты.

S135-16 повтор пустого ответа до первого part, S135-17 повтор действий, S139-12
truncated-write guard, S139-11 no-progress, S133-05 тексты финального хода,
S139-10 канал system-reminder, S134-11 классификация лимита вывода, S139-06 todo-план.
"""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.cycle_protocol import FINAL_TURN_ACTION_REJECT_TEXT
from sqwidix.loop import (
    MUTATING_ACTIONS,
    PLAN_STATE_TOOLS,
    SYSTEM_REMINDER_PREFIX,
    TODO_STALE_STEPS,
    classify_output_limit,
    intended_action,
    run_task,
)
from sqwidix.model import ModelReply
from sqwidix.subagent_registry import default_registry


def _journal(cfg, sid: str = "s1") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _rows(cfg, kind: str) -> list[dict]:
    return [row for row in _journal(cfg) if row.get("kind") == kind]


def _quiet(**limits) -> dict:
    """Лимиты, убирающие прочие цикловые guard'ы с пути проверяемого."""
    base = {"repeated_actions": 10, "no_progress_steps": 40}
    base.update(limits)
    return base


def _workspace(cfg) -> Path:
    root = Path(cfg.workspace.root)
    root.mkdir(parents=True, exist_ok=True)
    return root


# --- чистые функции --------------------------------------------------------------------------------------
def test_classify_output_limit_names_what_the_limit_cut():
    assert classify_output_limit('{"action":"finish","summary":"x"}', "length") == "partial"
    assert classify_output_limit("", "length") == "empty"
    assert classify_output_limit("<think>только рассуждение</think>", "length") == "reasoning"
    assert classify_output_limit("", "length", had_reasoning=True) == "reasoning"
    assert classify_output_limit("любой текст", "stop") is None
    assert classify_output_limit("", None) is None


def test_intended_action_reads_a_cut_reply_without_parsing_it():
    cut = '{"action": "write", "params": {"path": "a.txt", "content": "не закрыт'
    assert intended_action(cut) == "write"
    assert intended_action("{{ не json") is None
    assert MUTATING_ACTIONS == frozenset({"write", "str_replace", "edit"})


# --- S139-12: мутирующее действие, обрезанное лимитом вывода -------------------------------
def test_a_mutating_action_cut_by_the_output_limit_is_never_executed(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet())
    root = _workspace(cfg)
    valid_json = act("write", path="half.txt", content="x" * 10)  # JSON цел, но провайдер оборвал вывод
    unclosed = '{"action": "write", "params": {"path": "half2.txt", "content": "открыт'
    model = FakeModel([
        ModelReply(valid_json, 10, 5, finish_reason="length"),
        ModelReply(unclosed, 10, 5, finish_reason="length"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish"
    assert not (root / "half.txt").exists() and not (root / "half2.txt").exists()
    errors = _rows(cfg, "protocol_error")
    assert [row["code"] for row in errors] == ["truncated_write", "truncated_write"]
    assert [row["intended_action"] for row in errors] == ["write", "write"]
    for correction in (model.calls[1][-1]["content"], model.calls[2][-1]["content"]):
        assert "запись не выполнена" in correction  # JSON не чинится
        assert "разбей остаток" in correction  # S133-05: инструкция при обрыве по length
    assert report.output_limit_class == "partial"  # S134-11: факт для журнала, не новый лимит


# --- S135-17: повтор одного и того же действия ----------------------------------------------
def test_identical_consecutive_actions_raise_a_separate_notice_at_the_threshold(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet(repeated_actions=3))
    _workspace(cfg)
    model = FakeModel([
        act("write", path="a.txt", content="1"),
        act("read", path="a.txt"), act("read", path="a.txt"), act("read", path="a.txt"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish"
    assert [(row["action"], row["count"]) for row in _rows(cfg, "repeated_action")] == [("read", 3)]
    assert "Повтор одного и того же действия read 3 раз" in model.calls[4][-1]["content"]


def test_a_changed_action_restarts_the_repetition_count(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet(repeated_actions=3))
    _workspace(cfg)
    model = FakeModel([
        act("write", path="a.txt", content="1"),
        act("read", path="a.txt"), act("read", path="a.txt"),
        act("write", path="b.txt", content="2"),
        act("read", path="a.txt"), act("read", path="a.txt"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish"
    assert _rows(cfg, "repeated_action") == []


# --- S139-11: no-progress (только корень) ---------------------------------------------------
def test_root_stops_after_a_configured_no_progress_streak(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet(no_progress_steps=3))
    _workspace(cfg)
    model = FakeModel([act("read", path="missing.txt")] * 4
                      + [act("finish", summary="ничего не менялось", partial=True)])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "no_progress" and report.partial is True
    assert report.no_progress_streak >= 3
    assert report.steps == 5  # 4 шага без прогресса + финальный ход


# --- S133-05: тексты финального хода --------------------------------------------------------
def test_final_turn_tells_the_model_that_tools_are_closed(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet(steps=1))
    root = _workspace(cfg)
    model = FakeModel([
        act("write", path="a.txt", content="1"),
        act("write", path="b.txt", content="финальный ход пытается исполнить инструмент"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "steps" and report.partial is True
    prompt = model.calls[1][-1]["content"]
    assert "ФИНАЛЬНЫЙ ХОД" in prompt and "инструменты больше не исполняются" in prompt
    assert "что сделано, что осталось" in prompt
    assert not (root / "b.txt").exists()
    transcript = [json.loads(line) for line in
                  (Path(cfg.session.dir) / "s1" / "transcript.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(row.get("content") == FINAL_TURN_ACTION_REJECT_TEXT for row in transcript)


# --- S139-10: канал system-reminder ---------------------------------------------------------
def test_system_reminder_is_a_separate_observation_that_does_not_spend_a_step(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet(steps=5))
    _workspace(cfg)
    model = FakeModel([
        act("write", path="a.txt", content="1"),
        act("write", path="b.txt", content="2"),
        act("write", path="c.txt", content="3"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish" and report.steps == 4  # reminder шаг не тратит
    reminders = _rows(cfg, "system_reminder")
    assert [row["reminder"] for row in reminders] == ["budget"]
    assert reminders[0]["spends_step"] is False
    assert "Остаток бюджета: шагов 2" in reminders[0]["text"]
    assert "Стиль:" in reminders[0]["text"]
    assert model.calls[3][-1]["content"].startswith(SYSTEM_REMINDER_PREFIX)


# --- S139-06: todo-план --------------------------------------------------------------------
def test_stale_todo_list_is_reminded_once_per_cadence(tmp_path):
    cfg = make_config(tmp_path, limits=_quiet())
    _workspace(cfg)
    todo = act("todo_write", items=[{"content": "шаг 1", "status": "pending", "priority": "high"}])
    model = FakeModel([todo]
                      + [act("write", path=f"p{i}.txt", content=str(i)) for i in range(TODO_STALE_STEPS)]
                      + [act("finish", summary="готово")])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish"
    writes = _rows(cfg, "todo_write")
    assert len(writes) == 1 and writes[0]["items"] == 1
    reminders = _rows(cfg, "system_reminder")
    assert [row["reminder"] for row in reminders] == ["todo_stale"]
    assert f"не обновлялся {TODO_STALE_STEPS} шагов" in reminders[0]["text"]


def test_root_gets_plan_state_tools_without_touching_the_frozen_roles_manifest():
    """Манифест ролей заморожен guard'ом: plan-state инструменты выдаются корню в loop.py."""
    assert {"todo_write", "todo_read", "stage_start", "stage_finish", "ask_user"} <= PLAN_STATE_TOOLS
    assert "todo_write" not in default_registry().allowed_tools("coder", is_root=True)


# --- S135-16: расход пустой попытки агрегируется -------------------------------------------
def test_usage_of_an_empty_attempt_is_aggregated_not_dropped(tmp_path):
    cfg = make_config(tmp_path)
    _workspace(cfg)
    model = FakeModel([
        ModelReply("", 7, 3, finish_reason="stop"),
        act("finish", summary="готово"),
    ])
    deps, _ = make_deps(model, FakeBridge())

    report = run_task(cfg, deps, "t", "s1")

    assert report.stop_reason == "finish" and report.empty_replies == 1
    assert (report.empty_reply_tokens_in, report.empty_reply_tokens_out) == (7, 3)
    assert [row["code"] for row in _rows(cfg, "empty_reply")] == ["empty_reply"]
