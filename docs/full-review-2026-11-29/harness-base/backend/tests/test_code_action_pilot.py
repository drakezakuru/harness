"""Пилот code-as-action: реальные файловые действия, честные числа и поколение 2."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from swarmdeck.services.code_action_pilot import (
    DEFAULT_MODEL,
    DEFAULT_MODEL_V1,
    MODES,
    LocalExecutor,
    PilotUnavailable,
    compare_modes,
    generation_two,
    main,
    run_pilot,
    three_tasks,
)


def test_pilot_runs_three_tasks_in_two_modes_with_real_file_checks():
    report = run_pilot(LocalExecutor(), generation=1, model=DEFAULT_MODEL_V1)
    assert len(report.attempts) == 6 and report.ready is True
    assert {task.task_class for task in three_tasks()} == {"edit-function", "new-test", "config"}
    assert {attempt.mode for attempt in report.attempts} == set(MODES)
    assert all(attempt.solved for attempt in report.attempts)
    steps = {mode: [a.steps for a in report.attempts if a.mode == mode] for mode in MODES}
    assert steps["code_action"] == [1, 1, 1] and steps["tool_call"] == [4, 4, 4]
    assert all(attempt.tokens_in is None and attempt.tokens_out is None for attempt in report.attempts)
    assert all(attempt.tokens_est > 0 and attempt.wall_sec > 0 for attempt in report.attempts)
    assert report.comparison["modes"]["code_action"]["solved"] == 3
    assert report.comparison["delta_code_action_minus_tool_call"]["steps_avg"] == -3.0


def test_generation_two_uses_own_gpt_6_1_sol_default():
    assert DEFAULT_MODEL == "own/gpt-6.1-sol" and DEFAULT_MODEL_V1 != DEFAULT_MODEL
    report = generation_two(LocalExecutor())
    assert report.generation == 2 and report.model == DEFAULT_MODEL
    assert all(attempt.model == DEFAULT_MODEL for attempt in report.attempts)


def test_compare_modes_refuses_incomplete_measurements():
    report = run_pilot(LocalExecutor())
    with pytest.raises(PilotUnavailable):
        compare_modes([a for a in report.attempts if a.mode == "code_action"])
    with pytest.raises(PilotUnavailable):
        run_pilot(LocalExecutor(), tasks=three_tasks()[:2])


def test_pilot_cli_writes_json_with_token_caveat(tmp_path: Path, capsys):
    out = tmp_path / "pilot.json"
    assert main(["--generation", "2", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "generation=2" in printed and "ready=True" in printed
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["model"] == DEFAULT_MODEL and len(payload["attempts"]) == 6
    assert payload["comparison"]["tokens_real_note"]
    assert payload["comparison"]["modes"]["code_action"]["tokens_real_avg"] is None
