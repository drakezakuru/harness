"""Поиск каналов (только свидетельство), нормализация метрик и чтение через клиента-подставку (без telethon и сети)."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_telegram_ingestion import OWNER, reader_source

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import collectors
from swarmdeck.services.telegram_ingestion import (
    ReadBatch,
    TelegramIngestion,
    TelethonReadTransport,
    normalize_metrics,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Transport:
    def __init__(self, candidates):
        self.candidates, self.calls = candidates, []

    async def discover(self, account_ref, query, limit):
        self.calls.append((account_ref, query, limit))
        return self.candidates


async def test_discovery_returns_candidates_as_evidence_and_registers_nothing(sessionmaker):
    account, _ = await reader_source(sessionmaker)
    candidates = [{"remote_id": str(i), "username": f"c{i}", "title": "Канал"} for i in range(70)]
    transport = Transport(candidates)
    result = await TelegramIngestion(sessionmaker, transport).discover(OWNER, account.id, "раздача ключей")
    assert result["registered"] is False and result["query"] == "раздача ключей" and len(result["candidates"]) == 50
    assert transport.calls == [(account.id, "раздача ключей", 50)]
    async with transaction(sessionmaker) as session:
        kinds = [r.kind for r in (await session.execute(select(TelegramRegistry))).scalars()]
    assert sorted(kinds) == ["account", "source"]  # новых каналов в реестре нет


async def test_discovery_refuses_a_secret_query_a_secret_in_candidates_a_pause_and_a_wrong_account(sessionmaker):
    account, source = await reader_source(sessionmaker)
    secret = "sk-" + "Ab3dE6gH" * 5
    transport = Transport([])
    ingestion = TelegramIngestion(sessionmaker, transport)
    with pytest.raises(SwarmError):
        await ingestion.discover(OWNER, account.id, f"ключ {secret}")
    assert transport.calls == []  # запрос с секретом не уходит транспорту
    with pytest.raises(SwarmError) as not_account:
        await ingestion.discover(OWNER, source.id, "x")
    assert not_account.value.code is ErrorCode.state_conflict
    with pytest.raises(SwarmError) as foreign:
        await ingestion.discover(uuid.uuid4(), account.id, "x")
    assert foreign.value.code is ErrorCode.not_found
    with pytest.raises(SwarmError):
        await TelegramIngestion(sessionmaker, Transport([{"remote_id": "1", "title": secret}])).discover(OWNER, account.id, "x")
    async with transaction(sessionmaker) as session:
        (await session.get(SystemControl, 1)).paused = True
    with pytest.raises(SwarmError) as paused:
        await ingestion.discover(OWNER, account.id, "x")
    assert paused.value.code is ErrorCode.system_paused


def test_metrics_are_normalized_and_bad_numbers_are_refused():
    assert normalize_metrics({}) == {"media": "text", "views": None, "forwards": None, "replies": None, "reactions": 0}
    full = normalize_metrics({"media": "photo", "views": 10, "reactions": 3, "grouped_id": "7", "custom_emoji_ids": ["1"], "junk": 1})
    assert full["views"] == 10 and full["grouped_id"] == "7" and full["custom_emoji_ids"] == ["1"] and "junk" not in full
    for bad in ({"views": -1}, {"views": 1.5}, {"views": "10"}, {"forwards": True}):
        with pytest.raises(SwarmError):
            normalize_metrics(bad)


def message(id_, text="текст", **extra):
    values = {"id": id_, "message": text, "date": datetime(2026, 10, 12, tzinfo=UTC), "action": None, "views": 5, "forwards": 1, "replies": SimpleNamespace(replies=2),
              "reactions": SimpleNamespace(results=[SimpleNamespace(count=3), SimpleNamespace(count=4)]), "media": None, "grouped_id": None, "entities": []}
    return SimpleNamespace(**{**values, **extra})


class Client:
    def __init__(self, fresh=(), recent=(), authorized=True, error=None):
        self.fresh, self.recent, self.authorized, self.error, self.calls = list(fresh), list(recent), authorized, error, []

    async def is_user_authorized(self):
        return self.authorized

    async def iter_messages(self, remote_id, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        for item in self.fresh if kwargs.get("reverse") else self.recent:
            yield item


async def test_the_reader_traverses_forward_skips_service_messages_and_refreshes_recent_ones():
    media = type("MessageMediaPhoto", (), {})()
    emoji = type("MessageEntityCustomEmoji", (), {})()
    emoji.document_id = 99
    client = Client(fresh=[message(11, media=media, grouped_id=77, entities=[emoji]), message(12, action=object()), message(13)], recent=[message(9), message(14), message(8, action=object())])
    batch = await TelethonReadTransport({"acc": client}).read("acc", "@source", "10", 100)
    assert isinstance(batch, ReadBatch) and batch.next_cursor == "13"  # служебное 12 курсор двигает, но в список не попадает
    assert [m.remote_id for m in batch.messages] == [11, 13, 9]  # 14 новее курсора-максимума — не берётся; служебное 8 пропущено
    first = batch.messages[0]
    assert first.metrics == {"views": 5, "forwards": 1, "replies": 2, "reactions": 7, "grouped_id": "77", "media": "photo", "custom_emoji_ids": ["99"]} and first.text == "текст"
    assert client.calls[0] == {"min_id": 10, "reverse": True, "limit": 100} and client.calls[1] == {"max_id": 11, "limit": 30}


async def test_the_reader_maps_missing_revoked_flood_and_other_failures_to_distinct_outcomes():
    with pytest.raises(collectors.SessionMissing):
        await TelethonReadTransport({}).read("acc", "@s", None, 10)
    with pytest.raises(collectors.SessionRevoked):
        await TelethonReadTransport({"acc": Client(authorized=False)}).read("acc", "@s", None, 10)
    flood = type("FloodWaitError", (Exception,), {})("x")
    flood.seconds = 42
    with pytest.raises(collectors.FloodWait) as waited:
        await TelethonReadTransport({"acc": Client(error=flood)}).read("acc", "@s", None, 10)
    assert waited.value.seconds == 42
    for name in ("AuthKeyUnregisteredError", "SessionRevokedError", "UserDeactivatedError"):
        with pytest.raises(collectors.SessionRevoked):
            await TelethonReadTransport({"acc": Client(error=type(name, (Exception,), {})())}).read("acc", "@s", None, 10)
    with pytest.raises(SwarmError) as other:
        await TelethonReadTransport({"acc": Client(error=RuntimeError("сеть"))}).read("acc", "@s", None, 10)
    assert other.value.code is ErrorCode.dependency_unavailable
