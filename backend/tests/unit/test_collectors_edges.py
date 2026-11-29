"""Границы collectors без БД: подставные сессия и хранилище вместо PostgreSQL.

Фейки разбирают запрос по тексту SQL, как соседние unit-тесты (см. test_setup_status_edges.py);
`collect_once` получает подменённый `transaction`, читающий то же хранилище. Сеть и БД не нужны.
"""

from __future__ import annotations

import dataclasses
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from swarmdeck.core.models.source_items import SourceCursorRow, SourceItemRow
from swarmdeck.services import collectors
from swarmdeck.services.collectors import (
    FloodWait,
    RawItem,
    ReadResult,
    SessionMissing,
    SessionRevoked,
    SourceState,
    SourceStatus,
)
from swarmdeck.testing.factories import digest
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=UTC)
WEB, TG = "web:acme-free-list", "telegram:freebies_channel"
MAX_PAUSE_SECONDS = 24 * 3600


def _param(stmt, prefix):
    """Первый параметр запроса с нужным именем (select: `source_ref_1`, insert: `source_ref`)."""
    for key, value in stmt.compile().params.items():
        if key == prefix or key.startswith(prefix + "_"):
            return value
    return None


class FakeDB:
    """Хранилище в памяти: курсоры по source_ref, элементы списком; конфликты — по ux-индексам."""

    def __init__(self, now=NOW):
        self.now = now
        self.cursors: dict[str, SourceCursorRow] = {}
        self.items: list[SourceItemRow] = []
        self.insert_conflict = False  # имитация: параллельный приём успел раньше

    def add_cursor(self, source_ref, source_type="web", *, cursor=None, status="active",
                   not_before=None, revision=1):
        row = SourceCursorRow(
            source_ref=source_ref, source_type=source_type, cursor=cursor, status=status,
            not_before=not_before, revision=revision, updated_at=self.now,
        )
        self.cursors[source_ref] = row
        return row

    def add_item(self, source_ref, remote_item_id, content_hash, *, revision=1,
                 artifact_id=None, fetched_at=None):
        row = SourceItemRow(
            item_id=uuid.uuid4(), source_ref=source_ref, remote_item_id=remote_item_id,
            content_hash=content_hash, published_at=None, fetched_at=fetched_at or self.now,
            artifact_id=artifact_id, revision=revision, last_changed_at=self.now,
        )
        self.items.append(row)
        return row

    def find_item(self, source_ref, remote_item_id, content_hash):
        for row in self.items:
            if row.source_ref != source_ref:
                continue
            if remote_item_id is not None:
                if row.remote_item_id == remote_item_id:
                    return row
            elif row.remote_item_id is None and row.content_hash == content_hash:
                return row
        return None

    def insert_cursor(self, params):  # ON CONFLICT DO NOTHING
        if params["source_ref"] not in self.cursors:
            self.add_cursor(params["source_ref"], params["source_type"])

    def insert_item(self, params):  # ON CONFLICT DO NOTHING RETURNING item_id
        if self.insert_conflict:
            return None
        if self.find_item(params["source_ref"], params["remote_item_id"], params["content_hash"]):
            return None
        row = SourceItemRow(**params, revision=1, last_changed_at=self.now)
        self.items.append(row)
        return row.item_id


class FakeSession:
    """Минимальный AsyncSession: scalar/execute отвечают по содержимому запроса."""

    def __init__(self, db):
        self.db = db

    async def scalar(self, stmt):
        sql = str(stmt)
        if "clock_timestamp" in sql:  # db_now
            return self.db.now
        if "INSERT INTO source_items" in sql:
            return self.db.insert_item(stmt.compile().params)
        if "FROM source_cursors" in sql:
            return self.db.cursors.get(_param(stmt, "source_ref"))
        if "FROM source_items" in sql:
            return self.db.find_item(
                _param(stmt, "source_ref"), _param(stmt, "remote_item_id"), _param(stmt, "content_hash")
            )
        raise AssertionError(f"неожиданный запрос: {sql}")

    async def execute(self, stmt):
        sql = str(stmt)
        if "INSERT INTO source_cursors" in sql:
            self.db.insert_cursor(stmt.compile().params)
            return None
        raise AssertionError(f"неожиданный запрос: {sql}")

    async def flush(self):
        pass  # строки в хранилище изменяются сразу, как объекты настоящей сессии


class ScriptedReader:
    """Ридер по сценарию: Exception из списка поднимается; лишний вызов падает сам."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def read(self, source_ref, cursor):
        self.calls.append((source_ref, cursor))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _item(text, remote=None, **kw):
    return RawItem(content_hash=digest(text), remote_item_id=remote, **kw)


def _patch_transaction(monkeypatch, db):
    """collect_once ходит в ту же память через подменённый transaction."""

    @asynccontextmanager
    async def fake_transaction(_sessionmaker):
        yield FakeSession(db)

    monkeypatch.setattr(collectors, "transaction", fake_transaction)


async def _refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value


# ---- регистрация и состояние источника -----------------------------------------------------------------


@pytest.mark.parametrize("source_type", ["web", "telegram"])
async def test_register_source_creates_active_source(source_type):
    db = FakeDB()
    state = await collectors.register_source(FakeSession(db), WEB, source_type)
    assert state.source_ref == WEB and state.source_type == source_type
    assert state.status is SourceStatus.active and state.allowed is True
    assert state.cursor is None and state.not_before is None
    assert db.cursors[WEB].revision == 1


@pytest.mark.parametrize("source_type", ["ftp", "", "WEB", "web "])
async def test_register_source_rejects_unknown_type(source_type):
    db = FakeDB()
    await _refused(ErrorCode.validation_error, collectors.register_source(FakeSession(db), WEB, source_type))
    assert db.cursors == {}  # источник не создан даже на уровне хранилища


async def test_register_source_is_idempotent_and_keeps_cursor():
    db = FakeDB()
    session = FakeSession(db)
    await collectors.register_source(session, WEB, "web")
    db.cursors[WEB].cursor = "c5"  # сборщик уже поработал
    state = await collectors.register_source(session, WEB, "web")
    assert state.cursor == "c5" and db.cursors[WEB].revision == 1  # повтор — не сброс и не ревизия


async def test_register_source_with_other_type_conflicts_and_keeps_row():
    db = FakeDB()
    db.add_cursor(WEB, "web", cursor="c7")
    await _refused(ErrorCode.state_conflict, collectors.register_source(FakeSession(db), WEB, "telegram"))
    row = db.cursors[WEB]
    assert row.source_type == "web" and row.cursor == "c7"


async def test_check_source_reports_state():
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c3")
    state = await collectors.check_source(FakeSession(db), TG)
    assert state.status is SourceStatus.active and state.allowed is True and state.cursor == "c3"


@pytest.mark.parametrize("not_before, allowed", [
    (NOW - timedelta(seconds=1), True),
    (NOW, True),  # пауза закончилась ровно сейчас
    (NOW + timedelta(seconds=1), False),
])
async def test_pause_boundary_makes_source_allowed_exactly_at_deadline(not_before, allowed):
    db = FakeDB()
    db.add_cursor(WEB, "web", not_before=not_before)
    state = await collectors.check_source(FakeSession(db), WEB)
    assert state.allowed is allowed and state.status is SourceStatus.active


@pytest.mark.parametrize("status", ["session_missing", "session_revoked", "disabled"])
async def test_not_active_status_is_never_allowed(status):
    db = FakeDB()
    db.add_cursor(WEB, "web", status=status)
    state = await collectors.check_source(FakeSession(db), WEB)
    assert state.status is SourceStatus(status) and state.allowed is False


# ---- пауза и статусы сессии ----------------------------------------------------------------------------


@pytest.mark.parametrize("seconds", [1, MAX_PAUSE_SECONDS])
async def test_pause_accepts_boundary_seconds(seconds):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    state = await collectors.pause_source(FakeSession(db), TG, seconds)
    assert state.not_before == NOW + timedelta(seconds=seconds)
    assert db.cursors[TG].cursor == "c1"  # пауза не трогает курсор
    assert db.cursors[TG].revision == 2


@pytest.mark.parametrize("bad", [0, -5, MAX_PAUSE_SECONDS + 1, 10**7, "60", True, 1.5, None])
async def test_pause_rejects_out_of_range_seconds(bad):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    await _refused(ErrorCode.validation_error, collectors.pause_source(FakeSession(db), TG, bad))
    assert db.cursors[TG].not_before is None and db.cursors[TG].revision == 1


async def test_pause_only_grows_and_equal_pause_is_a_no_op():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    session = FakeSession(db)
    long = await collectors.pause_source(session, TG, 600)
    assert long.not_before == NOW + timedelta(seconds=600) and db.cursors[TG].revision == 2
    shorter = await collectors.pause_source(session, TG, 30)
    assert shorter.not_before == long.not_before  # короткая пауза не сокращает длинную
    same = await collectors.pause_source(session, TG, 600)
    assert same.not_before == long.not_before  # равная граница — тоже без изменений
    assert db.cursors[TG].revision == 2  # ни одна из холостых пауз ревизию не подняла


async def test_pause_after_expired_pause_sets_new_deadline():
    db = FakeDB()
    db.add_cursor(TG, "telegram", not_before=NOW - timedelta(seconds=5))
    state = await collectors.pause_source(FakeSession(db), TG, 30)
    assert state.not_before == NOW + timedelta(seconds=30)


@pytest.mark.parametrize("status", ["session_missing", "session_revoked", "disabled", SourceStatus.session_revoked])
async def test_mark_session_stops_source_and_keeps_cursor(status):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c9")
    state = await collectors.mark_session(FakeSession(db), TG, status)
    assert state.status is SourceStatus(status) and state.allowed is False
    assert db.cursors[TG].cursor == "c9" and db.cursors[TG].revision == 2


@pytest.mark.parametrize("status", ["active", SourceStatus.active, "weird", "", None])
async def test_mark_session_rejects_active_and_garbage(status):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c9")
    await _refused(ErrorCode.validation_error, collectors.mark_session(FakeSession(db), TG, status))
    row = db.cursors[TG]
    assert row.status == "active" and row.revision == 1  # «включить» — не ручка ридера


async def test_reactivate_source_clears_status_and_pause_but_keeps_cursor():
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c3", status="session_revoked",
                  not_before=NOW + timedelta(hours=1))
    state = await collectors.reactivate_source(FakeSession(db), TG)
    assert state.status is SourceStatus.active and state.allowed is True and state.not_before is None
    row = db.cursors[TG]
    assert row.status == "active" and row.not_before is None and row.cursor == "c3" and row.revision == 2


@pytest.mark.parametrize("call", [
    lambda s: collectors.check_source(s, TG),
    lambda s: collectors.pause_source(s, TG, 60),
    lambda s: collectors.mark_session(s, TG, "disabled"),
    lambda s: collectors.reactivate_source(s, TG),
    lambda s: collectors.record_batch(s, TG, [], expected_cursor=None, new_cursor=None),
])
async def test_unknown_source_is_not_found_everywhere(call):
    await _refused(ErrorCode.not_found, call(FakeSession(FakeDB())))


# ---- приём пачки ---------------------------------------------------------------------------------------


async def test_record_batch_rejects_moved_cursor_with_field_error():
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    with pytest.raises(SwarmError) as caught:
        await collectors.record_batch(FakeSession(db), TG, [], expected_cursor=None, new_cursor="c2")
    assert caught.value.code is ErrorCode.state_conflict
    assert caught.value.field_errors == [FieldError(field="cursor", code="moved")]
    assert db.cursors[TG].cursor == "c1"


@pytest.mark.parametrize("status, not_before", [
    ("session_missing", None),
    ("session_revoked", None),
    ("disabled", None),
    ("active", NOW + timedelta(seconds=60)),  # пауза — тоже «нельзя принимать»
])
async def test_record_batch_refuses_not_allowed_source(status, not_before):
    db = FakeDB()
    db.add_cursor(TG, "telegram", status=status, not_before=not_before)
    with pytest.raises(SwarmError) as caught:
        await collectors.record_batch(
            FakeSession(db), TG, [_item("пост", "1")], expected_cursor=None, new_cursor="c1"
        )
    assert caught.value.code is ErrorCode.state_conflict
    assert db.items == []


@pytest.mark.parametrize("bad_hash", ["not-a-digest", "sha256:" + "0" * 63, "sha256:" + "A" * 64, None, 123])
async def test_record_batch_rejects_bad_digest(bad_hash):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    item = RawItem(content_hash=bad_hash, remote_item_id="1")
    await _refused(
        ErrorCode.validation_error,
        collectors.record_batch(FakeSession(db), TG, [item], expected_cursor=None, new_cursor="c1"),
    )
    assert db.items == [] and db.cursors[TG].cursor is None  # ничего не принято, курсор на месте


@pytest.mark.parametrize("blank", ["", "  ", "\t"])
async def test_record_batch_rejects_blank_remote_id(blank):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    item = RawItem(content_hash=digest("пост"), remote_item_id=blank)
    await _refused(
        ErrorCode.validation_error,
        collectors.record_batch(FakeSession(db), TG, [item], expected_cursor=None, new_cursor="c1"),
    )
    assert db.items == []


async def test_record_batch_validates_whole_batch_before_storing_anything():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    batch = [_item("хороший пост", "1"), RawItem(content_hash="bad", remote_item_id="2")]
    await _refused(
        ErrorCode.validation_error,
        collectors.record_batch(FakeSession(db), TG, batch, expected_cursor=None, new_cursor="c1"),
    )
    assert db.items == [] and db.cursors[TG].cursor is None  # частичного приёма нет


async def test_record_batch_moves_cursor_on_empty_batch():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    report = await collectors.record_batch(FakeSession(db), TG, [], expected_cursor=None, new_cursor="c1")
    assert (report.new, report.changed, report.duplicates, report.cursor) == ([], [], 0, "c1")
    row = db.cursors[TG]
    assert row.cursor == "c1" and row.revision == 2 and row.updated_at == NOW


async def test_record_batch_can_reset_cursor_to_none():
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    report = await collectors.record_batch(
        FakeSession(db), TG, [], expected_cursor="c1", new_cursor=None
    )
    assert db.cursors[TG].cursor is None and report.cursor is None


async def test_record_batch_accepts_new_items_in_order_with_defaults():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    artifact = uuid.uuid4()
    batch = [_item("пост A", "101"), _item("строка без id"), _item("пост B", "102", artifact_id=artifact)]
    report = await collectors.record_batch(
        FakeSession(db), TG, batch, expected_cursor=None, new_cursor="c1"
    )
    assert report.cursor == "c1" and report.changed == [] and report.duplicates == 0
    assert all(type(item_id) is uuid.UUID for item_id in report.new)
    assert report.new == [row.item_id for row in db.items]  # порядок пачки сохранён
    first, second, third = db.items
    assert first.remote_item_id == "101" and second.remote_item_id is None
    assert first.fetched_at == NOW  # без fetched_at — время БД
    assert third.artifact_id == artifact


async def test_record_batch_respects_explicit_timestamps():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    published = datetime(2026, 10, 9, tzinfo=UTC)
    fetched = datetime(2026, 10, 10, tzinfo=UTC)
    item = RawItem(content_hash=digest("пост"), remote_item_id="1",
                   published_at=published, fetched_at=fetched)
    await collectors.record_batch(FakeSession(db), TG, [item], expected_cursor=None, new_cursor="c1")
    row = db.items[0]
    assert row.published_at == published and row.fetched_at == fetched


async def test_record_batch_repeat_is_duplicate_not_a_new_item():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    db.add_item(TG, "101", digest("пост A"))
    report = await collectors.record_batch(
        FakeSession(db), TG, [_item("пост A", "101")], expected_cursor=None, new_cursor="c1"
    )
    assert report.new == [] and report.changed == [] and report.duplicates == 1
    assert len(db.items) == 1 and db.items[0].revision == 1  # элемент не тронут


async def test_record_batch_notices_edit_and_bumps_revision():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    before = NOW - timedelta(hours=2)
    existing = db.add_item(TG, "102", digest("пост B"), fetched_at=before)
    fetched = NOW - timedelta(hours=1)
    item = RawItem(content_hash=digest("пост B — правка"), remote_item_id="102", fetched_at=fetched)
    report = await collectors.record_batch(
        FakeSession(db), TG, [item], expected_cursor=None, new_cursor="c1"
    )
    assert report.changed == [existing.item_id] and report.new == [] and report.duplicates == 0
    assert existing.content_hash == digest("пост B — правка")  # изменение не потеряно
    assert existing.revision == 2 and existing.last_changed_at == NOW
    assert existing.fetched_at == fetched
    assert len(db.items) == 1


async def test_record_batch_edit_keeps_artifact_when_new_one_is_missing():
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    kept = uuid.uuid4()
    existing = db.add_item(TG, "102", digest("v1"), artifact_id=kept)
    await collectors.record_batch(
        FakeSession(db), TG, [_item("v2", "102")], expected_cursor="c1", new_cursor="c2"
    )
    assert existing.artifact_id == kept  # None не затирает известный artifact
    fresh = uuid.uuid4()
    await collectors.record_batch(
        FakeSession(db), TG, [_item("v3", "102", artifact_id=fresh)], expected_cursor="c2", new_cursor="c3"
    )
    assert existing.artifact_id == fresh and existing.revision == 3


async def test_content_item_with_new_text_is_a_new_item_not_an_edit():
    db = FakeDB()
    db.add_cursor(WEB, "web")
    db.add_item(WEB, None, digest("строка 1"))
    report = await collectors.record_batch(
        FakeSession(db), WEB, [_item("строка 1"), _item("строка 1 (изменена)")],
        expected_cursor=None, new_cursor="c1",
    )
    assert report.duplicates == 1 and len(report.new) == 1 and report.changed == []
    assert len(db.items) == 2  # у строк нет id: изменённое содержимое — новый элемент


async def test_same_remote_id_twice_in_batch_counts_once_and_first_wins():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    batch = [_item("первая версия", "101"), _item("вторая версия", "101"), _item("другой пост", "102")]
    report = await collectors.record_batch(
        FakeSession(db), TG, batch, expected_cursor=None, new_cursor="c1"
    )
    assert len(report.new) == 2 and report.duplicates == 1
    stored = {row.remote_item_id: row.content_hash for row in db.items}
    assert stored["101"] == digest("первая версия")  # повтор в пачке не доезжает до хранилища


async def test_same_content_twice_in_batch_counts_once():
    db = FakeDB()
    db.add_cursor(WEB, "web")
    batch = [_item("одна строка"), _item("одна строка"), _item("другая")]
    report = await collectors.record_batch(
        FakeSession(db), WEB, batch, expected_cursor=None, new_cursor="c1"
    )
    assert len(report.new) == 2 and report.duplicates == 1 and len(db.items) == 2


async def test_concurrent_insert_race_counts_as_duplicate():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    db.insert_conflict = True  # параллельный приём успел между select и insert
    report = await collectors.record_batch(
        FakeSession(db), TG, [_item("пост", "1")], expected_cursor=None, new_cursor="c1"
    )
    assert report.new == [] and report.duplicates == 1 and db.items == []


async def test_remote_id_is_stored_verbatim_without_trimming():
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    session = FakeSession(db)
    await collectors.record_batch(session, TG, [_item("пост", " 101 ")], expected_cursor=None, new_cursor="c1")
    assert db.items[0].remote_item_id == " 101 "
    again = await collectors.record_batch(session, TG, [_item("пост", " 101 ")],
                                          expected_cursor="c1", new_cursor="c2")
    assert again.duplicates == 1  # повтор того же значения — дубль
    other = await collectors.record_batch(session, TG, [_item("пост", "101")],
                                          expected_cursor="c2", new_cursor="c3")
    assert len(other.new) == 1  # значение без пробелов — другой элемент


# ---- один проход ---------------------------------------------------------------------------------------


async def test_collect_once_collects_and_moves_cursor(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)
    reader = ScriptedReader(ReadResult([_item("пост A", "1"), _item("пост B", "2")], "c2"))
    outcome = await collectors.collect_once(object(), TG, reader)
    assert outcome.kind == "collected" and outcome.reason is None
    assert reader.calls == [(TG, None)]
    assert outcome.report.cursor == "c2" and len(outcome.report.new) == 2
    assert db.cursors[TG].cursor == "c2" and db.cursors[TG].revision == 2


async def test_collect_once_second_run_is_all_duplicates(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)
    result = ReadResult([_item("пост A", "1"), _item("пост B", "2")], "c2")
    reader = ScriptedReader(result, result)
    await collectors.collect_once(object(), TG, reader)
    second = await collectors.collect_once(object(), TG, reader)
    assert second.kind == "collected"
    assert second.report.new == [] and second.report.changed == [] and second.report.duplicates == 2
    assert len(db.items) == 2  # идемпотентно: повтор не плодит элементы


async def test_collect_once_unknown_source_raises_not_found(monkeypatch):
    _patch_transaction(monkeypatch, FakeDB())
    await _refused(ErrorCode.not_found, collectors.collect_once(object(), "web:nobody", ScriptedReader()))


@pytest.mark.parametrize("status, not_before, reason", [
    ("active", NOW + timedelta(seconds=60), "paused"),
    ("session_missing", None, "session_missing"),
    ("session_revoked", None, "session_revoked"),
    ("disabled", None, "disabled"),
])
async def test_collect_once_skips_not_allowed_source_without_reading(
    monkeypatch, status, not_before, reason
):
    db = FakeDB()
    db.add_cursor(TG, "telegram", status=status, not_before=not_before)
    _patch_transaction(monkeypatch, db)
    reader = ScriptedReader()  # пустой сценарий: любое чтение упадёт само
    outcome = await collectors.collect_once(object(), TG, reader)
    assert outcome.kind == "skipped" and outcome.reason == reason and outcome.report is None
    assert reader.calls == []


async def test_collect_once_reports_conflict_when_cursor_moves_mid_read(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)

    class MovingReader:
        async def read(self, source_ref, cursor):
            db.cursors[TG].cursor = "moved"  # параллельный сборщик сдвинул курсор, пока мы читали
            return ReadResult([_item("пост", "1")], "c2")

    outcome = await collectors.collect_once(object(), TG, MovingReader())
    assert outcome.kind == "conflict" and outcome.reason == "cursor_moved_or_paused"
    assert db.items == [] and db.cursors[TG].cursor == "moved"  # пачка не принята


async def test_collect_once_flood_wait_pauses_and_keeps_cursor(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    _patch_transaction(monkeypatch, db)
    reader = ScriptedReader(FloodWait(120))
    outcome = await collectors.collect_once(object(), TG, reader)
    assert outcome.kind == "paused" and outcome.reason == "flood_wait" and outcome.report is None
    assert reader.calls == [(TG, "c1")]
    row = db.cursors[TG]
    assert row.not_before == NOW + timedelta(seconds=120)
    assert row.cursor == "c1" and row.status == "active"  # курсор и статус не тронуты


@pytest.mark.parametrize("seconds, expected", [(0, 1), (1, 1), (10**9, MAX_PAUSE_SECONDS)])
async def test_collect_once_flood_wait_is_bounded(monkeypatch, seconds, expected):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)
    outcome = await collectors.collect_once(object(), TG, ScriptedReader(FloodWait(seconds)))
    assert outcome.kind == "paused"
    assert db.cursors[TG].not_before == NOW + timedelta(seconds=expected)


async def test_collect_once_does_not_read_during_pause_and_resumes_after(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    _patch_transaction(monkeypatch, db)
    await collectors.collect_once(object(), TG, ScriptedReader(FloodWait(60)))
    silent = ScriptedReader()
    during = await collectors.collect_once(object(), TG, silent)
    assert during.kind == "skipped" and during.reason == "paused" and silent.calls == []

    db.now = NOW + timedelta(seconds=61)  # пауза прошла
    reader = ScriptedReader(ReadResult([_item("новый пост", "2")], "c2"))
    resumed = await collectors.collect_once(object(), TG, reader)
    assert resumed.kind == "collected" and reader.calls == [(TG, "c1")]  # читаем с сохранённого курсора


async def test_collect_once_session_missing_stops_only_that_source(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    db.add_cursor(WEB, "web")
    _patch_transaction(monkeypatch, db)
    outcome = await collectors.collect_once(object(), TG, ScriptedReader(SessionMissing()))
    assert outcome.kind == "session_missing" and outcome.report is None
    assert db.cursors[TG].status == "session_missing"

    silent = ScriptedReader()
    again = await collectors.collect_once(object(), TG, silent)
    assert again.kind == "skipped" and again.reason == "session_missing" and silent.calls == []

    healthy = await collectors.collect_once(object(), WEB, ScriptedReader(ReadResult([_item("стр")], None)))
    assert healthy.kind == "collected"  # остальные источники работают


async def test_collect_once_session_revoked_logs_and_stops(monkeypatch, caplog):
    db = FakeDB()
    db.add_cursor(TG, "telegram", cursor="c1")
    _patch_transaction(monkeypatch, db)
    reader = ScriptedReader(SessionRevoked())
    with caplog.at_level("WARNING", logger="swarmdeck.collectors"):
        outcome = await collectors.collect_once(object(), TG, reader)
    assert outcome.kind == "session_revoked" and reader.calls == [(TG, "c1")]
    assert db.cursors[TG].status == "session_revoked" and db.cursors[TG].cursor == "c1"
    assert "вход и смена аккаунта не выполняются" in caplog.text


async def test_collect_once_propagates_unexpected_reader_error(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)
    with pytest.raises(RuntimeError, match="сеть упала"):
        await collectors.collect_once(object(), TG, ScriptedReader(RuntimeError("сеть упала")))


async def test_collect_once_propagates_batch_validation_error_instead_of_conflict(monkeypatch):
    db = FakeDB()
    db.add_cursor(TG, "telegram")
    _patch_transaction(monkeypatch, db)
    reader = ScriptedReader(ReadResult([RawItem(content_hash="bad")], "c1"))
    with pytest.raises(SwarmError) as caught:
        await collectors.collect_once(object(), TG, reader)
    assert caught.value.code is ErrorCode.validation_error  # не превращается в "conflict"
    assert db.items == []


# ---- ошибки хранилища и DTO ----------------------------------------------------------------------------


async def test_register_source_hides_integrity_error_as_state_conflict():
    class BadExecute(FakeSession):
        async def execute(self, stmt):
            raise IntegrityError("INSERT", {}, Exception("duplicate"))

    await _refused(
        ErrorCode.state_conflict, collectors.register_source(BadExecute(FakeDB()), TG, "telegram")
    )


async def test_check_source_hides_sqlalchemy_error_as_authority_unavailable():
    class BadScalar(FakeSession):
        async def scalar(self, stmt):
            raise SQLAlchemyError("connection lost")

    db = FakeDB()
    db.add_cursor(TG, "telegram")
    await _refused(ErrorCode.authority_unavailable, collectors.check_source(BadScalar(db), TG))


async def test_missing_db_clock_is_authority_unavailable():
    db = FakeDB(now=None)  # clock_timestamp() вернул NULL
    db.add_cursor(TG, "telegram")
    await _refused(ErrorCode.authority_unavailable, collectors.check_source(FakeSession(db), TG))
    await _refused(
        ErrorCode.authority_unavailable, collectors.register_source(FakeSession(db), "web:new", "web")
    )


def test_flood_wait_carries_seconds():
    wait = FloodWait(42)
    assert wait.seconds == 42 and str(wait) == "flood wait 42"


def test_raw_item_and_source_state_are_frozen():
    item = RawItem(content_hash=digest("x"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        item.content_hash = digest("y")
    state = SourceState(WEB, "web", None, SourceStatus.active, None, allowed=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        state.cursor = "c1"


def test_reader_protocol_has_no_way_to_send():
    names = set(dir(collectors.Reader)) - set(dir(object))
    assert "read" in names and not {n for n in names if "send" in n or "join" in n or "post" in n}
