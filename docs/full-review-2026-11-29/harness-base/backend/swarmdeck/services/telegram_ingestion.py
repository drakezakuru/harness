"""Telegram read adaptor: stable cursors, edits, source analytics and discovery evidence."""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramMessage, TelegramRegistry
from swarmdeck.services import collectors
from swarmdeck.services import telegram as service
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReadMessage:
    remote_id: int
    text: str
    published_at: datetime | None = None
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReadBatch:
    messages: list[ReadMessage]
    next_cursor: str
    complete: bool = True


class TelegramReadTransport(Protocol):
    async def read(
        self, account_ref: uuid.UUID, remote_id: str, cursor: str | None, limit: int
    ) -> ReadBatch: ...
    async def discover(self, account_ref: uuid.UUID, query: str, limit: int) -> list[dict]: ...


def classify(text: str) -> dict:
    explicit = bool(re.search(r"раздач|розыгрыш|giveaway|промокод|первые\s+\d", text, re.I))
    prize = bool(re.search(r"токен|подписк|кредит|ключ|credit|subscription", text, re.I))
    condition = bool(re.search(r"коммент|подпиш|comment|subscribe", text, re.I))
    return {
        "giveaway": explicit or (prize and condition),
        "requires_owner_review": True,
        "why": "explicit"
        if explicit
        else "prize_and_condition"
        if prize and condition
        else "not_giveaway",
    }


class TelegramIngestion:
    def __init__(self, sessionmaker, transport: TelegramReadTransport):
        self.sessionmaker, self.transport = sessionmaker, transport
        self.holder_id = uuid.uuid4()

    async def collect(self, owner_id, source_id):
        async with transaction(self.sessionmaker) as session:
            await service.control(session, dispatch=True)
            source = await service.owned(session, TelegramRegistry, source_id, owner_id)
            if source.kind != "source" or not source.enabled or not source.remote_id:
                raise SwarmError(ErrorCode.state_conflict)
            account = await service.owned(session, TelegramRegistry, source.parent_id, owner_id)
            if account.credential_id is None or not account.enabled:
                raise SwarmError(ErrorCode.dependency_unavailable)
            state = await collectors.check_source(session, str(source_id))
            if not state.allowed:
                return {"status": state.status.value, "paused": True}
            lease = await service.acquire_broker(session, account.credential_id, self.holder_id)
            pins = (account.credential_id, lease.epoch, source.revision, account.revision)
            cursor = state.cursor
            remote_id = source.remote_id
        try:
            batch = await self.transport.read(account.id, remote_id, cursor, 100)
        except collectors.FloodWait as exc:
            async with transaction(self.sessionmaker) as session:
                await collectors.pause_source(
                    session, str(source_id), min(86400, max(1, exc.seconds))
                )
            return {"status": "flood_wait"}
        except (collectors.SessionMissing, collectors.SessionRevoked) as exc:
            async with transaction(self.sessionmaker) as session:
                await collectors.mark_session(
                    session,
                    str(source_id),
                    collectors.SourceStatus.session_missing
                    if isinstance(exc, collectors.SessionMissing)
                    else collectors.SourceStatus.session_revoked,
                )
            return {
                "status": "session_missing"
                if isinstance(exc, collectors.SessionMissing)
                else "session_revoked"
            }
        if not batch.complete:
            raise SwarmError(ErrorCode.cursor_expired)
        if not batch.next_cursor.isdecimal() or (cursor and int(batch.next_cursor) < int(cursor)):
            raise SwarmError(ErrorCode.validation_error)
        async with transaction(self.sessionmaker) as session:
            await service.require_broker(session, pins[0], self.holder_id, pins[1])
            source = await service.owned(session, TelegramRegistry, source_id, owner_id, lock=True)
            account = await service.owned(session, TelegramRegistry, source.parent_id, owner_id)
            if (
                not source.enabled
                or not account.enabled
                or source.revision != pins[2]
                or account.revision != pins[3]
            ):
                raise SwarmError(ErrorCode.stale_revision)
            state = await collectors.check_source(session, str(source_id))
            if state.cursor != cursor:
                raise SwarmError(ErrorCode.stale_revision)
            new, changed, duplicates = 0, 0, 0
            items = []
            for message in batch.messages:
                if (
                    type(message.remote_id) is not int
                    or message.remote_id < 1
                    or message.remote_id > int(batch.next_cursor)
                ):
                    raise SwarmError(ErrorCode.validation_error)
                from dontdo.guards.secrets import redact_text

                safe_text, found_secrets = redact_text(message.text)
                service.checked(message.metrics)
                if len(message.text) > 32000:
                    raise SwarmError(ErrorCode.payload_too_large)
                metrics = normalize_metrics(message.metrics)
                metrics["credentials_in_post"] = bool(found_secrets)
                content_hash = service.digest({"text": safe_text, "media": metrics.get("media")})
                existing = await session.scalar(
                    select(TelegramMessage)
                    .where(
                        TelegramMessage.source_id == source_id,
                        TelegramMessage.remote_id == str(message.remote_id),
                    )
                    .with_for_update()
                )
                if existing is None:
                    existing = TelegramMessage(
                        id=uuid.uuid4(),
                        source_id=source_id,
                        remote_id=str(message.remote_id),
                        body=safe_text,
                        metrics=metrics,
                        content_hash=content_hash,
                        published_at=message.published_at,
                    )
                    session.add(existing)
                    new += 1
                elif existing.content_hash != content_hash:
                    existing.body, existing.content_hash = safe_text, content_hash
                    existing.revision += 1
                    changed += 1
                else:
                    duplicates += 1
                existing.metrics = metrics
                existing.observed_at = await service.clock(session)
                await session.flush()
                items.append(
                    collectors.RawItem(
                        content_hash=content_hash,
                        remote_item_id=str(message.remote_id),
                        published_at=message.published_at,
                        # Первая строка поста как заголовок: в ленте нужен осмысленный текст,
                        # а не номер сообщения. Тело уже прошло редактор секретов.
                        title=(safe_text.strip().split("\n", 1)[0][:200] or None),
                        excerpt=(safe_text[:400] or None),
                    )
                )
            await collectors.record_batch(
                session, str(source_id), items, expected_cursor=cursor, new_cursor=batch.next_cursor
            )
            return {
                "status": "active",
                "new": new,
                "changed": changed,
                "duplicates": duplicates,
                "cursor": batch.next_cursor,
            }

    async def discover(self, owner_id, account_id, query):
        service.checked(query)
        async with transaction(self.sessionmaker) as session:
            await service.control(session, dispatch=True)
            account = await service.owned(session, TelegramRegistry, account_id, owner_id)
            if account.kind != "account" or not account.enabled or account.credential_id is None:
                raise SwarmError(ErrorCode.state_conflict)
            lease = await service.acquire_broker(session, account.credential_id, self.holder_id)
            epoch = lease.epoch
        candidates = await self.transport.discover(account_id, query, 50)
        service.checked(candidates)
        async with transaction(self.sessionmaker) as session:
            await service.require_broker(session, account.credential_id, self.holder_id, epoch)
        # Evidence only: registry onboarding is an explicit owner action.
        return {"candidates": candidates[:50], "query": query, "registered": False}


def normalize_metrics(raw):
    result = {"media": raw.get("media", "text")}
    for key in ("views", "forwards", "replies", "reactions"):
        value = raw.get(key)
        if value is not None and (type(value) is not int or value < 0):
            raise SwarmError(ErrorCode.validation_error)
        result[key] = value if value is not None else (0 if key == "reactions" else None)
    for key in ("custom_emoji_ids", "sticker", "grouped_id"):
        if key in raw:
            result[key] = raw[key]
    return result


class TelethonReadTransport:
    """Broker injects an already connected owner-operated client; no login/session import here."""

    def __init__(self, clients):
        self.clients = clients

    async def read(self, account_ref, remote_id, cursor, limit):
        client = self.clients.get(account_ref)
        if client is None:
            raise collectors.SessionMissing()
        try:
            if not await client.is_user_authorized():
                raise collectors.SessionRevoked()
            messages = []
            high = int(cursor or 0)
            # Ascending traversal prevents fixed latest-N windows from dropping a backlog.
            async for m in client.iter_messages(remote_id, min_id=high, reverse=True, limit=limit):
                high = max(high, m.id)
                if getattr(m, "action", None) is not None:
                    continue
                messages.append(self.normalize(m))
            # Refresh recent messages to detect edits/updated own and competitor metrics.
            async for m in client.iter_messages(remote_id, max_id=int(cursor or 0) + 1, limit=30):
                if m.id <= high and getattr(m, "action", None) is None:
                    messages.append(self.normalize(m))
            return ReadBatch(messages, str(high))
        except (collectors.SessionMissing, collectors.SessionRevoked):
            raise
        except Exception as exc:
            if type(exc).__name__ == "FloodWaitError":
                raise collectors.FloodWait(int(exc.seconds)) from None
            if type(exc).__name__ in {
                "AuthKeyUnregisteredError",
                "SessionRevokedError",
                "UserDeactivatedError",
            }:
                raise collectors.SessionRevoked() from None
            log.warning("Telegram чтение не удалось: %s", type(exc).__name__)
            raise SwarmError(ErrorCode.dependency_unavailable) from None

    @staticmethod
    def normalize(m):
        reactions = getattr(getattr(m, "reactions", None), "results", []) or []
        media = getattr(m, "media", None)
        name = type(media).__name__
        metrics = {
            "views": getattr(m, "views", None),
            "forwards": getattr(m, "forwards", None),
            "replies": getattr(getattr(m, "replies", None), "replies", None),
            "reactions": sum(r.count for r in reactions),
            "grouped_id": str(m.grouped_id) if getattr(m, "grouped_id", None) else None,
            "media": {
                "MessageMediaPhoto": "photo",
                "MessageMediaDocument": "document",
                "MessageMediaPoll": "poll",
                "MessageMediaWebPage": "webpage",
            }.get(name, "text" if media is None else name),
            "custom_emoji_ids": [
                str(e.document_id)
                for e in (getattr(m, "entities", None) or [])
                if type(e).__name__ == "MessageEntityCustomEmoji"
            ],
        }
        return ReadMessage(m.id, m.message or "", m.date, metrics)

    async def discover(self, account_ref, query, limit):
        client = self.clients.get(account_ref)
        if client is None:
            raise collectors.SessionMissing()
        from telethon.tl.functions.contacts import SearchRequest

        result = await client(SearchRequest(q=query, limit=limit))
        return [
            {
                "remote_id": str(c.id),
                "username": getattr(c, "username", None),
                "title": getattr(c, "title", ""),
            }
            for c in result.chats
        ]
