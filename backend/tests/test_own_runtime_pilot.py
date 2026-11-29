"""L8-OWN-HARNESS: пилот 10 задач opencode против своего рантайма, честный отказ, поколение 2."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from swarmdeck.services.own_runtime_pilot import (
    DEFAULT_MODEL,
    DEFAULT_MODEL_V1,
    PILOT_TASKS_COUNT,
    Attempt,
    HttpPilotExecutor,
    LocalPilotExecutor,
    PilotUnavailable,
    ScriptedExecutor,
    build_http_executor,
    generation_two,
    main,
    recommend_default,
    run_pilot,
    summarize_attempts,
    ten_tasks,
)


def test_ten_tasks_are_small_and_unique():
    tasks = ten_tasks()
    assert len(tasks) == PILOT_TASKS_COUNT == 10
    assert len({t.task_id for t in tasks}) == 10
    assert {t.task_class for t in tasks} == {"roy/small-file-fix"}
    assert {t.kind for t in tasks} == {"single_file_edit", "test_run", "docstring"}


def test_generation_two_model_is_new_default():
    assert DEFAULT_MODEL == "own/gpt-6.1-sol"
    assert DEFAULT_MODEL_V1 != DEFAULT_MODEL


def test_no_executor_is_honest_refusal():
    with pytest.raises(PilotUnavailable, match="фиктивные результаты не создаются"):
        run_pilot(None)


def test_scripted_pilot_runs_ten_tasks_both_modes():
    report = run_pilot(ScriptedExecutor(), source="scripted")
    assert report.source == "scripted"
    assert len(report.attempts) == 20
    assert {(a.task_id, a.mode) for a in report.attempts} == {
        (t.task_id, m) for t in ten_tasks() for m in ("opencode", "in-process")
    }
    assert report.ready is True
    assert report.model == DEFAULT_MODEL
    assert report.comparison["opencode"]["pass_at_1"] == 1.0
    assert report.comparison["in-process"]["pass_at_1"] == 1.0


def test_comparison_has_numbers_for_all_metrics():
    report = run_pilot(ScriptedExecutor(), source="scripted")
    opencode = report.comparison["opencode"]
    own = report.comparison["in-process"]
    for summary in (opencode, own):
        assert summary["tasks"] == 10
        assert summary["pass_at_1"] == 1.0
        assert summary["tokens_in_total"] in (1000, 1200)
        assert isinstance(summary["wall_clock_avg_sec"], float)
        assert isinstance(summary["peak_mem_avg_bytes"], int)
    assert report.comparison["delta"]["pass_at_1"] == 0.0
    assert report.comparison["in-process"]["jev_ask_calls"] == 10
    assert report.comparison["opencode"]["jev_ask_calls"] == 0


def test_unknown_tokens_and_cost_stay_none():
    attempts = (
        Attempt("t1", "opencode", "m", True, None, None, None, 0.2, 100),
        Attempt("t2", "opencode", "m", True, 10, 5, Decimal("0.01"), 0.3, 120),
    )
    summary = summarize_attempts(attempts)
    assert summary["tokens_in_total"] is None
    assert summary["tokens_out_total"] is None
    assert summary["cost_usd"] is None
    assert summary["tokens_unknown_tasks"] == 1
    assert summary["pass_at_1"] == 1.0


def test_recommend_default_is_data_driven():
    base = {
        "opencode": {"pass_at_1": 1.0, "wall_clock_avg_sec": 0.5, "peak_mem_avg_bytes": 100, "cost_usd": Decimal("0.01")},
        "in-process": {"pass_at_1": 1.0, "wall_clock_avg_sec": 0.9, "peak_mem_avg_bytes": 200, "cost_usd": Decimal("0.02")},
    }
    assert recommend_default(base) == "opencode"
    better = {
        "opencode": {"pass_at_1": 0.8, "wall_clock_avg_sec": 0.5, "peak_mem_avg_bytes": 100, "cost_usd": Decimal("0.01")},
        "in-process": {"pass_at_1": 1.0, "wall_clock_avg_sec": 0.4, "peak_mem_avg_bytes": 90, "cost_usd": Decimal("0.009")},
    }
    assert recommend_default(better) == "in-process"
    worse_pass = {
        "opencode": {"pass_at_1": 1.0, "wall_clock_avg_sec": 0.5, "peak_mem_avg_bytes": 100, "cost_usd": Decimal("0.01")},
        "in-process": {"pass_at_1": 0.7, "wall_clock_avg_sec": 0.1, "peak_mem_avg_bytes": 10, "cost_usd": Decimal("0.001")},
    }
    assert recommend_default(worse_pass) == "opencode"


def test_local_executor_runs_real_own_loop():
    task = ten_tasks()[0]
    attempt = LocalPilotExecutor().run(task, mode="in-process", model=DEFAULT_MODEL)
    assert attempt.solved is True
    assert attempt.jev_calls == 1
    assert attempt.tokens_in > 0
    assert attempt.peak_mem_bytes > 0
    assert attempt.wall_sec >= 0
    assert "local-scripted" in attempt.detail


def test_local_pilot_full_ten_tasks_has_real_numbers(tmp_path):
    report = run_pilot(LocalPilotExecutor(), generation=1, source=LocalPilotExecutor.source)
    assert report.ready is True
    assert len(report.attempts) == 20
    own = report.comparison["in-process"]
    base = report.comparison["opencode"]
    assert own["pass_at_1"] == 1.0 and base["pass_at_1"] == 1.0
    assert own["jev_ask_calls"] == 10
    assert own["wall_clock_avg_sec"] >= 0
    assert base["wall_clock_avg_sec"] >= 0
    assert own["peak_mem_avg_bytes"] > 0 and base["peak_mem_avg_bytes"] > 0
    out = tmp_path / "pilot.json"
    out.write_text(json.dumps(report.to_dict(), ensure_ascii=False), encoding="utf-8")
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["source"] == "local-scripted"
    assert data["recommended_default"] in ("opencode", "in-process")


def test_generation_two_uses_new_default():
    report = generation_two(ScriptedExecutor())
    assert report.generation == 2
    assert report.model == "own/gpt-6.1-sol"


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

    def complete(self, _messages):
        if self.fail:
            raise RuntimeError("модель не ответила")
        return self.reply


class _FakePrice:
    input_usd_per_mtok = 1.0
    output_usd_per_mtok = 2.0


def test_http_executor_keeps_unknown_usage():
    executor = HttpPilotExecutor(_FakeClient(_FakeReply("x", usage_known=False)), _FakePrice())
    attempt = executor.run(ten_tasks()[0], mode="opencode", model="m")
    assert attempt.cost_usd is None
    assert attempt.tokens_in is None


def test_http_executor_honest_failure():
    executor = HttpPilotExecutor(_FakeClient(_FakeReply(""), fail=True), _FakePrice())
    with pytest.raises(PilotUnavailable, match="pilot: модель не ответила"):
        executor.run(ten_tasks()[0], mode="in-process", model="m")


def test_cli_writes_json_with_numbers(tmp_path, capsys):
    out = tmp_path / "pilot.json"
    assert main(["--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["source"] == "local-scripted"
    assert len(data["attempts"]) == 20
    assert data["model"] == DEFAULT_MODEL
    assert "pass@1" in capsys.readouterr().out


def test_compare_modes_rejects_unknown_mode():
    with pytest.raises(ValueError, match="неизвестный путь"):
        LocalPilotExecutor().run(ten_tasks()[0], mode="unknown", model="m")
    assert callable(build_http_executor)
