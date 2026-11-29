"""harness-keeper: реестр карантина (постановка, дедуп, снятие), deselect-список для
qa_runner, свежесть PG-шаблона, ведомость единого формата.

Реальные прогоны, файловая система сервера и PostgreSQL здесь не используются: реестр —
памятью или tmp_path, БД — подменённым connect (ФС/БД замоканы), время подменяется."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from swarmdeck.services.harness_keeper import (
    FileQuarantineStore,
    FileTemplateProbe,
    QuarantineEntry,
    SqlTemplateProbe,
    TemplateStatus,
    admit,
    admit_from_qa_statement,
    apply_quarantine,
    assess_template,
    deselect_args,
    deselect_list,
    release,
    render_statement_markdown,
    statement_from_dict,
    statement_to_dict,
    sweep,
)
from swarmdeck.services.qa_runner import Finding as QaFinding
from swarmdeck.services.qa_runner import Statement as QaStatement
from swarmdeck.services.qa_runner import default_runs
from swarmdeck.wire.errors import SwarmError

NOW = datetime(2026, 10, 17, 12, 0, 0, tzinfo=UTC)


def _clock() -> datetime:
    return NOW


class MemQuarantineStore:
    """QuarantineStore в памяти: реестр без файла."""

    def __init__(self) -> None:
        self.entries: list[QuarantineEntry] = []
        self.saves = 0

    def load(self) -> tuple[QuarantineEntry, ...]:
        return tuple(self.entries)

    def save(self, entries) -> None:
        self.entries = list(entries)
        self.saves += 1


def _qa_statement(*findings: QaFinding) -> QaStatement:
    return QaStatement(
        run_id="qa-1",
        started_at=NOW.isoformat(),
        finished_at=NOW.isoformat(),
        code_revision="rev1",
        verdict="red",
        runs=(),
        findings=findings,
        actions=(),
        proposals=(),
    )


# --- постановка в карантин и дедуп ----------------------------------------------------------------------


def test_admit_creates_entry_with_reason_date_and_author():
    store = MemQuarantineStore()
    entry, created = admit(
        store,
        "backend/tests/test_budget.py::test_checks_quota",
        "AssertionError: assert 0 > 0",
        by="qa-runner",
        now=NOW,
    )
    assert created is True
    assert entry.test == "backend/tests/test_budget.py::test_checks_quota"
    assert entry.reason == "AssertionError: assert 0 > 0"
    assert entry.quarantined_at == NOW.isoformat()
    assert entry.quarantined_by == "qa-runner"
    assert store.load() == (entry,)


def test_admit_is_idempotent_per_nodeid_no_duplicates():
    """Дедуп: повторная постановка того же теста не плодит записей и не переписывает первую."""
    store = MemQuarantineStore()
    first, created_first = admit(store, "tests/test_x.py::test_a", "первый раз", by="qa-runner", now=NOW)
    later = NOW + timedelta(hours=3)
    second, created_second = admit(store, "tests/test_x.py::test_a", "второй раз", by="harness-keeper", now=later)
    assert created_first is True and created_second is False
    assert second == first  # запись первая: причина, дата и автор не переписываются
    assert store.load() == (first,)
    admit(store, "tests/test_x.py::test_b", "другой тест", by="qa-runner", now=later)
    assert [e.test for e in store.load()] == ["tests/test_x.py::test_a", "tests/test_x.py::test_b"]


def test_admit_validates_subject_and_actor():
    store = MemQuarantineStore()
    with pytest.raises(SwarmError):
        admit(store, "   ", "причина", by="qa-runner", now=NOW)
    with pytest.raises(SwarmError):
        admit(store, "tests/test_x.py::test_a\nINJECTED", "причина", by="qa-runner", now=NOW)
    with pytest.raises(SwarmError):
        admit(store, "tests/test_x.py::test_a", "причина", by="", now=NOW)
    with pytest.raises(SwarmError):
        admit(store, "tests/test_x.py::test_a", "причина", by="qa-runner", now=NOW.replace(tzinfo=None))


def test_admit_redacts_secret_like_reason():
    store = MemQuarantineStore()
    entry, _ = admit(
        store,
        "tests/test_x.py::test_a",
        "упал с ключом sk-proj-abcdefghijklmnopqrstuvwxyz0123456789abcdefgh",
        by="qa-runner",
        now=NOW,
    )
    assert "sk-proj-" not in entry.reason


# --- снятие с карантина ------------------------------------------------------------------------------------


def test_release_removes_only_the_named_test():
    store = MemQuarantineStore()
    admit(store, "tests/test_x.py::test_a", "а", by="qa-runner", now=NOW)
    admit(store, "tests/test_x.py::test_b", "б", by="qa-runner", now=NOW)
    assert release(store, "tests/test_x.py::test_a") is True
    assert [e.test for e in store.load()] == ["tests/test_x.py::test_b"]
    assert release(store, "tests/test_x.py::test_a") is False  # второй раз — уже не в карантине


# --- файл реестра (мок ФС — tmp_path) ---------------------------------------------------------------------


def test_file_store_roundtrip_and_missing_file_is_empty(tmp_path):
    path = tmp_path / "quarantine.json"
    store = FileQuarantineStore(path)
    assert store.load() == ()  # нет файла — пустой реестр
    entry, _ = admit(store, "tests/test_x.py::test_a[param 1]", "причина", by="qa-runner", now=NOW)
    assert FileQuarantineStore(path).load() == (entry,)  # перечитывается с диска


def test_file_store_rejects_foreign_version_and_broken_json(tmp_path):
    path = tmp_path / "quarantine.json"
    path.write_text('{"version": 999, "entries": []}', "utf-8")
    with pytest.raises(SwarmError):
        FileQuarantineStore(path).load()
    path.write_text("{битый json", "utf-8")
    with pytest.raises(SwarmError):
        FileQuarantineStore(path).load()
    path.write_text('{"version": 1, "entries": [{"test": "a::b"}]}', "utf-8")  # нет даты
    with pytest.raises(SwarmError):
        FileQuarantineStore(path).load()


# --- применение карантина к прогону (deselect-список для qa_runner) ----------------------------------------


def test_deselect_list_is_sorted_and_deduplicated():
    entries = (
        QuarantineEntry("tests/test_z.py::test_z", "r", NOW.isoformat(), "qa-runner"),
        QuarantineEntry("tests/test_a.py::test_a", "r", NOW.isoformat(), "qa-runner"),
        QuarantineEntry("tests/test_a.py::test_a", "r", NOW.isoformat(), "qa-runner"),
    )
    assert deselect_list(entries) == ("tests/test_a.py::test_a", "tests/test_z.py::test_z")
    assert deselect_args(entries) == (
        "--deselect",
        "tests/test_a.py::test_a",
        "--deselect",
        "tests/test_z.py::test_z",
    )


def test_apply_quarantine_appends_deselect_only_to_pytest_runs(tmp_path):
    store = MemQuarantineStore()
    admit(store, "backend/tests/test_x.py::test_flaky", "флаки", by="qa-runner", now=NOW)
    specs = apply_quarantine(default_runs(tmp_path), store.load())
    by_name = {spec.name: spec for spec in specs}
    backend = by_name["backend-unit"]
    assert backend.command[-2:] == ("--deselect", "backend/tests/test_x.py::test_flaky")
    panel = by_name["panel-test"]
    assert "--deselect" not in panel.command  # generic-парсер панели флагов pytest не понимает
    # пустой карантин — прогоны без изменений
    empty = apply_quarantine(default_runs(tmp_path), ())
    assert [s.command for s in empty] == [s.command for s in default_runs(tmp_path)]


def test_admit_from_qa_statement_takes_only_harness_keeper_findings():
    store = MemQuarantineStore()
    statement = _qa_statement(
        QaFinding(kind="flaky", subject="tests/test_x.py::test_a", zone="backend", detail="упал", route="harness-keeper"),
        QaFinding(kind="flaky_recovered", subject="tests/test_x.py::test_b", zone="backend", detail="прошёл", route="harness-keeper"),
        QaFinding(kind="new_failure", subject="tests/test_x.py::test_c", zone="backend", detail="новое", route="conductor"),
        QaFinding(kind="slowdown", subject="backend-unit", zone="backend", detail="медленно", route="conductor"),
    )
    admitted = admit_from_qa_statement(store, statement, now=NOW)
    assert [entry.test for entry, created in admitted] == ["tests/test_x.py::test_a", "tests/test_x.py::test_b"]
    assert all(created for _entry, created in admitted)
    assert all(entry.quarantined_by == "qa-runner" for entry in store.load())
    # повтор той же ведомости — дедуп, реестр не растёт
    again = admit_from_qa_statement(store, statement, now=NOW + timedelta(hours=1))
    assert [created for _entry, created in again] == [False, False]
    assert len(store.load()) == 2


# --- свежесть PG-шаблона (моки ФС/БД) ----------------------------------------------------------------------


def test_file_template_probe_reads_mtime_and_missing_file(tmp_path):
    stamp = tmp_path / "pg_template.stamp"
    stamp.write_text("обновлён\n")
    os.utime(stamp, (NOW.timestamp(), NOW.timestamp()))
    status = FileTemplateProbe(stamp)()
    assert status.refreshed_at == NOW
    assert status.source.startswith("file:")
    missing = FileTemplateProbe(tmp_path / "нет-файла")()
    assert missing.refreshed_at is None and "не читается" in missing.detail


class _FakeConn:
    """Мок psycopg-соединения: одна консервированная строка ответа (или исключение)."""

    def __init__(self, row=None, error: Exception | None = None) -> None:
        self._row = row
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, _query):
        return self

    def fetchone(self):
        return self._row


def test_sql_template_probe_reads_timestamp_from_table():
    probe = SqlTemplateProbe("postgresql://example/db", connect=lambda _dsn: _FakeConn(row=(NOW,)))
    status = probe()
    assert status.refreshed_at == NOW and status.source == "table"
    naive = SqlTemplateProbe(
        "postgresql://example/db", connect=lambda _dsn: _FakeConn(row=(NOW.replace(tzinfo=None),))
    )
    assert naive().refreshed_at == NOW  # наивный timestamptz читается как UTC


def test_sql_template_probe_empty_wrong_type_and_db_error_give_no_mark():
    empty = SqlTemplateProbe("postgresql://example/db", connect=lambda _dsn: _FakeConn(row=None))
    assert empty().refreshed_at is None and "не записана" in empty().detail
    wrong = SqlTemplateProbe("postgresql://example/db", connect=lambda _dsn: _FakeConn(row=("2026-10-17",)))
    assert wrong().refreshed_at is None and "тип" in wrong().detail

    def _down(_dsn):
        raise psycopg.OperationalError("базы нет")

    broken = SqlTemplateProbe("postgresql://example/db", connect=_down)
    assert broken().refreshed_at is None and "OperationalError" in broken().detail


def test_assess_template_fresh_stale_missing_and_future():
    fresh = assess_template(TemplateStatus("file:x", NOW - timedelta(hours=3)), NOW)
    assert fresh == ()
    stale = assess_template(TemplateStatus("file:x", NOW - timedelta(days=2)), NOW)
    assert [f.kind for f in stale] == ["template_stale"] and stale[0].route == "conductor"
    missing = assess_template(TemplateStatus("table", None, "отметка не записана"), NOW)
    assert [f.kind for f in missing] == ["template_mark_missing"] and "не записана" in missing[0].detail
    future = assess_template(TemplateStatus("file:x", NOW + timedelta(hours=2)), NOW)
    assert [f.kind for f in future] == ["template_mark_in_future"]


# --- ведомость (единый формат) ------------------------------------------------------------------------------


class MemStatementStore:
    def __init__(self) -> None:
        self.statements = []

    def load_latest(self):
        return self.statements[-1] if self.statements else None

    def save(self, statement):
        self.statements.append(statement)
        return f"mem-{len(self.statements)}"


def test_sweep_green_with_empty_quarantine_and_fresh_template(tmp_path):
    stamp = tmp_path / "stamp"
    stamp.write_text("x")
    os.utime(stamp, (NOW.timestamp(), NOW.timestamp()))
    statement = sweep(
        quarantine_store=MemQuarantineStore(),
        template_probe=FileTemplateProbe(stamp),
        now=_clock,
    )
    assert statement.verdict == "green"
    assert statement.findings == ()
    assert any("карантин: 0 тестов" in a for a in statement.actions)
    assert any("PG-шаблон: отметка" in c for c in statement.checked)


def test_sweep_red_on_stale_template_and_reports_aged_quarantine(tmp_path):
    store = MemQuarantineStore()
    admit(store, "tests/test_x.py::test_a", "флаки", by="qa-runner", now=NOW - timedelta(days=8))
    old_stamp = tmp_path / "stamp"
    old_stamp.write_text("x")
    old = (NOW - timedelta(days=3)).timestamp()
    os.utime(old_stamp, (old, old))
    statements = MemStatementStore()
    statement = sweep(
        quarantine_store=store,
        template_probe=FileTemplateProbe(old_stamp),
        now=_clock,
        store=statements,
    )
    assert statement.verdict == "red"
    kinds = {f.kind for f in statement.findings}
    assert kinds == {"template_stale", "quarantine_aged"}
    assert any("застрявших в карантине: 1" in a for a in statement.actions)
    assert any("Главному" in a for a in statement.actions)
    assert any("ведомость сохранена артефактом mem-1" in a for a in statement.actions)
    assert any("PG-шаблон" in p for p in statement.proposals)


def test_sweep_normalizes_naive_dates_from_data_instead_of_typeerror():
    """К-3: наивные даты из данных (запись реестра, отметка probe) читаются как UTC —
    обход не падает TypeError, а честно считает возраст."""
    store = MemQuarantineStore()
    store.entries = [
        # наивная дата (без смещения), 9 дней до NOW — дольше недельного лимита карантина
        QuarantineEntry("tests/test_x.py::test_a", "флаки", "2026-10-08T12:00:00", "qa-runner"),
    ]
    naive_mark = (NOW - timedelta(days=3)).replace(tzinfo=None)  # наивная отметка, 3 дня назад
    statement = sweep(
        quarantine_store=store,
        template_probe=lambda: TemplateStatus("table", naive_mark),
        now=_clock,
    )
    kinds = {f.kind for f in statement.findings}
    assert kinds == {"quarantine_aged", "template_stale"}
    assert statement.verdict == "red"
    assert any("возраст 3 дн." in c for c in statement.checked)


def test_assess_template_accepts_naive_mark_as_utc():
    """К-3: assess_template нормализует наивную отметку и наивный now перед сравнением."""
    naive_mark = (NOW - timedelta(days=2)).replace(tzinfo=None)
    stale = assess_template(TemplateStatus("table", naive_mark), NOW)
    assert [f.kind for f in stale] == ["template_stale"]
    fresh = assess_template(
        TemplateStatus("table", naive_mark + timedelta(days=2)), NOW.replace(tzinfo=None)
    )
    assert fresh == ()


def test_sweep_unreadable_registry_is_red_not_exception(tmp_path):
    path = tmp_path / "quarantine.json"
    path.write_text("{битый json", "utf-8")
    statement = sweep(quarantine_store=FileQuarantineStore(path), now=_clock)
    assert statement.verdict == "red"
    assert [f.kind for f in statement.findings] == ["registry_unreadable"]
    # без probe шаблон честно «не проверялся», с предложением подключить
    assert any("не проверялся" in c for c in statement.checked)
    assert any("подключить проверку свежести" in p for p in statement.proposals)


def test_statement_roundtrip_and_markdown_format():
    store = MemQuarantineStore()
    admit(store, "tests/test_x.py::test_a", "флаки от qa-runner", by="qa-runner", now=NOW)
    statement = sweep(
        quarantine_store=store,
        template_probe=lambda: TemplateStatus("table", NOW - timedelta(hours=2)),
        now=_clock,
    )
    restored = statement_from_dict(statement_to_dict(statement))
    assert restored == statement
    md = render_statement_markdown(statement)
    for section in ("## Период", "## Что проверено", "## Находки", "## Действия", "## Предложения"):
        assert section in md
    assert "## Карантин" in md and "tests/test_x.py::test_a" in md and "qa-runner" in md
    assert "## PG-шаблон" in md


def test_statement_from_dict_rejects_foreign_format():
    with pytest.raises(SwarmError):
        statement_from_dict({"version": 999, "run_id": "x"})
    with pytest.raises(SwarmError):
        statement_from_dict("не словарь")
