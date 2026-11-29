"""verify-first: фиксированный порядок шагов, машинный гейт, минимальный протокол,
параллелизм только для независимых единиц. Гейт проверяется и на красных проверках.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from swarmdeck.agents import verify_first
from swarmdeck.agents.verify_first import (
    PIPELINE,
    REQUIRED_CHECKS,
    CheckKind,
    CheckOutcome,
    IndependenceError,
    PipelineProtocolError,
    PipelineRunner,
    Stage,
    StageResult,
    Unit,
    checks_from_named,
    machine_gate,
    parallel_units,
)
from swarmdeck.services.qa_runner import RunSpec, parse_pytest_output


def _green() -> dict[CheckKind, CheckOutcome]:
    return {kind: CheckOutcome(kind, True) for kind in REQUIRED_CHECKS}


def test_pipeline_is_fixed_and_complete():
    assert PIPELINE == (
        Stage.LOCALIZE,
        Stage.TEST_DESIGN,
        Stage.CODE,
        Stage.RUN_TESTS,
        Stage.FIX,
    )
    assert [stage.value for stage in PIPELINE] == [
        "localize", "test_design", "code", "run_tests", "fix",
    ]


def test_gate_ready_only_when_all_checks_green():
    decision = machine_gate(_green())
    assert decision.ready is True
    assert decision.satisfied == REQUIRED_CHECKS
    assert decision.missing == ()
    assert decision.failed == ()


@pytest.mark.parametrize("kind", REQUIRED_CHECKS)
def test_gate_blocks_on_missing_check(kind):
    checks = _green()
    del checks[kind]
    decision = machine_gate(checks)
    assert decision.ready is False
    assert decision.missing == (kind,)


@pytest.mark.parametrize("kind", REQUIRED_CHECKS)
def test_gate_blocks_on_failed_check(kind):
    checks = _green()
    checks[kind] = CheckOutcome(kind, False, "упал")
    decision = machine_gate(checks)
    assert decision.ready is False
    assert decision.failed == (kind,)


def test_human_approval_never_makes_gate_ready():
    checks = _green()
    checks[CheckKind.TESTS] = CheckOutcome(CheckKind.TESTS, False, "redux")
    decision = machine_gate(checks, human_approval="лид посмотрел")
    assert decision.ready is False
    assert decision.ignored_approvals == ("лид посмотрел",)
    assert any("проигнорировано" in reason for reason in decision.reasons)


def test_human_approval_recorded_even_when_checks_green():
    decision = machine_gate(_green(), human_approval="одобрил")
    assert decision.ready is True
    assert decision.ignored_approvals == ("одобрил",)


def test_unknown_check_is_not_silently_dropped():
    decision = machine_gate({**_green(), "astrology": True})
    assert decision.ready is False
    assert any("astrology" in reason for reason in decision.reasons)


def test_mismatched_check_kind_is_rejected():
    decision = machine_gate({**_green(), CheckKind.LINT: CheckOutcome(CheckKind.TESTS, True)})
    assert decision.ready is False
    assert decision.missing == (CheckKind.LINT,)
    assert any("неверный вид проверки" in reason for reason in decision.reasons)


def test_checks_from_named_maps_aliases_and_ignores_unknown():
    mapped = checks_from_named(
        {"pytest": True, "ruff": False, "tsc": True, "fortune": True},
        detail={"ruff": "2 ошибки"},
    )
    assert mapped[CheckKind.TESTS].ok is True
    assert mapped[CheckKind.LINT].ok is False
    assert mapped[CheckKind.LINT].detail == "2 ошибки"
    assert mapped[CheckKind.TYPES].ok is True
    assert CheckKind.LINT in mapped
    assert len(mapped) == 3


def _runner(recording: list[Stage], *, attempts: list[dict[CheckKind, CheckOutcome]]):
    handlers = {}

    def handler(stage: Stage):
        def run(ctx):
            recording.append(stage)
            return StageResult(stage, True, "", ())
        return run

    for stage in (Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE, Stage.FIX):
        handlers[stage] = handler(stage)

    counter = {"n": 0}

    def run_tests(ctx):
        recording.append(Stage.RUN_TESTS)
        index = min(counter["n"], len(attempts) - 1)
        counter["n"] += 1
        return StageResult(
            Stage.RUN_TESTS,
            True,
            "",
            tuple(attempts[index].values()),
        )

    handlers[Stage.RUN_TESTS] = run_tests
    return PipelineRunner(handlers)


def test_pipeline_runs_steps_in_fixed_order_without_fix_when_green():
    seen: list[Stage] = []
    runner = _runner(seen, attempts=[_green()])
    result = runner.run("task-1")
    assert seen == [
        Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE, Stage.RUN_TESTS,
    ]
    assert result.ready is True
    assert result.fix_rounds == 0
    assert [record.stage for record in result.records] == seen
    assert result.to_dict()["decision"]["ready"] is True


def test_fix_loop_reruns_tests_until_gate_green():
    seen: list[Stage] = []
    red = dict(_green())
    red[CheckKind.TESTS] = CheckOutcome(CheckKind.TESTS, False, "упал")
    runner = _runner(seen, attempts=[red, _green()])
    result = runner.run("task-2")
    assert seen == [
        Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE, Stage.RUN_TESTS,
        Stage.FIX, Stage.RUN_TESTS,
    ]
    assert result.fix_rounds == 1
    assert result.ready is True
    assert [record.round for record in result.records] == [1, 1, 1, 1, 1, 2]


def test_fix_loop_is_bounded_and_reports_red():
    seen: list[Stage] = []
    red = dict(_green())
    red[CheckKind.LINT] = CheckOutcome(CheckKind.LINT, False, "ruff red")
    runner = _runner(seen, attempts=[red])
    runner._max_fix_rounds = 2
    result = runner.run("task-3")
    assert seen.count(Stage.FIX) == 2
    assert seen.count(Stage.RUN_TESTS) == 3
    assert result.fix_rounds == 2
    assert result.ready is False
    assert result.decision.failed == (CheckKind.LINT,)


def test_runner_rejects_handler_that_chooses_another_step():
    handlers = {
        stage: (lambda ctx, stage=stage: StageResult(stage, True))
        for stage in PIPELINE
    }
    handlers[Stage.TEST_DESIGN] = lambda ctx: StageResult(Stage.FIX, True)
    runner = PipelineRunner(handlers)
    with pytest.raises(PipelineProtocolError, match="порядок шагов"):
        runner.run("task-4")


def test_runner_requires_all_handlers():
    handlers = {stage: (lambda ctx, stage=stage: StageResult(stage, True)) for stage in PIPELINE}
    del handlers[Stage.FIX]
    with pytest.raises(ValueError, match="нет обработчиков"):
        PipelineRunner(handlers)


def test_gate_still_ignores_approval_after_fix_loop():
    seen: list[Stage] = []
    red = dict(_green())
    red[CheckKind.TESTS] = CheckOutcome(CheckKind.TESTS, False, "упал")
    runner = _runner(seen, attempts=[red])
    result = runner.run("task-5", human_approval="лид посмотрел")
    assert result.ready is False
    assert result.decision.ignored_approvals == ("лид посмотрел",)


def test_parallel_units_require_independence_and_own_check():
    units = (
        Unit("a", "repo1", ("services/a.py",), "pytest a"),
        Unit("b", "repo1", ("services/b.py",), "pytest b"),
    )
    assert parallel_units(units) == units


def test_parallel_units_reject_shared_file():
    units = (
        Unit("a", "repo1", ("services/a.py",), "pytest a"),
        Unit("b", "repo1", ("services/a.py",), "pytest b"),
    )
    with pytest.raises(IndependenceError, match="зависимы"):
        parallel_units(units)


def test_parallel_units_reject_shared_fixture():
    units = (
        Unit("a", "repo1", ("a.py",), "pytest a", ("fixtures/db.json",)),
        Unit("b", "repo1", ("b.py",), "pytest b", ("fixtures/db.json",)),
    )
    with pytest.raises(IndependenceError, match="fixtures/db.json"):
        parallel_units(units)


def test_parallel_units_reject_missing_check():
    units = (
        Unit("a", "repo1", ("a.py",), "pytest a"),
        Unit("b", "repo2", ("b.py",), None),
    )
    with pytest.raises(IndependenceError, match="своей проверки"):
        parallel_units(units)


def test_parallel_units_allow_same_filename_in_different_repos():
    units = (
        Unit("a", "repo1", ("shared.py",), "pytest a"),
        Unit("b", "repo2", ("shared.py",), "pytest b"),
    )
    assert parallel_units(units) == units


def test_real_scenario_runs_actual_pytest_ruff_and_pycompile(tmp_path: Path):
    """Настоящий прогон: тест красный → fix → тест зелёный, решения из вывода команд (B40)."""
    target = tmp_path / "target.py"
    test_file = tmp_path / "test_target.py"
    test_file.write_text(
        "from target import guard\n\ndef test_guard():\n    assert guard(0) == 0\n",
        encoding="utf-8",
    )
    target.write_text("def guard(value):\n    return value + 1\n", encoding="utf-8")
    spec = RunSpec(name="tests", command=(sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", str(test_file)))

    def run(argv: list[str]) -> tuple[int, str]:
        proc = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=False)
        return proc.returncode, proc.stdout + proc.stderr

    def checks() -> tuple[CheckOutcome, ...]:
        rc, out = run([sys.executable, "-m", "pytest", "-q", "-p", "no:warnings", str(test_file)])
        _failures, counts = parse_pytest_output(spec, out, tmp_path)
        tests_ok = rc == 0 and (counts.get("passed") or 0) > 0 and not (counts.get("failed") or 0)
        lint_rc, _lint_out = run([sys.executable, "-m", "ruff", "check", "--isolated", str(target)])
        compile_rc, _compile_out = run([sys.executable, "-m", "py_compile", str(target)])
        return (
            CheckOutcome(CheckKind.TESTS, tests_ok, f"rc={rc}, passed={counts.get('passed')}"),
            CheckOutcome(CheckKind.LINT, lint_rc == 0, f"rc={lint_rc}"),
            CheckOutcome(CheckKind.TYPES, compile_rc == 0, f"rc={compile_rc}"),
        )

    handlers = {}
    for stage in (Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE):
        handlers[stage] = lambda ctx, stage=stage: StageResult(stage, True)

    def run_tests(ctx):
        return StageResult(Stage.RUN_TESTS, True, "", checks())

    def fix(ctx):
        target.write_text("def guard(value):\n    return value\n", encoding="utf-8")
        return StageResult(Stage.FIX, True)

    handlers[Stage.RUN_TESTS] = run_tests
    handlers[Stage.FIX] = fix
    result = PipelineRunner(handlers).run("real-scenario")
    assert result.fix_rounds == 1
    assert result.ready is True
    assert result.records[3].checks[0].ok is False
    assert all(check.ok for check in result.records[-1].checks)


def test_error_types_are_honest_runtime_errors():
    assert issubclass(PipelineProtocolError, verify_first.VerifyFirstError)
    assert issubclass(IndependenceError, verify_first.VerifyFirstError)
