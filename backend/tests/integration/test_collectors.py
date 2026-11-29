"""FIND-02 на PostgreSQL: курсор + хеш, идемпотентный приём, restart-safe сдвиг, пауза FloodWait, статус сессии (T02-A…E)."""

import asyncio
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RETENTION
from swarmdeck.services import collectors
from swarmdeck.services.collectors import (
    FloodWait,
    RawItem,
    ReadResult,
    SessionMissing,
    SessionRevoked,
    SourceStatus,
)
from swarmdeck.testing.factories import digest
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

WEB, TG, TG2 = "web:acme-free-list", "telegram:freebies_channel", "telegram:other_channel"


def item(text_: str, remote=None) -> RawItem:
    return RawItem(content_hash=digest(text_), remote_item_id=remote, published_at=datetime(2026, 10, 9, tzinfo=UTC))


class ScriptedReader:
    """Подставной ридер: отдаёт заготовленные ответы; методов отправки у него нет (обращение к ним — ошибка теста)."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    async def read(self, source_ref, cursor):
        self.calls.append((source_ref, cursor))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def __getattr__(self, name):
        raise AssertionError(f"ридер только читает: обращение к {name}")


@pytest.fixture
async def sources(sessionmaker):
    async with transaction(sessionmaker) as session:
        for ref, kind in ((WEB, "web"), (TG, "telegram"), (TG2, "telegram")):
            await collectors.register_source(session, ref, kind)
    return sessionmaker


async def rows(owner_sessionmaker, sql, **params):
    async with transaction(owner_sessionmaker) as session:
        return (await session.execute(text(sql), params)).all()


async def refused(code, awaitable):
    with pytest.raises(SwarmError) as caught:
        await awaitable
    assert caught.value.code is code, caught.value


async def test_a_second_read_without_changes_brings_nothing_new_but_an_edited_line_is_noticed(sources, owner_sessionmaker):
    first = await collectors.collect_once(sources, WEB, ScriptedReader(ReadResult([item("строка 1"), item("строка 2")], "c1")))
    assert first.kind == "collected" and len(first.report.new) == 2

    second = await collectors.collect_once(sources, WEB, ScriptedReader(ReadResult([item("строка 1"), item("строка 2")], "c1")))
    assert second.report.new == [] and second.report.changed == [] and second.report.duplicates == 2  # T02-A

    edited = await collectors.collect_once(sources, WEB, ScriptedReader(ReadResult([item("строка 1"), item("строка 2 (изменена)")], "c1")))
    assert len(edited.report.new) == 1 and edited.report.duplicates == 1  # у строк нет id: изменённая — новое содержимое
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 3


async def test_a_repeated_post_id_never_duplicates_and_an_edited_post_is_not_lost(sources, owner_sessionmaker):
    reader = ScriptedReader(
        ReadResult([item("пост A", "101"), item("пост B", "102")], "102"),
        ReadResult([item("пост A", "101"), item("пост B", "102")], "102"),
        ReadResult([item("пост A", "101"), item("пост B — правка: акция закончилась", "102")], "102"),
    )
    await collectors.collect_once(sources, TG, reader)
    again = await collectors.collect_once(sources, TG, reader)
    assert again.report.new == [] and again.report.duplicates == 2
    edited = await collectors.collect_once(sources, TG, reader)
    assert len(edited.report.changed) == 1 and edited.report.new == []  # изменение существующего поста замечено и не потеряно
    (stored,) = await rows(owner_sessionmaker, "SELECT revision, content_hash FROM source_items WHERE remote_item_id = '102'")
    assert stored.revision == 2 and stored.content_hash == digest("пост B — правка: акция закончилась")
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 2


async def test_a_failure_between_insert_and_cursor_update_leaves_no_duplicate_and_skips_nothing(sources, owner_sessionmaker):
    batch = [item("пост 1", "1"), item("пост 2", "2")]
    with pytest.raises(RuntimeError):
        async with transaction(sources) as session:
            await collectors.record_batch(session, TG, batch, expected_cursor=None, new_cursor="2")
            raise RuntimeError("сбой до фиксации курсора")  # T02-B: вставка и курсор откатываются вместе
    assert await rows(owner_sessionmaker, "SELECT 1 FROM source_items") == []
    assert (await rows(owner_sessionmaker, "SELECT cursor FROM source_cursors WHERE source_ref = :r", r=TG))[0].cursor is None

    retry = await collectors.collect_once(sources, TG, ScriptedReader(ReadResult(batch, "2")))
    assert len(retry.report.new) == 2  # ни дубля, ни пропуска
    # повтор уже зафиксированной пачки со СТАРЫМ курсором отклоняется: перечитай с нового
    async with transaction(sources) as session:
        await refused(ErrorCode.state_conflict, collectors.record_batch(session, TG, batch, expected_cursor=None, new_cursor="2"))
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 2


async def test_two_parallel_collectors_of_the_same_source_store_each_item_once(sources, owner_sessionmaker):
    batch = [item(f"пост {i}", str(i)) for i in range(8)]

    async def run():
        return await collectors.collect_once(sources, TG, ScriptedReader(ReadResult(batch, "7")))

    outcomes = await asyncio.gather(run(), run(), run())
    kinds = sorted(o.kind for o in outcomes)
    assert kinds.count("collected") >= 1 and set(kinds) <= {"collected", "conflict"}
    assert sum(len(o.report.new) for o in outcomes if o.report) == 8
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 8


async def test_a_missing_session_stops_only_that_source_and_nothing_is_ever_sent(sources, owner_sessionmaker):
    broken = ScriptedReader(SessionMissing())
    outcome = await collectors.collect_once(sources, TG, broken)
    assert outcome.kind == "session_missing"
    async with transaction(sources) as session:
        assert (await collectors.check_source(session, TG)).status is SourceStatus.session_missing
    again = await collectors.collect_once(sources, TG, ScriptedReader())  # пустой сценарий: читать нельзя
    assert again.kind == "skipped" and again.reason == "session_missing"

    healthy = await collectors.collect_once(sources, TG2, ScriptedReader(ReadResult([item("другой канал", "1")], "1")))
    web = await collectors.collect_once(sources, WEB, ScriptedReader(ReadResult([item("сайт")], None)))
    assert healthy.kind == web.kind == "collected"  # T02-C: остальные источники работают
    # ридер не имеет метода отправки: попытка вызвать его падает (spy в ScriptedReader)
    with pytest.raises(AssertionError):
        await broken.send_message("всем привет")


async def test_flood_wait_pauses_the_source_until_it_ends_and_keeps_the_cursor(sources, owner_sessionmaker):
    await collectors.collect_once(sources, TG, ScriptedReader(ReadResult([item("пост", "1")], "1")))
    flooded = ScriptedReader(FloodWait(120))
    outcome = await collectors.collect_once(sources, TG, flooded)
    assert outcome.kind == "paused" and len(flooded.calls) == 1

    silent = ScriptedReader()
    during = await collectors.collect_once(sources, TG, silent)
    assert during.kind == "skipped" and during.reason == "paused" and silent.calls == []  # T02-D: до конца паузы запросов нет
    (state,) = await rows(owner_sessionmaker, "SELECT cursor, not_before > now() + interval '100 seconds' AS long_pause FROM source_cursors WHERE source_ref = :r", r=TG)
    assert state.cursor == "1" and state.long_pause is True  # курсор не потерян

    async with transaction(owner_sessionmaker) as session:  # «прошло 120 секунд»
        await session.execute(text("UPDATE source_cursors SET not_before = now() - interval '1 second', revision = revision + 1 WHERE source_ref = :r"), {"r": TG})
    after = ScriptedReader(ReadResult([item("новый пост", "2")], "2"))
    resumed = await collectors.collect_once(sources, TG, after)
    assert resumed.kind == "collected" and after.calls == [(TG, "1")]  # читаем с сохранённого курсора


async def test_the_pause_only_grows_and_is_bounded(sources):
    async with transaction(sources) as session:
        long = await collectors.pause_source(session, TG, 600)
        shorter = await collectors.pause_source(session, TG, 30)
        assert shorter.not_before == long.not_before  # короткая пауза не сокращает длинную
        for bad in (0, -5, 10**7, "60", True):
            await refused(ErrorCode.validation_error, collectors.pause_source(session, TG, bad))


async def test_a_revoked_session_stops_the_source_without_relogin_or_secrets_and_waits_for_the_owner(sources, caplog):
    reader = ScriptedReader(SessionRevoked())
    with caplog.at_level("WARNING", logger="swarmdeck.collectors"):
        outcome = await collectors.collect_once(sources, TG, reader)
    assert outcome.kind == "session_revoked" and len(reader.calls) == 1
    assert "вход и смена аккаунта не выполняются" in caplog.text

    silent = ScriptedReader()
    assert (await collectors.collect_once(sources, TG, silent)).kind == "skipped" and silent.calls == []  # автологина нет
    async with transaction(sources) as session:
        await refused(ErrorCode.validation_error, collectors.mark_session(session, TG, "active"))  # «включить» — не ручка ридера
        revived = await collectors.reactivate_source(session, TG)  # только действие владельца
    assert revived.allowed is True
    assert (await collectors.collect_once(sources, TG, ScriptedReader(ReadResult([], None)))).kind == "collected"


async def test_batches_are_validated_and_unknown_sources_are_not_created_implicitly(sources, owner_sessionmaker):
    async with transaction(sources) as session:
        await refused(ErrorCode.not_found, collectors.record_batch(session, "web:nobody", [item("x")], expected_cursor=None, new_cursor=None))
        await refused(ErrorCode.not_found, collectors.check_source(session, "web:nobody"))
    for bad in (RawItem(content_hash="not-a-digest"), RawItem(content_hash=digest("x"), remote_item_id="  ")):
        async with transaction(sources) as session:
            await refused(ErrorCode.validation_error, collectors.record_batch(session, WEB, [bad], expected_cursor=None, new_cursor=None))
    async with transaction(sources) as session:
        await refused(ErrorCode.validation_error, collectors.register_source(session, "web:x", "ftp"))
        await refused(ErrorCode.state_conflict, collectors.register_source(session, WEB, "telegram"))  # тип не меняется
    assert await rows(owner_sessionmaker, "SELECT 1 FROM source_items") == []


async def test_the_same_text_twice_in_one_batch_is_one_item(sources, owner_sessionmaker):
    outcome = await collectors.collect_once(sources, WEB, ScriptedReader(ReadResult([item("одна строка"), item("одна строка"), item("другая")], None)))
    assert len(outcome.report.new) == 2 and outcome.report.duplicates == 1
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 2


async def test_disabling_a_source_keeps_its_cursor_and_items_and_retention_cannot_touch_cursors(sources, owner_sessionmaker, pg_db):
    await collectors.collect_once(sources, TG, ScriptedReader(ReadResult([item("пост", "1")], "1")))
    async with transaction(sources) as session:
        await collectors.mark_session(session, TG, "disabled")
    assert (await collectors.collect_once(sources, TG, ScriptedReader())).kind == "skipped"
    assert len(await rows(owner_sessionmaker, "SELECT 1 FROM source_items")) == 1  # откат адаптера: данные на месте

    engine = pg_db.engine(role=RETENTION)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session, session.begin():
            privileges = {
                table: bool((await session.execute(text(f"SELECT has_table_privilege(current_user, '{table}', 'DELETE')"))).scalar_one())
                for table in ("source_items", "source_cursors")
            }
    finally:
        await engine.dispose()
    assert privileges == {"source_items": True, "source_cursors": False}


def test_the_reader_protocol_has_no_way_to_send():
    names = set(dir(collectors.Reader)) - set(dir(object))
    assert "read" in names and not {n for n in names if "send" in n or "join" in n or "post" in n}
