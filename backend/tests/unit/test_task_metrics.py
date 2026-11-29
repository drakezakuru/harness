"""Метрики задач (services/task_metrics.py): чистые helpers без БД.

Класс задачи, режим single/multi, секунды координации (очередь + хендофф-ожидания) и производные
доли SQL-сводки (pass@1, success rate, цена решения, доля координации) с честным None.
"""

from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.services import task_metrics as tm
from swarmdeck.services import task_metrics_view as panel

NOW = datetime(2026, 11, 21, 12, 0, 0, tzinfo=UTC)


def ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


# --- класс задачи -----------------------------------------------------------------------------


def test_class_from_params_overrides_role():
    assert tm.task_class_of({"class": "code"}, "coder") == "code"
    assert tm.task_class_of({"class": "  research  "}, "finder") == "research"


def test_class_falls_back_to_role_on_missing_or_garbage():
    assert tm.task_class_of(None, "researcher") == "researcher"
    assert tm.task_class_of({}, "coder") == "coder"
    for garbage in ("", "   ", 42, None, ["code"], {"nested": 1}):
        assert tm.task_class_of({"class": garbage}, "coder") == "coder"


def test_class_is_bounded():
    assert tm.task_class_of({"class": "x" * 500}, "coder") == "x" * tm.CLASS_MAX_LEN


# --- режим ------------------------------------------------------------------------------------


def test_mode_single_without_children_multi_with():
    assert tm.mode_of(0) == "single"
    assert tm.mode_of(1) == "multi"
    assert tm.mode_of(7) == "multi"


# --- координация ------------------------------------------------------------------------------


def test_coordination_is_queue_plus_handoff_waits():
    seconds = tm.coordination_seconds(
        created_at=ago(120),
        finished_at=NOW,
        first_run_started_at=ago(100),  # 20 с в очереди
        waits=[(ago(90), ago(60)), (ago(40), ago(35))],  # 30 с + 5 с хендофф
    )
    assert seconds == pytest.approx(55.0)


def test_coordination_of_never_started_task_is_whole_wall():
    seconds = tm.coordination_seconds(
        created_at=ago(90), finished_at=NOW, first_run_started_at=None, waits=[]
    )
    assert seconds == pytest.approx(90.0)


def test_unsatisfied_wait_counts_until_finish():
    seconds = tm.coordination_seconds(
        created_at=ago(100),
        finished_at=NOW,
        first_run_started_at=ago(95),
        waits=[(ago(50), None)],
    )
    assert seconds == pytest.approx(55.0)  # 5 с очередь + 50 с открытого ожидания


def test_coordination_clamps_negative_and_caps_at_wall():
    negative = tm.coordination_seconds(
        created_at=ago(10),
        finished_at=NOW,
        first_run_started_at=ago(20),  # «запуск раньше создания» — не уходим в минус
        waits=[(ago(5), ago(50))],  # «удовлетворено раньше создания» — тоже
    )
    assert negative == 0.0
    capped = tm.coordination_seconds(
        created_at=ago(10),
        finished_at=NOW,
        first_run_started_at=ago(9),
        waits=[(ago(100), NOW)],  # ожидание длиннее жизни задачи
    )
    assert capped == pytest.approx(10.0)


def test_coordination_without_waits_is_queue_only():
    seconds = tm.coordination_seconds(
        created_at=ago(60), finished_at=NOW, first_run_started_at=ago(55), waits=[]
    )
    assert seconds == pytest.approx(5.0)


def test_coordination_counts_overlapping_waits_and_queue_once():
    assert tm.coordination_seconds(
        created_at=ago(100),
        finished_at=NOW,
        first_run_started_at=ago(80),
        waits=[(ago(20), ago(-10)), (ago(75), ago(50)), (ago(90), ago(70))],
    ) == pytest.approx(70.0)  # 50 с объединённого ожидания + 20 с в конце


def test_class_falls_back_for_non_object_json():
    assert tm.task_class_of(["legacy"], "coder") == "coder"


# --- производные доли SQL-сводки ---------------------------------------------------------------


def raw(**overrides):
    base = {
        "tasks": 4,
        "solved": 2,
        "failed": 1,
        "cancelled": 1,
        "first_attempts": 3,
        "solved_first": 2,
        "cost_known_tasks": 3,
        "cost_total_usd": 0.30,
        "tokens_in_total": 1500,
        "tokens_out_total": 300,
        "tokens_unknown_tasks": 1,
        "usage_calls_total": 3,
        "wall_clock_avg_sec": 75.0,
        "wall_clock_total_sec": 300.0,
        "coordination_avg_sec": 25.0,
        "coordination_total_sec": 100.0,
        "artifact_bytes_total": 2048,
        "steps_avg": 4.5,
        "steps_total": 18,
    }
    return {**base, **overrides}


def test_summarize_derives_pass_at_1_and_cost_per_solved():
    summary = tm.summarize(raw())
    assert summary["pass_at_1"] == round(2 / 3, 4)
    assert summary["success_rate"] == round(2 / 3, 4)  # отменённые не в знаменателе
    assert summary["cost_per_solved_usd"] == 0.15
    assert summary["cost_total_usd"] == 0.30
    assert summary["coordination_share"] == round(100 / 300, 4)
    assert summary["cost_unknown_tasks"] == 1
    assert summary["tokens_unknown_tasks"] == 1
    assert summary["artifact_bytes_total"] == 2048
    assert summary["steps_total"] == 18


def test_summarize_zero_denominators_are_none_not_zero():
    summary = tm.summarize(raw(
        tasks=0, solved=0, failed=0, cancelled=0, first_attempts=0, solved_first=0,
        cost_known_tasks=0, cost_total_usd=None, tokens_in_total=None, tokens_out_total=None,
        tokens_unknown_tasks=0, usage_calls_total=0, wall_clock_avg_sec=None,
        wall_clock_total_sec=0, coordination_avg_sec=None, coordination_total_sec=0,
        artifact_bytes_total=0, steps_avg=None, steps_total=0,
    ))
    for key in ("pass_at_1", "success_rate", "cost_total_usd", "cost_per_solved_usd",
                "coordination_share", "wall_clock_avg_sec", "coordination_avg_sec",
                "tokens_in_total", "tokens_out_total", "steps_avg"):
        assert summary[key] is None, key


def test_summarize_unknown_cost_is_not_faked_as_zero():
    summary = tm.summarize(raw(cost_known_tasks=2, cost_total_usd=None))
    assert summary["cost_total_usd"] is None
    assert summary["cost_per_solved_usd"] is None
    assert summary["cost_unknown_tasks"] == 2


def test_summarize_no_solved_tasks_has_no_cost_per_solved():
    summary = tm.summarize(raw(solved=0, solved_first=0, failed=2, cost_total_usd=0.5))
    assert summary["cost_per_solved_usd"] is None
    assert summary["cost_total_usd"] == 0.5  # потраченное не прячется
    assert summary["pass_at_1"] == 0.0


# --- срезы для панели -------------------------------------------------------------------------


def test_groupings_cover_class_model_and_mode():
    assert set(tm.GROUPINGS) == {"class", "model", "class_mode", "class_model"}


def test_summarize_exposes_every_panel_number():
    summary = tm.summarize(raw())
    for key in (
        "pass_at_1", "success_rate", "cost_total_usd", "cost_per_solved_usd",
        "tokens_in_total", "tokens_out_total", "wall_clock_avg_sec",
        "coordination_avg_sec", "coordination_share", "artifact_bytes_total", "steps_avg",
    ):
        assert key in summary, key


def test_compare_modes_pairs_single_and_multi_on_one_class():
    rows = [
        {"task_class": "code", "mode": "single", **tm.summarize(raw(
            tasks=3, solved=1, first_attempts=3, solved_first=1, cost_known_tasks=3,
            tokens_unknown_tasks=0,
            cost_total_usd=0.30, tokens_in_total=900, tokens_out_total=150,
            wall_clock_avg_sec=100.0, coordination_avg_sec=10.0,
            coordination_total_sec=30.0, wall_clock_total_sec=300.0,
            artifact_bytes_total=1000,
        ))},
        {"task_class": "code", "mode": "multi", **tm.summarize(raw(
            tasks=1, solved=1, first_attempts=1, solved_first=1, cost_known_tasks=1,
            tokens_unknown_tasks=0,
            cost_total_usd=0.20, tokens_in_total=2000, tokens_out_total=400,
            wall_clock_avg_sec=150.0, coordination_avg_sec=60.0,
            coordination_total_sec=60.0, wall_clock_total_sec=150.0,
            artifact_bytes_total=500,
        ))},
    ]
    comparison = tm.compare_modes(rows)
    assert len(comparison) == 1
    entry = comparison[0]
    assert entry["task_class"] == "code"
    assert entry["single"]["tasks"] == 3 and entry["multi"]["tasks"] == 1
    assert entry["single"]["pass_at_1"] == pytest.approx(1 / 3, abs=1e-4)
    assert entry["multi"]["pass_at_1"] == 1.0
    assert entry["delta"]["pass_at_1"] == pytest.approx(1 - 1 / 3, abs=1e-4)
    assert entry["delta"]["cost_per_solved_usd"] == pytest.approx(0.20 - 0.30)
    assert entry["delta"]["tokens_in_total"] == 1100
    assert entry["delta"]["coordination_share"] == pytest.approx(0.4 - 0.1, abs=1e-4)
    assert entry["delta"]["wall_clock_avg_sec"] == 50.0
    assert entry["delta"]["artifact_bytes_total"] == -500


def test_compare_modes_missing_mode_and_unknown_numbers_are_not_faked():
    rows = [
        {"task_class": "research", "mode": "single", **tm.summarize(raw(
            cost_total_usd=None, wall_clock_avg_sec=None, coordination_avg_sec=None,
        ))},
    ]
    entry = tm.compare_modes(rows)[0]
    assert entry["multi"] is None
    assert all(value is None for value in entry["delta"].values())
    assert entry["single"]["cost_per_solved_usd"] is None
    assert entry["single"]["tasks"] == 4


@pytest.mark.parametrize("partial_mode", ["single", "multi"])
def test_compare_modes_does_not_subtract_partial_usage(partial_mode):
    complete = tm.summarize(raw(cost_known_tasks=4, tokens_unknown_tasks=0))
    incomplete = tm.summarize(raw())
    rows = [
        {"task_class": "code", "mode": mode, **(incomplete if mode == partial_mode else complete)}
        for mode in ("single", "multi")
    ]
    entry = tm.compare_modes(rows)[0]
    assert entry[partial_mode]["cost_per_solved_usd"] == 0.15
    assert entry[partial_mode]["cost_unknown_tasks"] == 1
    assert entry[partial_mode]["tokens_in_total"] == 1500
    assert entry[partial_mode]["tokens_unknown_tasks"] == 1
    assert entry["delta"]["cost_per_solved_usd"] is None
    assert entry["delta"]["tokens_in_total"] is None
    assert entry["delta"]["tokens_out_total"] is None
    assert entry["delta"]["pass_at_1"] == 0
    html = panel.render_task_metrics_html({"mode_comparison": [entry]})
    assert "<td>0.15 (частично)</td>" in html
    assert "<td>1500 (частично)</td>" in html


# --- страница панели ---------------------------------------------------------------------------


def test_panel_html_shows_class_model_and_mode_slices():
    single = tm.summarize(raw(
        tasks=3, solved=1, first_attempts=3, solved_first=1,
        cost_total_usd=0.30, tokens_in_total=900, wall_clock_avg_sec=100.0,
        coordination_total_sec=30.0, wall_clock_total_sec=300.0, artifact_bytes_total=1000,
    ))
    multi = tm.summarize(raw(
        tasks=1, solved=1, first_attempts=1, solved_first=1,
        cost_total_usd=0.20, tokens_in_total=2000, wall_clock_avg_sec=150.0,
        coordination_total_sec=60.0, wall_clock_total_sec=150.0, artifact_bytes_total=500,
    ))
    report = {
        "window_days": 7,
        "task_class": "code",
        "generated_at": "2026-11-27T12:00:00+00:00",
        "by_class": [{"task_class": "code", **single}],
        "by_model": [{"model": "own/gpt-6.1-sol", **single}],
        "mode_comparison": [{
            "task_class": "code",
            "single": single,
            "multi": multi,
            "delta": {"pass_at_1": 1 - 1 / 3, "cost_per_solved_usd": -0.10,
                      "tokens_in_total": 1100, "wall_clock_avg_sec": 50.0,
                      "coordination_share": 0.3, "artifact_bytes_total": -500},
        }],
    }
    html = panel.render_task_metrics_html(report)
    for name in ("by_class", "by_model", "mode_comparison"):
        assert f'data-slice="{name}"' in html, name
    assert "own/gpt-6.1-sol" in html
    assert "33.3 %" in html  # pass@1 = 1/3 в срезе по классу
    assert "+66.7 %" in html  # дельта pass@1: multi 1.0 − single 0.3333
    assert "+1100" in html  # дельта токенов со знаком
    assert "+50" in html  # дельта wall-clock
    assert 'href="/api/task-metrics"' in html


def test_panel_html_escapes_names_and_never_fakes_unknown_values():
    report = {
        "window_days": 1,
        "task_class": '<img src=x onerror="alert(1)">',
        "by_class": [{
            "task_class": "<script>alert(1)</script>", "tasks": 1,
            "pass_at_1": None, "cost_per_solved_usd": None, "tokens_in_total": None,
        }],
        "by_model": [{"model": "m<b>old</b>", "tasks": 1, "pass_at_1": 0.0}],
        "mode_comparison": [{"task_class": "code", "single": {}, "multi": None, "delta": {}}],
    }
    html = panel.render_task_metrics_html(report)
    assert "<script>" not in html and "<img" not in html
    assert "&lt;script&gt;" in html and "&lt;img" in html and "&lt;b&gt;old&lt;/b&gt;" in html
    assert html.count('class="na"') >= 12  # неизвестные числа и отсутствующий режим
    assert "0.0 %" in html  # реальный ноль остаётся нулём
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html
