"""Читатель Telegram: тонкий клиент tg-gateway.

До 06.11.2026 модуль сам открывал `reader.session` Telethon-клиентом, и тест
проверял `load_api_credentials`/`client_factory`. После `8875a993` сессию
держит `tg-gateway.service`, функции `load_api_credentials` больше нет — старый
тест падал на импорте и **прерывал сбор всего набора** (`Interrupted: 1 error
during collection`). Здесь проверяется новый контракт: запросы к сокету,
разбор ответа и перевод ошибок шлюза в исключения `collectors`.
"""
import pytest

from swarmdeck.config import ConfigError
from swarmdeck.services import collectors
from swarmdeck.services.telegram_reader_session import (
    GatewayError,
    SessionReadTransport,
    _parse_date,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError


class FakeClient:
    """Подменяет `_GatewayClient`: отдаёт заранее заданный ответ или ошибку."""

    def __init__(self, response=None, error=None):
        self.response = response or {}
        self.error = error
        self.calls = []
        self.closed = 0

    async def call(self, **payload):
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        return self.response

    async def close(self):
        self.closed += 1


def _transport(tmp_path, response=None, error=None):
    (tmp_path / "reader.session").write_bytes(b"x")
    t = SessionReadTransport(tmp_path)
    t._client = FakeClient(response, error)
    return t


def test_missing_session_is_config_error(tmp_path):
    with pytest.raises(ConfigError):
        SessionReadTransport(tmp_path)


async def test_read_maps_messages_and_cursor(tmp_path):
    t = _transport(tmp_path, {"messages": [
        {"id": 7, "text": "привет", "date": "2026-11-08T10:00:00+00:00",
         "media": "photo", "views": 10, "forwards": 2, "replies": 1,
         "reactions": 3, "grouped_id": 99},
        {"id": 8, "text": "", "date": ""},
    ], "high": 8})
    batch = await t.read("reader", "@chan", "5", 20)
    assert t._client.calls[0] == {"op": "read", "peer": "@chan", "cursor": 5, "limit": 20}
    assert [m.remote_id for m in batch.messages] == [7, 8]
    first = batch.messages[0]
    assert first.text == "привет"
    assert first.metrics["media"] == "photo"
    assert first.metrics["reactions"] == 3
    assert first.metrics["grouped_id"] == 99
    assert batch.next_cursor == "8"


async def test_flood_wait_is_translated(tmp_path):
    t = _transport(tmp_path, error=GatewayError("FloodWait", seconds=42))
    with pytest.raises(collectors.FloodWait) as exc:
        await t.read("reader", "@chan", 0, 10)
    assert exc.value.seconds == 42


async def test_revoked_session_is_translated(tmp_path):
    t = _transport(tmp_path, error=GatewayError("SessionRevoked"))
    with pytest.raises(collectors.SessionRevoked):
        await t.read("reader", "@chan", 0, 10)


async def test_other_gateway_error_is_dependency_unavailable(tmp_path):
    t = _transport(tmp_path, error=GatewayError("Timeout", "нет ответа"))
    with pytest.raises(SwarmError) as exc:
        await t.discover("reader", "news", 5)
    assert exc.value.code is ErrorCode.dependency_unavailable


async def test_join_uses_gateway_and_returns_flag(tmp_path):
    t = _transport(tmp_path, {"joined": True})
    assert await t.join("@chan") is True
    assert t._client.calls[0] == {"op": "join", "handle": "@chan"}


async def test_aclose_closes_client(tmp_path):
    t = _transport(tmp_path, {})
    await t.aclose()
    assert t._client.closed == 1


def test_parse_date_tolerates_naive_and_garbage():
    assert _parse_date("2026-11-08T10:00:00").tzinfo is not None
    assert _parse_date("2026-11-08T10:00:00+03:00").utcoffset().total_seconds() == 10800
    assert _parse_date("") is None
    assert _parse_date("не дата") is None
