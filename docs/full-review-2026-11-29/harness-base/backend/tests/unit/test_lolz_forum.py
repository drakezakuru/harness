"""Читатель форума lolz: подставные DNS и транспорт, настоящей сети нет (→ п. B38, нумерация 2026-10-15).

Проверяется: читаются любые разделы (канон 2026-10-15, C16 снят); курсор
двигается по `last_post_date`; ключ из поста вырезается; токен не попадает в исключение.
"""

import json
from pathlib import Path

import httpx
import pytest

from swarmdeck.services import collectors
from swarmdeck.services.lolz_forum import LolzForumReader, load_token, source_ref

PUBLIC = "93.184.216.34"


class FakeResolver:
    def __init__(self, hosts=("api.lolz.team",)):
        self.hosts = set(hosts)

    async def resolve(self, host):
        return [PUBLIC] if host in self.hosts else []


class Scripted(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.handler, self.requests = handler, []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.handler(request)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def json_response(payload, status=200):
    body = json.dumps(payload).encode("utf-8")

    async def handler(_request):
        return httpx.Response(status, headers={"content-type": "application/json"}, stream=Chunks(body))

    return handler


def thread(thread_id, title, message, last_post_date, post_date=None):
    return {
        "thread_id": thread_id,
        "title": title,
        "last_post_date": last_post_date,
        "post_date": post_date or last_post_date,
        "view_count": 7,
        "reply_count": 2,
        "first_post": {"message": message},
    }


@pytest.fixture
def token_dir(tmp_path: Path) -> Path:
    (tmp_path / "lolz_api.token").write_text("test-token-value", encoding="utf-8")
    return tmp_path


async def test_allowed_forum_is_read_and_cursor_moves_by_last_post_date(token_dir, monkeypatch):
    transport = Scripted(json_response({"threads": [
        thread(100, "Ozon Premium", "Бесплатно навсегда", 500),
        thread(99, "Старое", "уже видели", 400),
    ]}))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    result = await instance.read("lolz:9", "450")
    assert [item.remote_item_id for item in result.items] == ["100"]
    assert result.next_cursor == "500"
    assert instance.last_threads["100"].title == "Ozon Premium"


async def test_secrets_in_post_body_are_redacted_before_hashing(token_dir, monkeypatch):
    secret = "sk-" + "a" * 40
    transport = Scripted(json_response({"threads": [thread(1, "Ключ", f"вот ключ {secret}", 10)]}))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    result = await instance.read("lolz:9", None)
    assert secret not in instance.last_threads["1"].body
    assert result.items[0].content_hash.startswith("sha256:")


def test_any_forum_is_allowed_now(token_dir):
    # канон 2026-10-15: C16 снят — разделы 21/766/848 и любые другие читаются
    assert source_ref(21) == "lolz:21"
    assert source_ref(766) == "lolz:766"
    assert source_ref(897) == "lolz:897"


def test_missing_token_is_reported_as_no_session(tmp_path):
    with pytest.raises(collectors.SessionMissing):
        load_token(tmp_path)


async def test_revoked_token_stops_the_source_without_relogin(token_dir, monkeypatch):
    transport = Scripted(json_response({"errors": ["Invalid or expired access token."]}, status=401))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    with pytest.raises(collectors.SessionRevoked):
        await instance.read("lolz:9", None)


async def test_rate_limit_pauses_the_source(token_dir, monkeypatch):
    transport = Scripted(json_response({}, status=429))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    with pytest.raises(collectors.FloodWait):
        await instance.read("lolz:9", None)


async def test_oversized_thread_is_truncated_explicitly_not_dropped(token_dir, monkeypatch):
    transport = Scripted(json_response({"threads": [thread(5, "Длинная", "я" * 40000, 20)]}))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    result = await instance.read("lolz:9", None)
    assert [item.remote_item_id for item in result.items] == ["5"]  # пачка не теряется из-за одной темы


def test_thread_text_marks_truncation():
    from swarmdeck.services.lolz_forum import ReadThread, thread_text

    long_thread = ReadThread(thread_id=1, forum_id=9, title="t", body="x" * 40000, published_at=None, last_post_date=1, metrics={})
    text, truncated = thread_text(long_thread)
    assert truncated is True and len(text) == 32000


async def test_token_never_appears_in_the_request_url(token_dir, monkeypatch):
    transport = Scripted(json_response({"threads": []}))
    instance = LolzForumReader(token_dir, resolver=FakeResolver())

    async def fake_fetch(url, **kw):
        from swarmdeck.gateway.safe_fetch import safe_fetch as real
        return await real(url, transport=transport, **kw)

    monkeypatch.setattr("swarmdeck.services.lolz_forum.safe_fetch", fake_fetch)
    await instance.read("lolz:9", None)
    request = transport.requests[0]
    assert "test-token-value" not in str(request.url)
    assert request.headers["authorization"] == "Bearer test-token-value"
