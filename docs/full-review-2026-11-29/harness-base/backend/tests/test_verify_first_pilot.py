"""Пилот verify-first: 5 задач одного класса, сравнение pipeline/single,
честный отказ без модели и поколение 2 на own/gpt-6.1-sol.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from swarmdeck.services import verify_first_pilot as pilot
from swarmdeck.services.verify_first_pilot import (
    DEFAULT_MODEL,
    DEFAULT_MODEL_V1,
    PILOT_TASK_CLASS,
    PILOT_TASKS_COUNT,
    Attempt,
    HttpPilotExecutor,
    PilotUnavailable,
    ScriptedExecutor,
    build_http_executor,
    compare_modes,
    five_tasks,
    generation_two,
    main,
    run_pilot,
    summarize_attempts,
)


def test_five_tasks_are_one_class():
    tasks = five_tasks()
    assert len(tasks) == PILOT_TASKS_COUNT == 5
    assert {task.task_class for task in tasks} == {PILOT_TASK_CLASS}
    assert len({task.task_id for task in tasks}) == 5


def test_default_model_changed_for_generation_two():
    assert DEFAULT_MODEL == "own/gpt-6.1-sol"
    assert DEFAULT_MODEL_V1 != DEFAULT_MODEL


def test_no_executor_is_honest_refusal():
    with pytest.raises(PilotUnavailable, match="фиктивные результаты не создаются"):
        run_pilot(None)


def test_scripted_pilot_runs_each_task_in_both_modes():
    report = run_pilot(ScriptedExecutor(), source="scripted")
    assert report.source == "scripted"
    assert report.model == DEFAULT_MODEL
    assert report.generation == 1
    assert len(report.attempts) == 10
    assert {(a.task_id, a.mode) for a in report.attempts} == {
        (task.task_id, mode) for task in five_tasks() for mode in ("single", "pipeline")
    }
    assert report.ready is True
    payload = report.to_dict()
    assert payload["comparison"]["single"]["pass_at_1"] == 1.0
    assert payload["comparison"]["pipeline"]["pass_at_1"] == 1.0


def test_comparison_has_pass1_tokens_cost_and_wallclock():
    report = run_pilot(ScriptedExecutor(), source="scripted")
    single = report.comparison["single"]
    pipeline = report.comparison["pipeline"]
    assert single["tasks"] == pipeline["tasks"] == 5
    assert single["tokens_in_total"] == 500
    assert pipeline["tokens_in_total"] == 600
    assert single["cost_usd"] == Decimal("0.00155")
    assert pipeline["cost_usd"] == Decimal("0.00210")
    assert single["wall_clock_avg_sec"] == 0.6
    assert pipeline["wall_clock_avg_sec"] == 0.9
    assert report.comparison["delta"]["cost_usd"] == Decimal("0.00055")
    assert report.comparison["delta"]["wall_clock_avg_sec"] == 0.3


def test_generation_two_uses_new_default_and_keeps_generation():
    report = generation_two(ScriptedExecutor())
    assert report.generation == 2
    assert report.model == "own/gpt-6.1-sol"
    assert report.comparison["single"]["tasks"] == 5


def test_unknown_tokens_and_cost_stay_none():
    attempts = (
        Attempt("t1", "single", "m", True, None, None, None, 0.2),
        Attempt("t2", "single", "m", True, 10, 5, Decimal("0.01"), 0.3),
    )
    summary = summarize_attempts(attempts)
    assert summary["tokens_in_total"] is None
    assert summary["tokens_out_total"] is None
    assert summary["cost_usd"] is None
    assert summary["tokens_unknown_tasks"] == 1
    assert summary["cost_unknown_tasks"] == 1
    assert summary["pass_at_1"] == 1.0


def test_unsolved_task_lowers_pass_at_1():
    attempts = (
        Attempt("t1", "single", "m", True, 1, 1, Decimal("0.01"), 0.2),
        Attempt("t2", "single", "m", False, 1, 1, Decimal("0.01"), 0.2),
    )
    assert summarize_attempts(attempts)["pass_at_1"] == 0.5
    assert compare_modes(attempts)["checks_passed"] is False


def test_scripted_executor_can_mark_single_mode_unsolved():
    report = run_pilot(
        ScriptedExecutor(solved={"guard-fix-02:single": False}),
        source="scripted",
    )
    assert report.comparison["single"]["pass_at_1"] == 0.8
    assert report.comparison["pipeline"]["pass_at_1"] == 1.0
    assert report.comparison["delta"]["pass_at_1"] == 0.2


class _FakeReply:
    def __init__(self, text: str, usage_known: bool = True) -> None:
        self.text = text
        self.input_tokens = 100
        self.output_tokens = 50
        self.usage_known = usage_known


class _FakeClient:
    def __init__(self, reply: _FakeReply, fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.prompts: list[list[dict[str, str]]] = []

    def complete(self, messages):
        self.prompts.append(messages)
        if self.fail:
            raise RuntimeError("модель не ответила")
        return self.reply


class _FakePrice:
    input_usd_per_mtok = 1.0
    output_usd_per_mtok = 2.0


def test_http_executor_grades_markers_and_keeps_unknown_usage():
    client = _FakeClient(_FakeReply("check_none\nreturn x", usage_known=False))
    executor = HttpPilotExecutor(client, _FakePrice())
    attempt = executor.run(five_tasks()[0], mode="single", model="m")
    assert attempt.solved is True
    assert attempt.cost_usd is None
    assert attempt.tokens_in is None
    assert attempt.wall_sec >= 0


def test_http_executor_uses_pipeline_instructions_and_cost():
    client = _FakeClient(_FakeReply("check_none return x"))
    executor = HttpPilotExecutor(client, _FakePrice())
    attempt = executor.run(five_tasks()[0], mode="pipeline", model="m")
    assert "локализуй" in client.prompts[0][0]["content"]
    assert attempt.solved is True
    assert attempt.cost_usd == Decimal("0.0002")


def test_http_executor_reports_honest_model_failure():
    client = _FakeClient(_FakeReply(""), fail=True)
    executor = HttpPilotExecutor(client, _FakePrice())
    with pytest.raises(PilotUnavailable, match="pilot: модель не ответила"):
        executor.run(five_tasks()[0], mode="single", model="m")


def test_cli_writes_json_and_refuses_without_executor(monkeypatch, tmp_path):
    out = tmp_path / "pilot.json"
    assert main(["--out", str(out), "--scripted"]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["source"] == "scripted"
    assert len(data["attempts"]) == 10
    assert data["model"] == DEFAULT_MODEL

    def refuse(_config):
        raise PilotUnavailable("нет модели")

    monkeypatch.setattr(pilot, "build_http_executor", refuse)
    bad = tmp_path / "bad.json"
    assert main(["--out", str(bad)]) == 2
    assert not bad.exists()


def test_build_http_executor_is_wired_to_harness_config():
    executor = build_http_executor(None)
    assert isinstance(executor, HttpPilotExecutor)
