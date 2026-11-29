"""api.sse.stream_events: первый heartbeat сразу, перепроверка прав, сброс при устаревшем курсоре, закрытие при ошибке ленты."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from swarmdeck.api import sse
from swarmdeck.wire.c09_feed import FeedFilter
from swarmdeck.wire.errors import ErrorCode, SwarmError


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    @asynccontextmanager
    async def fake_transaction(_sessionmaker):
        yield None

    monkeypatch.setattr(sse, "transaction", fake_transaction)


def stream(authorized, **over):
    return sse.stream_events(
        None, principal_id="p", signing_key=b"k", cursor="c0", filters=FeedFilter(), still_authorized=authorized,
        poll_seconds=0.0, heartbeat_seconds=0.0, auth_recheck_seconds=0.0, **over,
    )


async def authorized():
    return None


async def collect(iterator, limit=10):
    frames = []
    async for frame in iterator:
        frames.append(frame)
        if len(frames) >= limit:
            break
    await iterator.aclose()
    return frames


async def test_an_empty_feed_sends_a_heartbeat_first_and_then_keeps_polling(monkeypatch):
    pages = []

    async def page(session, **kwargs):
        pages.append(kwargs["cursor"])
        return SimpleNamespace(items=[], next_cursor=f"c{len(pages)}", has_more=False)

    monkeypatch.setattr(sse.feed, "page", page)
    frames = await collect(stream(authorized), limit=3)
    assert frames == [": heartbeat\n\n"] * 3
    assert pages[:2] == ["c0", "c1"]


async def test_a_revoked_session_closes_the_stream_without_reading_the_feed(monkeypatch):
    async def revoked():
        raise SwarmError(ErrorCode.unauthenticated)

    async def page(*_args, **_kwargs):
        raise AssertionError("лента не читается после отзыва сессии")

    monkeypatch.setattr(sse.feed, "page", page)
    assert await collect(stream(revoked)) == [": heartbeat\n\n"]


async def test_an_expired_cursor_sends_reset_required_and_closes(monkeypatch):
    async def page(*_args, **_kwargs):
        raise SwarmError(ErrorCode.cursor_expired, current_revision="42")

    monkeypatch.setattr(sse.feed, "page", page)
    frames = await collect(stream(authorized))
    assert len(frames) == 2 and frames[0] == ": heartbeat\n\n" and "reset_required" in frames[1] and "42" in frames[1]


async def test_another_feed_error_closes_the_stream_silently(monkeypatch, caplog):
    async def page(*_args, **_kwargs):
        raise SwarmError(ErrorCode.forbidden)

    monkeypatch.setattr(sse.feed, "page", page)
    assert await collect(stream(authorized)) == [": heartbeat\n\n"]
    assert "поток закрыт" in caplog.text
