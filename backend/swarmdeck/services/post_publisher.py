"""Отправка одобренных постов в канал Telegram (Фаза 5): только при `SWARMDECK_POSTS_PUBLISH=1` и заданном канале.

Не больше одной отправки на пост: перед вызовом Telegram пост помечается «отправляется»; если процесс упал между отправкой и
записью итога, повторной отправки нет — пост уходит в `failed` с просьбой проверить канал."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck import telegram_html as th
from swarmdeck.bot.transport import TelegramApi, TelegramError
from swarmdeck.core.db import transaction
from swarmdeck.core.models.posts import PostDraft
from swarmdeck.services import posts

log = logging.getLogger("swarmdeck.post_publisher")
SENDING = "отправляется"
UNKNOWN = "исход отправки неизвестен: проверьте канал и при необходимости повторите"


class PostPublisher:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], api: TelegramApi, *, chat_id: int, owner_id: uuid.UUID) -> None:
        self._sm, self._api, self._chat, self._owner = sessionmaker, api, chat_id, owner_id
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        async with transaction(self._sm) as session:
            rows = (await session.scalars(
                select(PostDraft).where(PostDraft.owner_id == self._owner, PostDraft.status == "approved")
                .order_by(PostDraft.approved_at).limit(5).with_for_update(skip_locked=True)
            )).all()
            work: list[tuple[uuid.UUID, str]] = []
            for row in rows:
                if row.note == SENDING:  # прошлая попытка оборвалась после отметки: повтор мог бы продублировать пост
                    await posts.mark_result(session, self._owner, row.id, sent=False, error=UNKNOWN)
                    continue
                row.note = SENDING
                work.append((row.id, row.html))
        sent = 0
        for post_id, html in work:
            ok, error = True, None
            try:
                if not th.check(html).ok:
                    raise ValueError("html")
                await self._api.send(self._chat, html, silent=False)
            except TelegramError as exc:
                ok, error = False, f"Telegram: {exc}"[:500]
            except Exception as exc:  # noqa: BLE001 — любая ошибка до ответа Telegram: итог неизвестен или пост не прошёл проверку
                ok, error = False, f"не отправлено: {type(exc).__name__}"
            async with transaction(self._sm) as session:
                await posts.mark_result(session, self._owner, post_id, sent=ok, error=error)
            sent += ok
        return sent

    async def run(self, interval: float = 5.0) -> None:
        log.info("публикация постов запущена")
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — цикл не умирает молча
                log.error("публикация: проход упал (%s)", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), interval)

    def stop(self) -> None:
        self._stop.set()
