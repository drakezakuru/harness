"""Merge-queue сборщика: контракт отчёта, порядок «одна ветка за раз», конфликт зон, ведомость (PostgreSQL)."""

import uuid

import pytest

from swarmdeck.services import integrator_queue as iq
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=601)
INTEGRATOR = uuid.UUID(int=602)

FULL_REPORT = """# Отчёт агента

## Что сделано
- оба пункта задания

## Созданные и изменённые файлы
- backend/swarmdeck/services/foo.py — новый сервис

## Точки подключения
- services/jobs.py, build_registry: registry["foo"] = JobSpec(foo)

## Миграции
Не требуются.

## Команды проверки
- `pytest backend/tests/test_foo.py -q` → 3 passed

## Что не вышло
Ничего, всё получилось.
"""

CHECKS = ({"command": "pytest backend/tests/test_foo.py -q", "outcome": "3 passed"},)


@pytest.fixture
def storage(tmp_path):
    return ArtifactStorage(tmp_path / "store")


async def submit(sessionmaker, storage, *, agent="agent-a", report=FULL_REPORT, files=("a/x.py",)):
    return await iq.submit(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, agent=agent, report=report, files=files
    )


# --- контракт отчёта (чистые функции) ---


def test_validate_report_contract_accepts_full_report():
    assert iq.validate_report_contract(FULL_REPORT) == []


def test_validate_report_contract_lists_missing_sections():
    gaps = iq.validate_report_contract("# Отчёт\n\n## Что сделано\n- пункт\n")
    assert gaps == [
        "нет раздела «Полный список созданных и изменённых файлов»",
        "нет раздела «Точки подключения дословно»",
        "нет раздела «Нужные миграции»",
        "нет раздела «Команды проверки и их итог»",
        "нет раздела «Что не вышло и почему»",
    ]


def test_validate_report_contract_flags_empty_section():
    gaps = iq.validate_report_contract(FULL_REPORT.replace("Не требуются.\n", ""))
    assert gaps == ["раздел «Нужные миграции» пуст"]


def test_validate_report_contract_counts_subheadings_as_section_body():
    nested = FULL_REPORT.replace(
        "- services/jobs.py, build_registry: registry[\"foo\"] = JobSpec(foo)",
        "### services/jobs.py\nВ build_registry добавить registry[\"foo\"] = JobSpec(foo)",
    )
    assert iq.validate_report_contract(nested) == []  # раздел из одних подзаголовков — не пустой


def test_normalize_files_rejects_bad_paths_and_dedupes():
    assert iq.normalize_files(["a/x.py", "a/x.py", "b\\y.py"]) == ("a/x.py", "b/y.py")
    for bad in ([], ["../x.py"], ["/etc/passwd"], ["a//../x.py"], [""], [42], "a/x.py"):
        with pytest.raises(SwarmError) as exc:
            iq.normalize_files(bad)
        assert exc.value.code is ErrorCode.validation_error


# --- приём заявок ---


async def test_full_report_enters_queue_as_pending(sessionmaker, storage):
    entry = await submit(sessionmaker, storage)
    assert entry["status"] == "pending" and entry["missing"] == [] and entry["reason"] is None
    assert entry["files"] == ["a/x.py"] and entry["version"] == 1
    listed = await iq.list_entries(sessionmaker, storage, owner_id=OWNER)
    assert [item["entry_id"] for item in listed] == [entry["entry_id"]]


async def test_incomplete_report_is_rejected_with_gap_list(sessionmaker, storage):
    entry = await submit(sessionmaker, storage, report="# Отчёт\n\n## Что сделано\n- пункт\n")
    assert entry["status"] == "rejected"
    assert entry["missing"] == [
        "нет раздела «Полный список созданных и изменённых файлов»",
        "нет раздела «Точки подключения дословно»",
        "нет раздела «Нужные миграции»",
        "нет раздела «Команды проверки и их итог»",
        "нет раздела «Что не вышло и почему»",
    ]
    assert "неполный отчёт" in entry["reason"] and "Точки подключения" in entry["reason"]
    with pytest.raises(SwarmError) as exc:  # отклонённая заявка не берётся в работу
        await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert exc.value.code is ErrorCode.not_found


# --- порядок очереди: одна ветка за раз ---


async def test_one_branch_at_a_time_in_submission_order(sessionmaker, storage):
    first = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    second = await submit(sessionmaker, storage, agent="agent-b", files=("b/y.py",))

    applying = await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert applying["entry_id"] == first["entry_id"] and applying["status"] == "applying"

    with pytest.raises(SwarmError) as exc:  # вторая ветка, пока первая в работе
        await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert exc.value.code is ErrorCode.state_conflict

    done = await iq.mark_done(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=first["entry_id"], checks=CHECKS
    )
    assert done["status"] == "done" and done["checks"] == list(CHECKS)

    applying = await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert applying["entry_id"] == second["entry_id"]


async def test_mark_done_requires_applying_and_verbatim_checks(sessionmaker, storage):
    entry = await submit(sessionmaker, storage)
    with pytest.raises(SwarmError) as exc:  # ещё не в работе
        await iq.mark_done(
            sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=entry["entry_id"], checks=CHECKS
        )
    assert exc.value.code is ErrorCode.state_conflict
    await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    for bad in ([], [{}], [{"command": "pytest -q"}], [{"command": "", "outcome": "1 passed"}]):
        with pytest.raises(SwarmError) as exc:
            await iq.mark_done(
                sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=entry["entry_id"], checks=bad
            )
        assert exc.value.code is ErrorCode.validation_error


# --- конфликт зон ---


async def test_zone_conflict_defers_younger_entry(sessionmaker, storage):
    first = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    deferred = await submit(sessionmaker, storage, agent="agent-b", files=("a/x.py", "b/y.py"))
    third = await submit(sessionmaker, storage, agent="agent-c", files=("c/z.py",))

    assert deferred["status"] == "deferred"
    assert first["entry_id"] in deferred["reason"] and "a/x.py" in deferred["reason"]
    assert "кто раньше встал в очередь" in deferred["reason"]
    assert third["status"] == "pending"  # без пересечений очередь не тормозит


async def test_promote_after_done_keeps_fifo_between_deferred(sessionmaker, storage):
    first = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    second = await submit(sessionmaker, storage, agent="agent-b", files=("a/x.py",))
    third = await submit(sessionmaker, storage, agent="agent-c", files=("a/x.py",))
    assert second["status"] == third["status"] == "deferred"  # третья ждёт и за второй

    await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    await iq.mark_done(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=first["entry_id"], checks=CHECKS
    )
    assert await iq.promote(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR) == [second["entry_id"]]
    entries = {item["entry_id"]: item["status"] for item in await iq.list_entries(sessionmaker, storage, owner_id=OWNER)}
    assert entries[second["entry_id"]] == "pending" and entries[third["entry_id"]] == "deferred"

    applying = await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert applying["entry_id"] == second["entry_id"]  # раньше встала — раньше пошла
    await iq.mark_done(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=second["entry_id"], checks=CHECKS
    )
    assert await iq.promote(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR) == [third["entry_id"]]


async def test_reject_frees_the_zone_and_is_final(sessionmaker, storage):
    first = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    second = await submit(sessionmaker, storage, agent="agent-b", files=("a/x.py",))

    rejected = await iq.reject(
        sessionmaker,
        storage,
        owner_id=OWNER,
        created_by=INTEGRATOR,
        entry_id=first["entry_id"],
        reasons=["проверки автора упали: 2 failed"],
    )
    assert rejected["status"] == "rejected" and "2 failed" in rejected["reason"]
    with pytest.raises(SwarmError) as exc:  # финальное состояние не двигается
        await iq.reject(
            sessionmaker,
            storage,
            owner_id=OWNER,
            created_by=INTEGRATOR,
            entry_id=first["entry_id"],
            reasons=["повторно"],
        )
    assert exc.value.code is ErrorCode.state_conflict

    assert await iq.promote(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR) == [second["entry_id"]]
    applying = await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert applying["entry_id"] == second["entry_id"]


# --- ведомость сборки ---


async def test_ledger_format_and_storage(sessionmaker, storage):
    done = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    await iq.begin_next(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    await iq.mark_done(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, entry_id=done["entry_id"], checks=CHECKS
    )
    await submit(sessionmaker, storage, agent="agent-b", report="# Отчёт\n\n## Что сделано\n- пункт\n")

    ledger = await iq.build_ledger(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, period="2026-10-17, сборка №1"
    )
    text = ledger["text"]
    assert "Период: 2026-10-17, сборка №1" in text
    for heading in ("## Что проверено", "## Находки", "## Действия", "## Предложения владельцу"):
        assert heading in text
    assert "done: 1" in text and "rejected: 1" in text
    assert "`pytest backend/tests/test_foo.py -q` → 3 passed" in text  # итог проверок дословно
    assert "deploy — только по слову владельца" in text
    assert ledger["entries"] == 2 and ledger["artifact_id"] is not None

    unstored = await iq.build_ledger(
        sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR, period="черновик", store=False
    )
    assert unstored["artifact_id"] is None


async def test_sweep_promotes_and_counts(sessionmaker, storage):
    first = await submit(sessionmaker, storage, agent="agent-a", files=("a/x.py",))
    await submit(sessionmaker, storage, agent="agent-b", files=("a/x.py",))
    await iq.reject(
        sessionmaker,
        storage,
        owner_id=OWNER,
        created_by=INTEGRATOR,
        entry_id=first["entry_id"],
        reasons=["брак"],
    )
    result = await iq.sweep(sessionmaker, storage, owner_id=OWNER, created_by=INTEGRATOR)
    assert result["promoted"] == 1
    assert result["counts"] == {"applying": 0, "deferred": 0, "done": 0, "pending": 1, "rejected": 1}


# --- предполётная проверка до запуска волны (a14-wave-conflicts) ----------------------------------------------


def test_preflight_defers_second_claim_on_same_file():
    result = iq.preflight(["a/x.py", "b/y.py"], [("entry-1", ["a/x.py"])])
    assert result["status"] == iq.DEFERRED
    assert "entry-1" in (result["reason"] or "") and "a/x.py" in (result["reason"] or "")
    assert result["blocker"] == "entry-1"


def test_preflight_allows_distinct_files():
    result = iq.preflight(["b/y.py"], [("entry-1", ["a/x.py"])])
    assert result["status"] == iq.PENDING and result["reason"] is None


def test_preflight_rejects_bad_paths():
    with pytest.raises(SwarmError) as err:
        iq.preflight(["../escape.py"], [])
    assert err.value.code is ErrorCode.validation_error
