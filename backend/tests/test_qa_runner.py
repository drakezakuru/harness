"""qa-runner: разбор вывода pytest (subprocess подменён), классификация новое/старое,
детект flaky по истории ведомостей, деградация длительности, единый формат ведомости.

Реальные прогоны здесь не запускаются: CommandRunner подменяется консервированным выводом,
хранилище ведомостей — памятью (артефакты проверяет интеграция, не юнит)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from swarmdeck.services import qa_runner
from swarmdeck.services.qa_runner import (
    CompletedRun,
    RunSpec,
    classify_failures,
    default_runs,
    detect_slowdowns,
    parse_pytest_output,
    render_statement_markdown,
    run_suites,
    statement_from_dict,
    statement_to_dict,
    zone_of,
)
from swarmdeck.wire.errors import SwarmError

PYTEST_GREEN = """..............................                                       [100%]
30 passed in 12.34s
"""

PYTEST_RED = """..F........F...................                                      [100%]
=================================== FAILURES ===================================
__________________________ test_checks_quota ___________________________

    def test_checks_quota():
>       assert quota.remaining > 0
E       AssertionError: assert 0 > 0

backend/tests/test_budget.py:42: AssertionError
__________________________ test_artifact_roundtrip _____________________

    def test_artifact_roundtrip():
>       open_artifact(storage, meta)
E       swarmdeck.wire.errors.SwarmError: not_found

backend/tests/test_artifacts_storage.py:88: SwarmError
=========================== short test summary info ============================
FAILED backend/tests/test_budget.py::test_checks_quota - AssertionError: assert 0 > 0
FAILED backend/tests/test_artifacts_storage.py::test_artifact_roundtrip - swarmdeck.wire.errors.SwarmError: not_found
2 failed, 28 passed, 1 skipped in 45.67s
"""

PYTEST_EQ_STYLE = """..F
=================================== FAILURES ===================================
______________________________ test_boom _______________________________
backend/tests/test_x.py:10: RuntimeError: капут
=========================== short test summary info ============================
FAILED backend/tests/test_x.py::test_boom - RuntimeError: капут
======================== 1 failed, 2 passed in 0.05s =========================
"""

VITEST_RED = """...
 Test Files  1 failed | 3 passed (4)
      Tests  2 failed | 18 passed (20)
"""

# Прогон зелёный, но в теле вывода — строки, похожие на сводку pytest (тест проверяет сам
# парсер и печатает образцы): они не должны засчитываться как падение прогона (ревью К-1).
PYTEST_GREEN_FAKE_SUMMARY_IN_BODY = """============================= test session starts ==============================
tests/test_qa_runner.py::test_parse_red_sample PASSED
----------------------------- Captured stdout call -----------------------------
образец чужого вывода, который разбирает тест:
5 failed, 0 passed in 0.05s
INFO     swarmdeck.qa_runner  лог: 3 failed, 1 passed in 0.10s
+ 7 failed, 2 passed in 1.00s
- generated xml file: /tmp/report.xml -
1 passed in 2.34s
"""

PYTEST_GREEN_FAKE_DECORATED_IN_BODY = """tests/test_qa_runner.py::test_parse_red_sample PASSED
---- образец из тела теста, не сводка прогона ----
======================== 5 failed, 0 passed in 0.05s =========================
======================== 1 passed in 2.34s =========================
"""

# Декорированная сводка прогона + хвостовая строка-лог с «N failed … in Xs» после неё:
# рыхлый парсер брал последнее совпадение (лог) и красил зелёный прогон в red.
PYTEST_GREEN_TRAILING_LOG_LINE = """..............................                                       [100%]
======================== 30 passed in 12.34s ========================
post-run note: 5 failed, 0 passed in 0.05s
"""


def _spec(name: str = "backend-unit", *, parser: str = "pytest", zone: str = "backend") -> RunSpec:
    return RunSpec(name=name, command=("pytest", "backend/tests/unit", "-q"), parser=parser, zone=zone)


class FakeRunner:
    """CommandRunner-заглушка: консервированный вывод и длительность по имени прогона."""

    def __init__(self, table: dict[str, CompletedRun]) -> None:
        self.table = table
        self.calls: list[str] = []

    async def __call__(self, spec: RunSpec, cwd: Path) -> CompletedRun:
        self.calls.append(spec.name)
        return self.table[spec.name]


class MemStore:
    """StatementStore в памяти: история ведомостей для flaky/деградации между прогонами."""

    def __init__(self) -> None:
        self.statements = []

    async def load_latest(self):
        return self.statements[-1] if self.statements else None

    async def save(self, statement):
        self.statements.append(statement)
        return f"mem-{len(self.statements)}"


def _completed(output: str, *, exit_code: int, duration: float = 10.0) -> CompletedRun:
    return CompletedRun(exit_code=exit_code, output=output, timed_out=False, duration_seconds=duration)


# --- разбор вывода pytest -----------------------------------------------------------------------------


def test_pytest_red_output_parses_failures_with_zone_reason_and_sources(tmp_path):
    (tmp_path / "backend" / "swarmdeck" / "services").mkdir(parents=True)
    (tmp_path / "backend" / "swarmdeck" / "services" / "budget.py").write_text("# stub", encoding="utf-8")
    failures, counts = parse_pytest_output(_spec(), PYTEST_RED, tmp_path)
    assert counts == {"passed": 28, "failed": 2, "errors": 0, "skipped": 1} or (
        counts["passed"] == 28 and counts["failed"] == 2 and counts["skipped"] == 1
    )
    subjects = [f.subject for f in failures]
    assert subjects == [
        "backend/tests/test_budget.py::test_checks_quota",
        "backend/tests/test_artifacts_storage.py::test_artifact_roundtrip",
    ]
    budget = failures[0]
    assert budget.zone == "backend"
    assert budget.reason.startswith("AssertionError")
    assert budget.source_files == ("backend/swarmdeck/services/budget.py",)


def test_pytest_summary_parses_in_q_and_classic_styles(tmp_path):
    failures_q, counts_q = parse_pytest_output(_spec(), PYTEST_RED, tmp_path)
    failures_c, counts_c = parse_pytest_output(_spec(), PYTEST_EQ_STYLE, tmp_path)
    assert counts_q["failed"] == 2 and counts_q["passed"] == 28
    assert counts_c == {"passed": 2, "failed": 1, "errors": None, "skipped": None}
    assert [f.subject for f in failures_c] == ["backend/tests/test_x.py::test_boom"]
    assert failures_c[0].reason == "RuntimeError: капут"


def test_green_output_has_no_failures_and_counts(tmp_path):
    failures, counts = parse_pytest_output(_spec(), PYTEST_GREEN, tmp_path)
    assert failures == () and counts["passed"] == 30 and counts["failed"] is None


def test_summary_like_lines_in_body_are_not_a_summary(tmp_path):
    """К-1: «5 failed» в теле вывода (лог теста, дифф, образец) + «1 passed» в финале → green."""
    failures, counts = parse_pytest_output(_spec(), PYTEST_GREEN_FAKE_SUMMARY_IN_BODY, tmp_path)
    assert failures == ()
    assert counts == {"passed": 1, "failed": None, "errors": None, "skipped": None}
    failures_d, counts_d = parse_pytest_output(_spec(), PYTEST_GREEN_FAKE_DECORATED_IN_BODY, tmp_path)
    assert failures_d == ()
    assert counts_d == {"passed": 1, "failed": None, "errors": None, "skipped": None}
    # хвостовая лог-строка «N failed … in Xs» после настоящей сводки — не сводка
    failures_t, counts_t = parse_pytest_output(_spec(), PYTEST_GREEN_TRAILING_LOG_LINE, tmp_path)
    assert failures_t == ()
    assert counts_t == {"passed": 30, "failed": None, "errors": None, "skipped": None}


async def test_run_suites_green_despite_fake_summary_lines_in_body(tmp_path):
    """К-1 сквозной: вердикт прогона green, даже когда тело вывода содержит «N failed»."""
    runner = FakeRunner({"backend-unit": _completed(PYTEST_GREEN_FAKE_SUMMARY_IN_BODY, exit_code=0)})
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner, code_revision="rev1")
    assert statement.verdict == "green"
    assert statement.runs[0].passed == 1 and statement.runs[0].failed is None


def test_zone_of_maps_paths():
    assert zone_of("backend/tests/test_budget.py") == "backend"
    assert zone_of("tests/unit/test_x.py") == "backend"
    assert zone_of("panel/src/App.test.tsx") == "panel"
    assert zone_of("elsewhere/test_x.py") == "unknown"


# --- прогон через подменённый runner (мок subprocess) ---------------------------------------------------


async def test_run_suites_green_is_green_by_output_not_exit_code(tmp_path):
    runner = FakeRunner({"backend-unit": _completed(PYTEST_GREEN, exit_code=0)})
    store = MemStore()
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner, store=store, code_revision="rev1")
    assert statement.verdict == "green"
    assert runner.calls == ["backend-unit"]
    assert store.statements[-1] is not None
    assert any("ведомость сохранена артефактом mem-1" in a for a in statement.actions)


async def test_run_suites_red_collects_failures_and_routes_new_to_conductor(tmp_path):
    runner = FakeRunner({"backend-unit": _completed(PYTEST_RED, exit_code=1, duration=45.7)})
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner, code_revision="rev1")
    assert statement.verdict == "red"
    run = statement.runs[0]
    assert run.failed == 2 and run.passed == 28 and run.duration_seconds == 45.7
    statuses = {f.subject: f.status for f in run.failures}
    assert set(statuses.values()) == {"new"}
    routed = {(f.kind, f.route) for f in statement.findings}
    assert ("new_failure", "conductor") in routed
    assert any("Главному" in a for a in statement.actions)


async def test_exit_zero_without_summary_is_not_a_success(tmp_path):
    """B40: код 0 без читаемой сводки — красный прогон с находкой unparsed, а не «всё ок»."""
    runner = FakeRunner({"backend-unit": _completed("noise\nnothing parsed\n", exit_code=0)})
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner, code_revision="rev1")
    assert statement.verdict == "red"
    assert any(f.kind == "unparsed" for f in statement.findings)


async def test_timeout_marks_command_failed_and_red(tmp_path):
    runner = FakeRunner(
        {"backend-unit": CompletedRun(exit_code=None, output="partial", timed_out=True, duration_seconds=3600.0)}
    )
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner)
    assert statement.verdict == "red"
    assert statement.runs[0].timed_out is True
    assert any(f.kind == "command_failed" and f.route == "integrator" for f in statement.findings)


async def test_generic_panel_output_failure(tmp_path):
    spec = _spec("panel-test", parser="generic", zone="panel")
    runner = FakeRunner({"panel-test": _completed(VITEST_RED, exit_code=1)})
    statement = await run_suites([spec], repo_root=tmp_path, runner=runner)
    assert statement.verdict == "red"
    failure = statement.runs[0].failures[0]
    assert failure.subject == "panel-test" and failure.zone == "panel"
    assert "failed" in failure.reason  # первая строка вывода с «N failed»


# --- классификация новое/старое/flaky -------------------------------------------------------------------


async def test_second_run_marks_same_failures_old(tmp_path):
    store = MemStore()
    runner = FakeRunner({"backend-unit": _completed(PYTEST_RED, exit_code=1)})
    first = await run_suites([_spec()], repo_root=tmp_path, runner=runner, store=store, code_revision="rev1")
    second = await run_suites([_spec()], repo_root=tmp_path, runner=runner, store=store, code_revision="rev2")
    assert all(f.status == "new" for f in first.runs[0].failures)
    assert all(f.status == "old" for f in second.runs[0].failures)
    assert all(f.kind == "old_failure" for f in second.findings)


async def test_flaky_when_test_passes_and_fails_at_unchanged_code(tmp_path):
    """Код между ведомостями не менялся: падший-тогда-прошедший и прошедший-тогда-падший — flaky,
    карточка harness-keeper'у, а не coder'у."""
    store = MemStore()
    red_runner = FakeRunner({"backend-unit": _completed(PYTEST_RED, exit_code=1)})
    green_runner = FakeRunner({"backend-unit": _completed(PYTEST_GREEN, exit_code=0)})
    await run_suites([_spec()], repo_root=tmp_path, runner=red_runner, store=store, code_revision="same-rev")
    second = await run_suites([_spec()], repo_root=tmp_path, runner=green_runner, store=store, code_revision="same-rev")
    assert second.verdict == "green"
    recovered = [f for f in second.findings if f.kind == "flaky_recovered"]
    assert {f.subject for f in recovered} == {
        "backend/tests/test_budget.py::test_checks_quota",
        "backend/tests/test_artifacts_storage.py::test_artifact_roundtrip",
    }
    assert all(f.route == "harness-keeper" for f in recovered)
    assert any("harness-keeper" in a for a in second.actions)
    # обратное направление: был зелёный — стал красный при той же ревизии
    third = await run_suites([_spec()], repo_root=tmp_path, runner=red_runner, store=store, code_revision="same-rev")
    assert all(f.status == "flaky" for f in third.runs[0].failures)
    assert all(f.route == "harness-keeper" for f in third.findings if f.kind == "flaky")


async def test_changed_code_keeps_new_status_not_flaky(tmp_path):
    store = MemStore()
    runner = FakeRunner({"backend-unit": _completed(PYTEST_RED, exit_code=1)})
    await run_suites([_spec()], repo_root=tmp_path, runner=runner, store=store, code_revision="rev1")
    other = PYTEST_RED.replace("test_budget.py::test_checks_quota", "test_wallet.py::test_spend")
    runner2 = FakeRunner({"backend-unit": _completed(other, exit_code=1)})
    second = await run_suites([_spec()], repo_root=tmp_path, runner=runner2, store=store, code_revision="rev2")
    statuses = {f.subject: f.status for f in second.runs[0].failures}
    assert statuses["backend/tests/test_artifacts_storage.py::test_artifact_roundtrip"] == "old"
    assert statuses["backend/tests/test_wallet.py::test_spend"] == "new"


# --- деградация длительности ----------------------------------------------------------------------------


async def test_slowdown_over_20_percent_is_a_finding(tmp_path):
    store = MemStore()
    fast = FakeRunner({"backend-unit": _completed(PYTEST_GREEN, exit_code=0, duration=100.0)})
    slow = FakeRunner({"backend-unit": _completed(PYTEST_GREEN, exit_code=0, duration=125.0)})
    await run_suites([_spec()], repo_root=tmp_path, runner=fast, store=store, code_revision="r1")
    second = await run_suites([_spec()], repo_root=tmp_path, runner=slow, store=store, code_revision="r2")
    slowdowns = [f for f in second.findings if f.kind == "slowdown"]
    assert len(slowdowns) == 1 and slowdowns[0].subject == "backend-unit"
    assert "125.0s" in slowdowns[0].detail and "100.0s" in slowdowns[0].detail
    assert any("деградац" in p for p in second.proposals)
    # +19% — ещё не находка
    mid = FakeRunner({"backend-unit": _completed(PYTEST_GREEN, exit_code=0, duration=140.0)})
    third = await run_suites([_spec()], repo_root=tmp_path, runner=mid, store=store, code_revision="r3")
    assert not [f for f in third.findings if f.kind == "slowdown"]  # 140 против 125 = +12%


def test_detect_slowdowns_without_history_is_silent(tmp_path):
    assert detect_slowdowns((), None) == ()


def test_classify_failures_without_previous_statement_all_new():
    from swarmdeck.services.qa_runner import Failure

    classified, findings = classify_failures(
        [Failure(subject="backend/tests/test_a.py::test_x", zone="backend", reason="boom")],
        None,
        code_revision="rev1",
    )
    assert [f.status for f in classified] == ["new"]
    assert [(f.kind, f.route) for f in findings] == [("new_failure", "conductor")]


# --- формат ведомости ------------------------------------------------------------------------------------


async def test_statement_roundtrip_and_markdown_format(tmp_path):
    store = MemStore()
    runner = FakeRunner({"backend-unit": _completed(PYTEST_RED, exit_code=1)})
    statement = await run_suites([_spec()], repo_root=tmp_path, runner=runner, store=store, code_revision="rev1")
    restored = statement_from_dict(statement_to_dict(statement))
    assert restored == statement
    md = render_statement_markdown(statement)
    for section in ("## Период", "## Что проверено", "## Находки", "## Действия", "## Предложения"):
        assert section in md
    assert "backend-unit" in md and "test_checks_quota" in md and "harness-keeper" not in md  # flaky тут нет
    assert "new_failure" in md and "conductor" in md


def test_statement_from_dict_rejects_foreign_format():
    with pytest.raises(SwarmError):
        statement_from_dict({"version": 999, "run_id": "x"})
    with pytest.raises(SwarmError):
        statement_from_dict("не словарь")


# --- конфигурация прогонов -------------------------------------------------------------------------------


def test_default_runs_cover_zones_full_pg_and_panel(tmp_path):
    specs = default_runs(tmp_path)
    names = [s.name for s in specs]
    assert names == ["backend-unit", "backend-full-pg", "panel-typecheck", "panel-test", "panel-build"]
    full = specs[1]
    assert full.env["SWARMDECK_REQUIRE_PG"] == "1"
    assert str(tmp_path) in full.env["PYTHONPATH"] and str(tmp_path / "backend") in full.env["PYTHONPATH"]
    assert all(s.parser in ("pytest", "generic") for s in specs)
    assert [s.zone for s in specs[:2]] == ["backend", "backend"]
    assert all(s.cwd == "panel" for s in specs[2:])


@pytest.fixture
def subprocess_scratch(monkeypatch):
    scratch = SimpleNamespace(
        namespace_env=Mock(side_effect=lambda env: {**env, "TMPDIR": "/tmp", "TMP": "/tmp", "TEMP": "/tmp"}),
        namespace_argv=Mock(side_effect=lambda command, **kwargs: ["namespace-test", *command]),
    )
    allocate = Mock(return_value=scratch)
    monkeypatch.setattr(qa_runner.swarm_scratch, "allocate", allocate)
    monkeypatch.setattr(qa_runner, "capture_owned_session", Mock(return_value=SimpleNamespace(leader=SimpleNamespace(start_ticks=123), close=Mock())))
    return scratch, allocate


async def test_subprocess_runner_namespace_keeps_cwd_env_and_spec(tmp_path, monkeypatch, subprocess_scratch):
    scratch, allocate = subprocess_scratch
    (tmp_path / ".git").mkdir()
    cwd = tmp_path / "panel"
    cwd.mkdir()
    spec = RunSpec("panel", ("pnpm", "test"), env={"PYTHONPATH": "explicit-source", "TMPDIR": "/override"})
    process = SimpleNamespace(pid=99999999, returncode=0, communicate=AsyncMock(return_value=(b"1 passed in 0.01s\n", None)))
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(qa_runner.asyncio, "create_subprocess_exec", launch)
    monkeypatch.setenv("QA_INHERITED", "kept")
    result = await qa_runner.SubprocessRunner()(spec, cwd)
    assert result.exit_code == 0 and result.output == "1 passed in 0.01s\n" and not result.timed_out
    allocate.assert_called_once_with(tmp_path, operation="qa")
    scratch.namespace_argv.assert_called_once_with(list(spec.command), cwd=cwd)
    args, kwargs = launch.call_args
    assert args == ("namespace-test", "pnpm", "test")
    assert kwargs["cwd"] == str(cwd)
    assert kwargs["env"]["PYTHONPATH"] == "explicit-source"
    assert kwargs["env"]["QA_INHERITED"] == "kept"
    assert kwargs["env"]["TMPDIR"] == "/tmp"
    assert scratch.namespace_env.call_args.args[0]["TMPDIR"] == "/override"
    assert spec.command == ("pnpm", "test") and spec.env["TMPDIR"] == "/override"


@pytest.mark.parametrize("phase", ["allocate", "namespace_env", "namespace_argv"])
async def test_subprocess_runner_scratch_failure_never_launches(tmp_path, monkeypatch, subprocess_scratch, phase):
    scratch, allocate = subprocess_scratch
    target = allocate if phase == "allocate" else getattr(scratch, phase)
    target.side_effect = RuntimeError("scratch preparation unavailable")
    launch = AsyncMock()
    monkeypatch.setattr(qa_runner.asyncio, "create_subprocess_exec", launch)
    ticks = iter((1.0, 2.5))
    result = await qa_runner.SubprocessRunner(monotonic=lambda: next(ticks))(_spec(), tmp_path)
    assert result.exit_code is None and not result.timed_out and result.duration_seconds == 1.5
    assert "scratch" in result.output and "RuntimeError" in result.output
    launch.assert_not_called()


async def test_subprocess_runner_timeout_keeps_partial_output(tmp_path, monkeypatch, subprocess_scratch):
    stopped = qa_runner.asyncio.Event()
    loop = qa_runner.asyncio.get_running_loop()

    async def communicate():
        await stopped.wait()
        return b"partial output", None

    process = SimpleNamespace(pid=99999999, returncode=None, communicate=AsyncMock(side_effect=communicate))

    def terminate(pid, **kwargs):
        loop.call_soon_threadsafe(stopped.set)
        return {"confirmed": True}

    cleanup = Mock(side_effect=terminate)
    monkeypatch.setattr(qa_runner, "terminate_owned", cleanup)
    monkeypatch.setattr(qa_runner.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    spec = RunSpec("slow", ("pytest",), timeout_seconds=0.01)
    result = await qa_runner.SubprocessRunner()(spec, tmp_path)
    assert result.timed_out and result.exit_code is None
    assert "partial output" in result.output and "таймаут" in result.output
    cleanup.assert_called_once_with(process.pid, expected_start_ticks=123, workspace=tmp_path, session=qa_runner.capture_owned_session.return_value)
    qa_runner.capture_owned_session.return_value.close.assert_called_once_with()
    assert process.communicate.await_count == 1


async def test_subprocess_runner_timeout_unconfirmed_cleanup_is_bounded(tmp_path, monkeypatch, subprocess_scratch):
    process = SimpleNamespace(pid=99999999, communicate=AsyncMock(side_effect=lambda: qa_runner.asyncio.sleep(60)))

    async def communicate():
        await qa_runner.asyncio.sleep(60)

    process.communicate = AsyncMock(side_effect=communicate)
    monkeypatch.setattr(qa_runner.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(qa_runner, "terminate_owned", Mock(return_value={"confirmed": False}))
    monkeypatch.setattr(qa_runner, "TIMEOUT_DRAIN_SECONDS", 0.01)
    result = await qa_runner.SubprocessRunner()(RunSpec("slow", ("pytest",), timeout_seconds=0.01), tmp_path)
    assert result.timed_out and result.exit_code is None
    assert "не подтверждена" in result.output and "не дочитан" in result.output
    qa_runner.capture_owned_session.return_value.close.assert_called_once_with()


async def test_subprocess_runner_launch_error_is_completed_failure(tmp_path, monkeypatch, subprocess_scratch):
    monkeypatch.setattr(qa_runner.asyncio, "create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("namespace")))
    result = await qa_runner.SubprocessRunner()(_spec(), tmp_path)
    assert result.exit_code is None and not result.timed_out
    assert "FileNotFoundError" in result.output
