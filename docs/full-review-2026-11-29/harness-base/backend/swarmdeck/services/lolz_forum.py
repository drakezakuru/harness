"""Читатель форума lolz: любые разделы и маркет, только чтение (канон 2026-10-15; → п. 38).

Один источник — один раздел (`source_ref` вида `lolz:9`). Курсор — `last_post_date` (unix-секунды)
самой свежей принятой темы: раздел читается в порядке последнего поста, поэтому и новая тема, и
ответ в старой поднимают её наверх и она не теряется. Тема хранится целиком (заголовок + первый
пост) в `lolz_threads`; тело проходит редактор секретов до записи (→ п. B2, B6). Сеть — через
`safe_fetch` (граница B38); токен читается из файла 600 и не попадает ни в лог, ни в текст ошибки.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import lolz as guard
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import redact_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.lolz import LolzThread
from swarmdeck.gateway.safe_fetch import FetchAborted, FetchPolicy, Resolver, safe_fetch
from swarmdeck.services import collectors
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.lolz")

API_BASE = "https://api.lolz.team"
TOKEN_FILE = "lolz_api.token"
SOURCE_PREFIX = "lolz:"
MAX_BODY_CHARS = 32000
PER_FORUM_LIMIT = 50
# Разделы по умолчанию для сбора живут в `dontdo/guards/lolz.py` (не ограничение: с 2026-10-15 читается всё).
ALLOWED_FORUMS = guard.ALLOWED_FORUMS


@dataclass(frozen=True)
class ReadThread:
    thread_id: int
    forum_id: int
    title: str
    body: str
    published_at: datetime | None
    last_post_date: int
    metrics: dict
    credentials_in_post: bool = False


def source_ref(forum_id: int) -> str:
    guard.validate_forum(forum_id)
    return f"{SOURCE_PREFIX}{forum_id}"


def forum_of(ref: str) -> int:
    if not ref.startswith(SOURCE_PREFIX):
        raise SwarmError(ErrorCode.validation_error, "Источник не является разделом форума.")
    raw = ref[len(SOURCE_PREFIX) :]
    if not raw.isdecimal():
        raise SwarmError(ErrorCode.validation_error, "В источнике нет номера раздела.")
    forum_id = int(raw)
    guard.validate_forum(forum_id)
    return forum_id


def load_token(directory: Path) -> str:
    """Токен читается из файла 600; отсутствие файла — «сессии нет», а не ошибка источника."""
    try:
        token = (Path(directory) / TOKEN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        raise collectors.SessionMissing() from None
    if not token:
        raise collectors.SessionMissing()
    return token


def _published(seconds: object) -> datetime | None:
    if type(seconds) is not int or seconds < 1:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (ValueError, OSError, OverflowError):
        return None


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(json.dumps({"text": text}, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def thread_text(thread: ReadThread) -> tuple[str, bool]:
    """Текст темы для хранения. Слишком длинная обрезается явно, а не роняет всю пачку (→ п. B22)."""
    text = f"{thread.title}\n{thread.body}".strip()
    if len(text) > MAX_BODY_CHARS:
        return text[:MAX_BODY_CHARS], True
    return text, False


class LolzForumReader:
    """`Reader` для `collectors.collect_once`: читает один раздел форума."""

    def __init__(self, directory: Path, *, resolver: Resolver, policy: FetchPolicy | None = None) -> None:
        self._directory = Path(directory)
        self._resolver = resolver
        self._policy = policy
        # Тела тем не помещаются в `source_items` (там только id и хеш), поэтому читатель отдаёт их
        # вызывающему: `collect` забирает отсюда ровно те темы, что попали в эту пачку.
        self.last_threads: dict[str, ReadThread] = {}

    async def read(self, ref: str, cursor: str | None) -> collectors.ReadResult:
        forum_id = forum_of(ref)
        token = load_token(self._directory)
        since = int(cursor) if cursor and cursor.isdecimal() else 0
        threads = await self._fetch(forum_id, token)
        items: list[collectors.RawItem] = []
        newest = since
        fresh: dict[str, ReadThread] = {}
        for thread in threads:
            newest = max(newest, thread.last_post_date)
            if thread.last_post_date <= since:
                continue
            safe = self._safe(thread)  # ключ из поста вырезается до записи и до памяти (→ п. B2, B6)
            items.append(self._item(safe))
            fresh[str(safe.thread_id)] = safe
        self.last_threads = fresh
        return collectors.ReadResult(items=items, next_cursor=str(newest))

    @staticmethod
    def _safe(thread: ReadThread) -> ReadThread:
        title, found_title = redact_text(thread.title)
        body, found_body = redact_text(thread.body)
        return ReadThread(
            thread_id=thread.thread_id,
            forum_id=thread.forum_id,
            title=title,
            body=body,
            published_at=thread.published_at,
            last_post_date=thread.last_post_date,
            metrics=thread.metrics,
            credentials_in_post=bool(found_title or found_body),
        )

    async def _fetch(self, forum_id: int, token: str) -> list[ReadThread]:
        guard.validate_forum(forum_id)
        url = f"{API_BASE}/threads?forum_id={forum_id}&order=last_post_date&direction=desc&limit={PER_FORUM_LIMIT}"
        guard.validate_url(url)
        try:
            fetched = await safe_fetch(
                url,
                resolver=self._resolver,
                policy=self._policy,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
        except GuardViolation as exc:
            raise SwarmError(ErrorCode.forbidden, "Адрес форума не разрешён.") from exc
        except (FetchAborted, TimeoutError, OSError) as exc:
            raise SwarmError(ErrorCode.dependency_unavailable, "Форум не отдал страницу.") from exc
        if fetched.status == 401:
            raise collectors.SessionRevoked()  # токен отозван — нужен новый токен владельца
        if fetched.status == 429:
            raise collectors.FloodWait(60)
        if fetched.status != 200:
            raise SwarmError(ErrorCode.dependency_unavailable, "Форум ответил ошибкой.")
        return self._parse(fetched.body, forum_id)

    @staticmethod
    def _parse(body: bytes, forum_id: int) -> list[ReadThread]:
        try:
            payload = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            raise SwarmError(ErrorCode.dependency_unavailable, "Ответ форума не разобран.") from None
        rows = payload.get("threads") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise SwarmError(ErrorCode.dependency_unavailable, "В ответе форума нет тем.")
        result: list[ReadThread] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            thread_id = row.get("thread_id")
            if type(thread_id) is not int or thread_id < 1:
                continue
            first = row.get("first_post") if isinstance(row.get("first_post"), dict) else {}
            message = first.get("message") or first.get("message_plain_text") or ""
            if not isinstance(message, str):
                message = ""
            last = row.get("last_post_date")
            if type(last) is not int:
                last = row.get("post_date") if type(row.get("post_date")) is int else 0
            views = row.get("view_count")
            replies = row.get("reply_count")
            result.append(
                ReadThread(
                    thread_id=thread_id,
                    forum_id=forum_id,
                    title=str(row.get("title") or "")[:300],
                    body=message,
                    published_at=_published(row.get("post_date")),
                    last_post_date=last,
                    metrics={
                        "views": views if type(views) is int and views >= 0 else None,
                        "replies": replies if type(replies) is int and replies >= 0 else None,
                    },
                )
            )
        return result

    @staticmethod
    def _item(thread: ReadThread) -> collectors.RawItem:
        text, _truncated = thread_text(thread)
        return collectors.RawItem(
            content_hash=_digest(text),  # текст уже прошёл редактор секретов в `_safe`
            remote_item_id=str(thread.thread_id),
            published_at=thread.published_at,
            # Заголовок и начало текста: без них в ленте остаётся номер темы.
            title=thread.title[:200] or None,
            url=f"https://lolz.guru/threads/{thread.thread_id}/",
            excerpt=text[:400] or None,
        )


class LolzIngestion:
    """Сбор раздела: чтение (вне транзакции) → запись тел в `lolz_threads` и курсора — одной транзакцией."""

    def __init__(self, sessionmaker, reader: LolzForumReader) -> None:
        self.sessionmaker = sessionmaker
        self.reader = reader

    async def collect(self, ref: str) -> dict:
        forum_of(ref)  # номер раздела проверяется до любого запроса
        outcome = await collectors.collect_once(self.sessionmaker, ref, self.reader)
        if outcome.kind != "collected" or outcome.report is None:
            return {"status": outcome.kind, "reason": outcome.reason}
        # Тела тем пишутся отдельно: `source_items` хранит только id и хеш (→ модель `lolz_threads`).
        # Пишем ровно те темы, что вошли в принятую пачку, — из того же чтения, без второго запроса.
        async with transaction(self.sessionmaker) as session:
            for thread in self.reader.last_threads.values():
                await self._upsert(session, ref, thread)
        return {
            "status": "active",
            "new": len(outcome.report.new),
            "changed": len(outcome.report.changed),
            "duplicates": outcome.report.duplicates,
            "cursor": outcome.report.cursor,
        }

    @staticmethod
    async def _upsert(session: AsyncSession, ref: str, thread: ReadThread) -> None:
        text, truncated = thread_text(thread)
        digest = _digest(text)  # текст уже прошёл редактор секретов при чтении
        title, _, body = text.partition("\n")
        metrics = dict(thread.metrics)
        metrics["credentials_in_post"] = thread.credentials_in_post
        if truncated:
            metrics["payload_truncated"] = True  # усечение видно в данных, а не молчит (→ п. B22)
        existing = await session.scalar(
            select(LolzThread)
            .where(LolzThread.source_ref == ref, LolzThread.thread_id == thread.thread_id)
            .with_for_update()
        )
        if existing is None:
            session.add(
                LolzThread(
                    id=uuid.uuid4(),
                    source_ref=ref,
                    forum_id=thread.forum_id,
                    thread_id=thread.thread_id,
                    content_hash=digest,
                    title=title,
                    body=body,
                    metrics=metrics,
                    published_at=thread.published_at,
                )
            )
        else:
            if existing.content_hash != digest:
                existing.title, existing.body, existing.content_hash = title, body, digest
                existing.revision += 1
            existing.metrics = metrics
        await session.flush()
