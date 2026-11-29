"""SSE-поток ленты C09: кадры с курсором, heartbeat, периодическая проверка сессии, reset при протухшем курсоре."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.services import feed
from swarmdeck.wire.c09_feed import FeedFilter, format_reset_required, format_sse_frame
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.sse")
HEARTBEAT_SECONDS = 15.0  # proposed (Wire C09)
AUTH_RECHECK_SECONDS = 15.0
POLL_SECONDS = 1.0
PAGE_LIMIT = 100


async def stream_events(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    principal_id: str,
    signing_key: bytes,
    cursor: str,
    filters: FeedFilter,
    still_authorized: Callable[[], Any],
    poll_seconds: float = POLL_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
    auth_recheck_seconds: float = AUTH_RECHECK_SECONDS,
) -> AsyncIterator[str]:
    """Отдаёт кадры, пока клиент слушает. Сессия отозвана — поток закрывается молча; курсор устарел — reset и close."""
    last_sent = last_auth = time.monotonic()
    yield ": heartbeat\n\n"  # первый байт уходит сразу: прокси держат заголовки до него, и панель до 15 с показывала бы «подключение»
    while True:
        now = time.monotonic()
        if now - last_auth >= auth_recheck_seconds:
            try:
                await still_authorized()
            except SwarmError:
                return
            last_auth = now
        try:
            async with transaction(sessionmaker) as session:
                page = await feed.page(
                    session, principal_id=principal_id, signing_key=signing_key, cursor=cursor,
                    limit=PAGE_LIMIT, filters=filters,
                )
        except SwarmError as exc:
            if exc.code is ErrorCode.cursor_expired:
                yield format_reset_required(exc.current_revision or "0")
            else:
                log.warning("поток закрыт: %s", exc.code.value)
            return
        for event in page.items:
            yield format_sse_frame(event)
        if page.items:
            last_sent = time.monotonic()
        cursor = page.next_cursor
        if page.has_more:
            continue
        if time.monotonic() - last_sent >= heartbeat_seconds:
            yield ": heartbeat\n\n"
            last_sent = time.monotonic()
        await asyncio.sleep(poll_seconds)
