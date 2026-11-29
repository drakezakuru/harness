"""roy-master: цепочка волн роя — переходы состояний, гейт «предыдущая зелёная»,
сборка ПО СПИСКУ ФАЙЛОВ из REPORT (не по диффам), прогон тестов, ретроспектива в память.

БД не нужна: состояние цепочки — JSON-файл в tmp_path, копии агентов и база — тоже tmp_path
(моки ФС), прогоны тестов — консервированный вывод через подменённый CommandRunner
(как в test_qa_runner)."""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path

import pytest

from swarmdeck.services import librarian, roy_master
from swarmdeck.services.qa_runner import CompletedRun, RunSpec
from swarmdeck.services.roy_master import (
    COLLECTED,
    FAILED,
    INTEGRATED,
    PENDING,
    RUNNING,
    AgentOutcome,
    build_retrospective_records,
    collect_wave,
    extract_file_list,
    fail_wave,
    latest_wave,
    load_chain,
    record_retrospective,
    register_wave,
    render_wave_summary,
    reports_status,
    run_tests,
    start_wave,
    sweep_chain,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

# --- Фикстуры: отчёты, агенты, прогоны -----------------------------------------------------------------

REPORT_OK = """# REPORT

## Что сделано
- сделано всё по пунктам задания

## Полный список созданных и изменённых файлов
- `backend/swarmdeck/services/foo.py`
- `backend/tests/test_foo.py`
- REPORT.md

## Точки подключения дословно
- нет

## Нужные миграции
- нет

## Команды проверки и их итог
- `pytest backend/tests/test_foo.py` → 3 passed

## Что не вышло
- ничего, всё вышло
"""

REPORT_BAR = REPORT_OK.replace("foo.py", "bar.py").replace("test_foo.py", "test_bar.py")

# отчёт без разделов «Точки подключения» и «Что не вышло»
REPORT_INCOMPLETE = """# REPORT

## Что сделано
- что-то сделано

## Полный список созданных и изменённых файлов
- `backend/swarmdeck/services/foo.py`

## Нужные миграции
- нет

## Команды проверки и их итог
- `pytest` → 1 passed
"""

FOO_FILES = {
    "backend/swarmdeck/services/foo.py": "# foo\n",
    "backend/tests/test_foo.py": "def test_foo(): ...\n",
}
BAR_FILES = {
    "backend/swarmdeck/services/bar.py": "# bar\n",
    "backend/tests/test_bar.py": "def test_bar(): ...\n",
}

PYTEST_GREEN = "30 passed in 12.34s\n"
PYTEST_RED = """..F
=================================== FAILURES ===================================
______________________________ test_boom _______________________________
backend/tests/test_foo.py:10: RuntimeError: капут
======================== short test summary info =========================
FAILED backend/tests/test_foo.py::test_boom - RuntimeError: капут
======================== 1 failed, 2 passed in 0.05s =========================
"""

SPEC = RunSpec(name="backend-unit", command=("pytest", "backend/tests", "-q"), zone="backend")


class FakeRunner:
    """CommandRunner-заглушка: консервированный вывод и код возврата."""

    def __init__(self, output: str, exit_code: int = 0) -> None:
        self.output = output
        self.exit_code = exit_code
        self.calls = 0

    async def __call__(self, spec: RunSpec, cwd: Path) -> CompletedRun:
        self.calls += 1
        return CompletedRun(exit_code=self.exit_code, output=self.output, timed_out=False, duration_seconds=1.0)


class MemStore:
    """StatementStore в памяти: фиксирует, что ведомость прогона сохранена."""

    def __init__(self) -> None:
        self.statements = []

    async def load_latest(self):
        return self.statements[-1] if self.statements else None

    async def save(self, statement):
        self.statements.append(statement)
        return f"mem-{len(self.statements)}"


def _clock() -> datetime:
    return datetime(2026, 10, 17, 12, 0, tzinfo=UTC)


def _dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    state, agents, base = tmp_path / "state", tmp_path / "agents", tmp_path / "base"
    agents.mkdir(parents=True)
    base.mkdir(parents=True)
    return state, agents, base


def _make_agent(agents: Path, name: str, report: str | None, files: dict[str, str]) -> Path:
    """Копия агента: PROMPT.txt, REPORT.md (если не None), заявленные файлы и мусор копии."""
    root = agents / name
    root.mkdir(parents=True)
    (root / "PROMPT.txt").write_text("задание агента\n", "utf-8")
    (root / "agent.log").write_text("лог\n", "utf-8")
    if report is not None:
        (root / "REPORT.md").write_text(report, "utf-8")
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, "utf-8")
    return root


def _force_integrate(state: Path) -> None:
    """Тестовая подготовка цепочки: все волны integrated (гейт следующей волны снят)."""
    chain = load_chain(state)
    waves = tuple(
        dataclasses.replace(wave, status=INTEGRATED, updated_at=_clock().isoformat()) for wave in chain.waves
    )
    roy_master._save_chain(state, roy_master.Chain(waves=waves))


def _register_two(state: Path) -> tuple:
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    _force_integrate(state)
    second = register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    return first, second


# --- Разбор списка файлов из отчёта ----------------------------------------------------------------------


def test_extract_file_list_reads_backticks_and_bullets():
    report = REPORT_OK.replace("`backend/tests/test_foo.py`", "backend/tests/test_foo.py")
    assert extract_file_list(report) == (
        "backend/swarmdeck/services/foo.py",
        "backend/tests/test_foo.py",
        "REPORT.md",
    )


def test_extract_file_list_ignores_prose_and_rejects_empty():
    section_only_words = REPORT_OK.replace(
        "- `backend/swarmdeck/services/foo.py`\n- `backend/tests/test_foo.py`\n- REPORT.md",
        "- файлов нет, всё в разделе выше",
    )
    with pytest.raises(SwarmError) as err:
        extract_file_list(section_only_words)
    assert err.value.code is ErrorCode.validation_error


# --- Регистрация и переходы состояний ---------------------------------------------------------------------


def test_register_wave_creates_pending_and_persists(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a", "roy-b"], now=_clock)
    assert wave.status == PENDING and wave.seq == 1
    assert [slot.name for slot in wave.agents] == ["roy-a", "roy-b"]
    with pytest.raises(SwarmError) as err:  # следующая волна — только после integrated
        register_wave(state, name="волна-2", agents=["roy-c"], now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    _force_integrate(state)
    again = register_wave(state, name="волна-2", agents=["roy-c"], now=_clock)
    assert again.seq == 2
    loaded = load_chain(state)  # перечитано с диска — состояние переживает процесс
    assert [w.name for w in loaded.waves] == ["волна-1", "волна-2"]
    assert latest_wave(loaded).wave_id == again.wave_id


def test_register_wave_validates_agent_names(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    for bad in ("", "../evil", "a/b", "ROY", "a b", "а-кириллица"):
        with pytest.raises(SwarmError) as err:
            register_wave(state, name="волна", agents=[bad], now=_clock)
        assert err.value.code is ErrorCode.validation_error
    with pytest.raises(SwarmError):  # повтор имени в одной волне
        register_wave(state, name="волна", agents=["roy-a", "roy-a"], now=_clock)
    with pytest.raises(SwarmError):  # пустой состав
        register_wave(state, name="волна", agents=[], now=_clock)


def test_start_wave_moves_pending_to_running_and_back_is_conflict(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    started = start_wave(state, wave.wave_id, now=_clock)
    assert started.status == RUNNING
    with pytest.raises(SwarmError) as err:  # повторный старт
        start_wave(state, wave.wave_id, now=_clock)
    assert err.value.code is ErrorCode.state_conflict


def test_register_wave_blocked_while_previous_not_integrated(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    with pytest.raises(SwarmError) as err:  # первая ещё pending — вторая не ставится
        register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert err.value.code is ErrorCode.state_conflict and "не integrated" in (err.value.message or "")
    start_wave(state, first.wave_id, now=_clock)
    with pytest.raises(SwarmError) as err2:  # первая running — вторая тоже не ставится
        register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert err2.value.code is ErrorCode.state_conflict


def test_start_wave_gate_is_defense_in_depth(tmp_path):
    """Даже если цепочка пришла извне с pending второй волной, старт при failed первой запрещён."""
    state, _agents, _base = _dirs(tmp_path)
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, first.wave_id, now=_clock)
    fail_wave(state, first.wave_id, reason="агенты легли", now=_clock)
    chain = load_chain(state)
    forced = dataclasses.replace(
        chain.waves[0],
        status=FAILED,
        seq=1,
    )
    second = roy_master.Wave(
        wave_id="forced-wave-2",
        name="волна-2",
        seq=2,
        status=PENDING,
        agents=(roy_master.AgentSlot("roy-b"),),
        created_at=_clock().isoformat(),
        updated_at=_clock().isoformat(),
    )
    roy_master._save_chain(state, roy_master.Chain(waves=(forced, second)))
    with pytest.raises(SwarmError) as err:
        start_wave(state, second.wave_id, now=_clock)
    assert err.value.code is ErrorCode.state_conflict and "failed" in (err.value.message or "")


def test_fail_wave_marks_failed_with_reason_and_terminal_states_refuse(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    failed = fail_wave(state, wave.wave_id, reason="агенты легли, отчётов не будет", now=_clock)
    assert failed.status == FAILED and "агенты легли" in (failed.failure_reason or "")
    with pytest.raises(SwarmError) as err:  # failed → failed нельзя
        fail_wave(state, wave.wave_id, reason="ещё раз", now=_clock)
    assert err.value.code is ErrorCode.state_conflict


# --- Проверка «все REPORT готовы» и сборка по списку файлов ----------------------------------------------


def test_reports_status_tracks_readiness(tmp_path):
    state, agents, _base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a", "roy-b"], now=_clock)
    _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)
    status = reports_status(state, wave.wave_id, agents_root=agents)
    assert status["all_ready"] is False and status["ready"] == ["roy-a"] and status["missing"] == ["roy-b"]
    _make_agent(agents, "roy-b", REPORT_BAR, BAR_FILES)
    assert reports_status(state, wave.wave_id, agents_root=agents)["all_ready"] is True


def test_collect_copies_only_listed_files_and_skips_infra(tmp_path):
    """Ключевое правило сборки: переносим ПО СПИСКУ ФАЙЛОВ из REPORT, а не всё из копии (не по диффам)."""
    state, agents, base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    root = _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)
    (root / "backend/tests/test_stray.py").parent.mkdir(parents=True, exist_ok=True)
    (root / "backend/tests/test_stray.py").write_text("не заявлен в отчёте\n", "utf-8")

    collected = collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)

    assert collected.status == COLLECTED
    # заявленные файлы перенесены с содержимым
    assert (base / "backend/swarmdeck/services/foo.py").read_text("utf-8") == "# foo\n"
    assert (base / "backend/tests/test_foo.py").exists()
    # незаяявленный файл из копии НЕ перенесён
    assert not (base / "backend/tests/test_stray.py").exists()
    # REPORT.md заявлен в списке, но это инфраструктурный файл копии — пропущен, не перенесён
    assert not (base / "REPORT.md").exists()
    assert not (base / "PROMPT.txt").exists() and not (base / "agent.log").exists()
    slot = collected.agents[0]
    assert slot.applied == ("backend/swarmdeck/services/foo.py", "backend/tests/test_foo.py")
    assert slot.skipped_infra == ("REPORT.md",)


def test_collect_requires_all_reports_and_keeps_state(tmp_path):
    state, agents, base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a", "roy-b"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)  # roy-b без отчёта
    with pytest.raises(SwarmError) as err:
        collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)
    assert err.value.code is ErrorCode.state_conflict and "roy-b" in (err.value.message or "")
    assert roy_master.get_wave(load_chain(state), wave.wave_id).status == RUNNING  # состояние не сдвинулось
    assert not (base / "backend/swarmdeck/services/foo.py").exists()  # ничего не перенесено


def test_collect_rejects_report_off_contract(tmp_path):
    state, agents, base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    _make_agent(agents, "roy-a", REPORT_INCOMPLETE, FOO_FILES)
    with pytest.raises(SwarmError) as err:
        collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)
    assert err.value.code is ErrorCode.validation_error
    assert "не по контракту" in (err.value.message or "")


def test_collect_rejects_missing_listed_file_and_zone_conflict(tmp_path):
    state, agents, base = _dirs(tmp_path)
    # заявленного файла нет в копии
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    root = _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)
    (root / "backend/tests/test_foo.py").unlink()
    with pytest.raises(SwarmError) as err:
        collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)
    assert err.value.code is ErrorCode.not_found

    # два агента заявили один и тот же файл
    state2, agents2, base2 = _dirs(tmp_path / "second")
    wave2 = register_wave(state2, name="волна-2", agents=["roy-a", "roy-b"], now=_clock)
    start_wave(state2, wave2.wave_id, now=_clock)
    _make_agent(agents2, "roy-a", REPORT_OK, FOO_FILES)
    _make_agent(agents2, "roy-b", REPORT_OK, FOO_FILES)  # тот же список — конфликт зон
    with pytest.raises(SwarmError) as err2:
        collect_wave(state2, wave2.wave_id, agents_root=agents2, base_root=base2, now=_clock)
    assert err2.value.code is ErrorCode.state_conflict and "конфликт зон" in (err2.value.message or "")
    assert roy_master.get_wave(load_chain(state2), wave2.wave_id).status == RUNNING


# --- Прогон тестов и гейт «предыдущая волна зелёная» -------------------------------------------------------


def _collect_one(state: Path, agents: Path, base: Path, name="roy-a", report=REPORT_OK, files=None):
    wave = register_wave(state, name="волна-1", agents=[name], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    _make_agent(agents, name, report, files if files is not None else FOO_FILES)
    return collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)


async def test_run_tests_green_integrates_and_records_outcome(tmp_path):
    state, agents, base = _dirs(tmp_path)
    collected = _collect_one(state, agents, base)
    store = MemStore()
    wave, statement = await run_tests(
        state, collected.wave_id, specs=[SPEC], runner=FakeRunner(PYTEST_GREEN), repo_root=base, store=store, now=_clock
    )
    assert statement.verdict == "green" and wave.status == INTEGRATED
    assert wave.test is not None
    assert wave.test.verdict == "green" and wave.test.passed == 30 and wave.test.failed == 0
    assert wave.test.artifact_id == "mem-1"  # ведомость сохранена, ссылка зафиксирована
    assert wave.failure_reason is None


async def test_run_tests_red_fails_and_blocks_next_wave_until_green(tmp_path):
    """Гейт роя: красный прогон по волне → следующая не стартует, пока эта не позеленеет."""
    state, agents, base = _dirs(tmp_path)
    collected = _collect_one(state, agents, base)
    wave, statement = await run_tests(
        state, collected.wave_id, specs=[SPEC], runner=FakeRunner(PYTEST_RED, exit_code=1), repo_root=base, now=_clock
    )
    assert statement.verdict == "red" and wave.status == FAILED
    assert wave.test is not None and wave.test.failed == 1
    assert "прогон красный" in (wave.failure_reason or "")

    with pytest.raises(SwarmError) as err:  # красный прогон по предыдущей — вторая не ставится
        register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    assert "failed" in (err.value.message or "") and "не ставится" in (err.value.message or "")

    # исправление той же волной: пересборка (failed → collected) и повторный прогон
    recollected = collect_wave(state, wave.wave_id, agents_root=agents, base_root=base, now=_clock)
    assert recollected.status == COLLECTED
    green, _statement = await run_tests(
        state, wave.wave_id, specs=[SPEC], runner=FakeRunner(PYTEST_GREEN), repo_root=base, now=_clock
    )
    assert green.status == INTEGRATED
    nxt = register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)  # гейт снят
    started = start_wave(state, nxt.wave_id, now=_clock)
    assert started.status == RUNNING


async def test_run_tests_requires_collected_state(tmp_path):
    state, agents, _base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)
    with pytest.raises(SwarmError) as err:  # прогон по несобранной волне
        await run_tests(state, wave.wave_id, specs=[SPEC], runner=FakeRunner(PYTEST_GREEN), repo_root=agents, now=_clock)
    assert err.value.code is ErrorCode.state_conflict


# --- Ретроспектива в память роя ----------------------------------------------------------------------------


def test_retrospective_records_carry_facts():
    state_wave = roy_master.Wave(
        wave_id="w1", name="волна-1", seq=1, status=INTEGRATED,
        agents=(roy_master.AgentSlot("roy-a"), roy_master.AgentSlot("roy-b")),
        created_at="2026-10-17T00:00:00+00:00", updated_at="2026-10-17T01:00:00+00:00",
        test=roy_master.TestRecord("green", "run-1", 30, 0, 0, 0, None, "2026-10-17T01:00:00+00:00"),
    )
    records = build_retrospective_records(
        state_wave, [AgentOutcome("roy-a", steps=250, rework_rounds=1, note="ревьюер вернул один раз")]
    )
    assert records[0].trust == "verified" and "волна-1" in records[0].source
    assert "итог integrated" in records[0].text and "прогон green" in records[0].text
    assert any("roy-a" in r.text and "rework 1" in r.text and "шагов 250" in r.text for r in records)
    # агент без rework и шагов отдельной записи не порождает
    assert not any("roy-b" in r.text for r in records[1:])


async def test_record_retrospective_writes_memory_once(tmp_path):
    state, agents, base = _dirs(tmp_path)
    collected = _collect_one(state, agents, base)
    memory_path = tmp_path / "docs" / "состояние" / "память-роя.md"
    wave, _statement = await run_tests(
        state, collected.wave_id, specs=[SPEC], runner=FakeRunner(PYTEST_GREEN), repo_root=base, now=_clock
    )
    result = record_retrospective(
        state,
        wave.wave_id,
        memory_path=memory_path,
        outcomes=[AgentOutcome("roy-a", steps=310, rework_rounds=2)],
        today=datetime(2026, 10, 17, tzinfo=UTC).date(),
        now=_clock,
    )
    assert result.diff.added and "Рой узнал" in result.summary_line
    memory = librarian.load_memory(memory_path)
    texts = [entry.text for entry in memory.entries]
    assert any("волна «волна-1»" in text and "итог integrated" in text for text in texts)
    assert any("rework 2" in text and "шагов 310" in text for text in texts)
    assert all(entry.trust == "verified" for entry in memory.entries)
    # ретроспектива фиксируется один раз
    with pytest.raises(SwarmError) as err:
        record_retrospective(state, wave.wave_id, memory_path=memory_path, now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    assert roy_master.get_wave(load_chain(state), wave.wave_id).retrospective_at is not None


def test_record_retrospective_requires_finished_wave_and_known_agents(tmp_path):
    state, agents, base = _dirs(tmp_path)
    wave = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, wave.wave_id, now=_clock)
    memory_path = tmp_path / "память.md"
    with pytest.raises(SwarmError) as err:  # волна ещё в работе
        record_retrospective(state, wave.wave_id, memory_path=memory_path, now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    fail_wave(state, wave.wave_id, reason="стоп", now=_clock)
    with pytest.raises(SwarmError) as err2:  # агент не из волны
        record_retrospective(
            state, wave.wave_id, memory_path=memory_path, outcomes=[AgentOutcome("roy-b", steps=1)], now=_clock
        )
    assert err2.value.code is ErrorCode.validation_error
    # и по failed-волне ретроспектива пишется (красная волна тоже закрывается ретроспективой)
    result = record_retrospective(state, wave.wave_id, memory_path=memory_path, now=_clock)
    assert any("итог failed" in entry.text for entry in result.diff.added)


# --- Автосцепка (один обход — один шаг) --------------------------------------------------------------------


async def test_sweep_collects_tests_and_starts_next_wave(tmp_path):
    state, agents, base = _dirs(tmp_path)
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, first.wave_id, now=_clock)
    _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)

    step1 = await sweep_chain(state, agents_root=agents, base_root=base, now=_clock)
    assert step1["action"] == "collected"
    assert roy_master.get_wave(load_chain(state), first.wave_id).status == COLLECTED

    step2 = await sweep_chain(
        state, agents_root=agents, base_root=base, specs=[SPEC], runner=FakeRunner(PYTEST_GREEN), repo_root=base, now=_clock
    )
    assert step2["action"] == "integrated" and step2["verdict"] == "green"

    register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)  # только после integrated
    step3 = await sweep_chain(state, agents_root=agents, base_root=base, now=_clock)
    assert step3["action"] == "started_next"  # автосцепка: предыдущая зелёная → следующая стартует
    chain = load_chain(state)
    assert chain.waves[0].status == INTEGRATED and chain.waves[1].status == RUNNING


async def test_sweep_blocked_on_red_and_waits_for_reports(tmp_path):
    state, agents, base = _dirs(tmp_path)
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, first.wave_id, now=_clock)

    waiting = await sweep_chain(state, agents_root=agents, base_root=base, now=_clock)
    assert waiting["action"] == "waiting_reports" and waiting["waiting"] == ["roy-a"]

    _make_agent(agents, "roy-a", REPORT_OK, FOO_FILES)
    await sweep_chain(state, agents_root=agents, base_root=base, now=_clock)  # collected
    red = await sweep_chain(
        state, agents_root=agents, base_root=base,
        specs=[SPEC], runner=FakeRunner(PYTEST_RED, exit_code=1), repo_root=base, now=_clock,
    )
    assert red["action"] == "failed" and red["verdict"] == "red"

    with pytest.raises(SwarmError) as err:  # красный прогон: следующая волна не ставится
        register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert err.value.code is ErrorCode.state_conflict and "failed" in (err.value.message or "")
    blocked = await sweep_chain(state, agents_root=agents, base_root=base, now=_clock)
    assert blocked["action"] == "blocked"  # цепочка стоит, пока волна не позеленеет
    assert load_chain(state).waves[0].status == FAILED


# --- Итог для владельца ------------------------------------------------------------------------------------


def test_render_wave_summary_covers_status_and_agents(tmp_path):
    state, agents, base = _dirs(tmp_path)
    collected = _collect_one(state, agents, base)
    text = render_wave_summary(collected)
    assert "волна-1" in text and COLLECTED in text
    assert "roy-a" in text and "перенесено файлов 2" in text
    assert "## Находки" in text and "## Предложения владельцу" in text


# --- Волновой гейт и правило «файл за одним агентом» (a14-wave-conflicts) -------------------------------------


def test_register_wave_rejected_when_previous_failed(tmp_path):
    """Приёмка: волна 2 при failed волне 1 отклоняется с понятной причиной."""
    state, _agents, _base = _dirs(tmp_path)
    first = register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    start_wave(state, first.wave_id, now=_clock)
    fail_wave(state, first.wave_id, reason="красный прогон", now=_clock)

    with pytest.raises(SwarmError) as err:
        register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    assert "failed" in (err.value.message or "") and "не ставится" in (err.value.message or "")
    assert [wave.name for wave in load_chain(state).waves] == ["волна-1"]


def test_register_wave_allowed_after_previous_integrated(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    register_wave(state, name="волна-1", agents=["roy-a"], now=_clock)
    _force_integrate(state)
    wave = register_wave(state, name="волна-2", agents=["roy-b"], now=_clock)
    assert wave.seq == 2 and wave.status == PENDING


def test_start_wave_rejects_overlapping_claims_before_launch(tmp_path):
    """Пересечение файлов проверяется ДО запуска: волна остаётся pending, агенты не стартуют."""
    state, _agents, _base = _dirs(tmp_path)
    wave = register_wave(
        state,
        name="волна-1",
        agents=["roy-a", "roy-b"],
        files={
            "roy-a": ["backend/swarmdeck/services/one.py"],
            "roy-b": ["backend/swarmdeck/services/one.py", "backend/swarmdeck/services/two.py"],
        },
        now=_clock,
    )
    with pytest.raises(SwarmError) as err:
        start_wave(state, wave.wave_id, now=_clock)
    assert err.value.code is ErrorCode.state_conflict
    assert "конфликт зон" in (err.value.message or "") and "подмодул" in (err.value.message or "")
    assert roy_master.get_wave(load_chain(state), wave.wave_id).status == PENDING


def test_wave_claim_plan_defers_second_application(tmp_path):
    """Вторая заявка на тот же файл — deferred с причиной и владельцем зоны."""
    state, _agents, _base = _dirs(tmp_path)
    wave = register_wave(
        state,
        name="волна-1",
        agents=["roy-a", "roy-b", "roy-c"],
        files={
            "roy-a": ["backend/shared.py"],
            "roy-b": ["backend/shared.py", "backend/b.py"],
            "roy-c": ["backend/c.py"],
        },
        now=_clock,
    )
    decisions = roy_master.wave_claim_plan(wave)
    by_agent = {decision.agent: decision for decision in decisions}
    assert by_agent["roy-a"].status == PENDING
    assert by_agent["roy-b"].status == "deferred"
    assert by_agent["roy-b"].blocker == "roy-a"
    assert "backend/shared.py" in (by_agent["roy-b"].reason or "")
    assert "подмодул" in (by_agent["roy-b"].reason or "")
    assert by_agent["roy-c"].status == PENDING


def test_register_wave_validates_claim_agents_and_paths(tmp_path):
    state, _agents, _base = _dirs(tmp_path)
    with pytest.raises(SwarmError) as err:  # заявка от агента вне волны
        register_wave(state, name="волна", agents=["roy-a"], files={"roy-b": ["x.py"]}, now=_clock)
    assert err.value.code is ErrorCode.validation_error
    with pytest.raises(SwarmError):  # абсолютный путь/траверсал
        register_wave(state, name="волна", agents=["roy-a"], files={"roy-a": ["../x.py"]}, now=_clock)
