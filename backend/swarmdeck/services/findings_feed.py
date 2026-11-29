"""Единая лента находок: офферы, Telegram/RSS-фиды и сканеры — в одном списке.

До 2026-10-20 находки жили в трёх местах: офферы в `findings`, содержимое каналов
в `feed_items`, результаты сканеров в `source_items`. Владелец видел только первое
и не понимал, куда девается остальной улов.

Модуль сводит их к одной форме `FeedEntry` с общим набором полей и сортировкой
по времени. Ничего не пишет: только читает и нормализует.

Типы записей:
- `offer` — оценённый оффер из `findings` (есть сумма, условия, статус);
- `feed` — пост канала/ленты из `feed_items` (ещё не оффер, сырьё);
- `source` — материал сканера из `source_items` (GitHub и прочие коллекторы).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.secrets import REDACTED, SENSITIVE_KEYS, redact_text
from swarmdeck.services import finding_readable

EntryKind = Literal["offer", "feed", "source"]

#: Предел на источник за один запрос — защита от тысяч строк в ответе.
DEFAULT_LIMIT = 50

# info_feeds has no owner column: unlinked feeds are shared, but a registry
# link carries Telegram ownership regardless of the feed's platform label.
# Keep the same visibility predicate for rows and totals, before applying LIMIT.
_FEED_FROM = (
    "FROM feed_items i JOIN info_feeds f ON f.id = i.feed_id "
    "LEFT JOIN telegram_registry r ON r.id = f.telegram_registry_id "
    "WHERE (f.telegram_registry_id IS NULL OR r.owner_id = :owner) "
)
_TELEGRAM_FROM = (
    "FROM telegram_messages m JOIN telegram_registry r ON r.id = m.source_id "
    "WHERE r.owner_id = :owner "
)


@dataclass(frozen=True)
class FeedEntry:
    """Одна запись ленты, независимо от источника."""

    kind: EntryKind
    entry_id: str
    title: str
    url: str | None
    body: str
    published_at: datetime | None
    platform: str
    #: Для офферов: сумма, статус, вердикт. Для фидов: имя канала.
    amount: str | None = None
    status: str | None = None
    verdict: str | None = None
    source_name: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    title_limit: int = 200
    # Origin namespace + existing database UUID, not an item ID or display-name hash.
    # Scanner source_ref and offer publisher identity have no safe UUID projection.
    source_kind: Literal["info_feed", "telegram_registry", "scanner", "offer", "unknown"] = "unknown"
    source_id: uuid.UUID | None = None
    # Describes published_at as returned, not the ordering expression in SQL.
    timestamp_basis: Literal["event", "ingested", "created", "unknown"] = "unknown"

    def as_dict(self) -> dict[str, Any]:
        # Sanitize complete strings before clipping: a cut token can evade detection.
        payload = _public_value({
            "kind": self.kind,
            "id": self.entry_id,
            "title": self.title,
            "url": self.url,
            "body": self.body,
            "published_at": None if self.published_at is None else self.published_at.isoformat(),
            "platform": self.platform,
            "amount": self.amount,
            "status": self.status,
            "verdict": self.verdict,
            "source_name": self.source_name,
            "source_kind": self.source_kind,
            "source_id": str(self.source_id) if self.source_id is not None else None,
            "source_identity_status": "known" if self.source_id is not None else "unavailable",
            "timestamp_basis": self.timestamp_basis if self.published_at is not None else "unknown",
            "extra": self.extra,
        })
        # A redacted URL is no longer a usable destination.
        if self.url is not None and redact_text(self.url)[1]:
            payload["url"] = None
        payload["title_truncated"] = len(payload["title"]) > self.title_limit
        payload["body_truncated"] = len(payload["body"]) > 600
        if payload["title_truncated"] and self.title_limit == 120:
            payload["title"] = payload["title"][:119].rstrip() + "…"
        else:
            payload["title"] = payload["title"][:self.title_limit]
        payload["body"] = payload["body"][:600]
        return payload


def _public_value(value: Any) -> Any:
    """Apply the shared secret guard to all public strings, including nested metadata."""
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, dict):
        return {
            redact_text(str(key))[0]: (
                REDACTED if str(key).lower() in SENSITIVE_KEYS else _public_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_public_value(item) for item in value]
    return value


def _amount_text(amounts: Any) -> str | None:
    """Сумма оффера в человеческом виде: «$125», «€50», «20 USD»."""
    if not amounts:
        return None
    items: list[str] = []
    if isinstance(amounts, dict):
        for value, currency in amounts.items():
            items.append(f"{value} {currency}".strip())
    elif isinstance(amounts, list):
        for item in amounts:
            if isinstance(item, dict):
                # Реальная форма: {"amount": "25", "unit": "usd", "period": "once"}.
                value = item.get("amount") or item.get("value")
                currency = (item.get("unit") or item.get("unit_label") or "").upper()
                if value is None:
                    continue
                text_value = str(value).strip()
                # Слишком большие числа — это не сумма оффера, а лимит токенов.
                try:
                    if float(text_value) > 100_000:
                        continue
                except ValueError:
                    pass
                items.append(f"{text_value} {currency}".strip())
            else:
                items.append(str(item))
    return ", ".join(items) or None


async def _offers(session: AsyncSession, owner_id: uuid.UUID, limit: int) -> list[FeedEntry]:
    rows = (
        await session.execute(
            text(
                "SELECT f.finding_id, f.status, f.created_at, oi.service_id, oi.offer_kind, "
                "       r.terms, r.assessment "
                "FROM findings f "
                "JOIN offer_identities oi ON oi.offer_identity_id = f.offer_identity_id "
                "LEFT JOIN offer_revisions r ON r.offer_revision_id = f.offer_revision_id "
                "WHERE f.owner_id = :owner "
                # слитые дубли помечены в identity — в ленте не показываем
                "AND coalesce(oi.plan_ref, '') NOT LIKE 'merged-into:%' "
                "ORDER BY f.created_at DESC LIMIT :limit"
            ),
            {"owner": owner_id, "limit": limit},
        )
    ).mappings().all()
    entries: list[FeedEntry] = []
    for row in rows:
        terms = row["terms"] or {}
        assessment = row["assessment"] or {}
        title = terms.get("description") or terms.get("title") or row["service_id"]
        # Читаемая форма: сумма с подписью, явные пробелы, способ доступа.
        view = finding_readable.readable(str(row["service_id"]), terms, assessment)
        entries.append(
            FeedEntry(
                kind="offer",
                entry_id=str(row["finding_id"]),
                title=str(title),
                url=terms.get("canonical_url"),
                body=str(title),
                published_at=row["created_at"],
                platform="offer",
                amount=view.amount,
                status=row["status"],
                verdict=assessment.get("verdict"),
                source_name=row["service_id"],
                source_kind="offer",
                timestamp_basis="created",
                extra={
                    "offer_kind": row["offer_kind"],
                    "access": view.access,
                    "card": view.card,
                    "expiry": view.expiry,
                    "eligibility": view.eligibility,
                    "geo": view.geo,
                    "gaps": view.gaps,
                    "importance": view.importance,
                    "worth": view.worth,
                },
            )
        )
    return entries


def _title_of(body: str, limit: int | None = 120) -> str:
    """Заголовок из текста поста: первая непустая строка, обрезанная по границе слова."""
    for line in (body or "").splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            return cleaned if limit is None or len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"
    return "(без текста)"


async def _feeds(session: AsyncSession, owner_id: uuid.UUID, limit: int) -> list[FeedEntry]:
    """Посты каналов и лент: ещё не офферы, но из них рой делает находки.

    Два источника: `feed_items` (RSS и прочие ленты) и `telegram_messages`
    (собранные посты каналов). Второй важен: телеграм-сбор пишет именно туда,
    и раньше эти посты в ленту не попадали вообще.
    """
    entries: list[FeedEntry] = []

    rows = (
        await session.execute(
            text(
                "SELECT i.id, i.feed_id, i.title, i.url, i.body, i.published_at, f.platform, f.title AS feed_title "
                + _FEED_FROM
                + "ORDER BY coalesce(i.published_at, i.fetched_at) DESC LIMIT :limit"
            ),
            {"owner": owner_id, "limit": limit},
        )
    ).mappings().all()
    entries.extend(
        FeedEntry(
            kind="feed",
            entry_id=str(row["id"]),
            title=str(row["title"]),
            url=row["url"],
            body=str(row["body"] or ""),
            published_at=row["published_at"],
            platform=row["platform"],
            source_name=row["feed_title"],
            source_kind="info_feed",
            source_id=row["feed_id"],
            timestamp_basis="event" if row["published_at"] is not None else "unknown",
        )
        for row in rows
    )

    tg_rows = (
        await session.execute(
            text(
                "SELECT m.id, m.source_id, m.remote_id, m.body, m.published_at, m.observed_at, "
                "       r.label, r.remote_id AS channel "
                + _TELEGRAM_FROM
                + "ORDER BY coalesce(m.published_at, m.observed_at) DESC LIMIT :limit"
            ),
            {"owner": owner_id, "limit": limit},
        )
    ).mappings().all()
    entries.extend(
        FeedEntry(
            kind="feed",
            entry_id=str(row["id"]),
            title=_title_of(str(row["body"] or ""), limit=None),
            title_limit=120,
            url=None,
            body=str(row["body"] or ""),
            published_at=row["published_at"] or row["observed_at"],
            platform="telegram",
            source_name=row["label"],
            source_kind="telegram_registry",
            source_id=row["source_id"],
            timestamp_basis="event" if row["published_at"] is not None else "ingested",
            extra={"channel": row["channel"], "remote_id": row["remote_id"]},
        )
        for row in tg_rows
    )
    return entries


async def _sources(session: AsyncSession, limit: int) -> list[FeedEntry]:
    """Материалы сканеров из `source_items`: заголовок, ссылка и краткий текст.

    Колонки метаданных появились в 0080. Старые строки без них в ленту не идут:
    «10390341» — не материал, и показывать номер вместо находки значит засорять
    ленту. Сканер, который метаданных не дал, честно не виден, а не выглядит пустым.
    """
    rows = (
        await session.execute(
            text(
                "SELECT i.item_id, i.title, i.url, i.excerpt, i.published_at, i.fetched_at, "
                "       c.source_type "
                "FROM source_items i JOIN source_cursors c ON c.source_ref = i.source_ref "
                "WHERE i.title IS NOT NULL "
                "ORDER BY coalesce(i.published_at, i.fetched_at) DESC LIMIT :limit"
            ),
            {"limit": limit},
        )
    ).mappings().all()
    return [
        FeedEntry(
            kind="source",
            entry_id=str(row["item_id"]),
            title=str(row["title"]),
            url=row["url"],
            body=str(row["excerpt"] or ""),
            published_at=row["published_at"] or row["fetched_at"],
            platform=row["source_type"],
            source_name=row["source_type"],
            source_kind="scanner",
            timestamp_basis="event" if row["published_at"] is not None else "ingested",
        )
        for row in rows
    ]


async def collect(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    limit: int = DEFAULT_LIMIT,
    kinds: tuple[EntryKind, ...] = ("offer", "feed", "source"),
    order: str = "new",
) -> list[FeedEntry]:
    """Все источники одной лентой, новые сверху."""
    limit = max(1, min(int(limit), 200))
    entries: list[FeedEntry] = []
    if "offer" in kinds:
        entries.extend(await _offers(session, owner_id, limit))
    if "feed" in kinds:
        entries.extend(await _feeds(session, owner_id, limit))
    if "source" in kinds:
        entries.extend(await _sources(session, limit))
    floor = datetime.min.replace(tzinfo=UTC)
    if order == "amount":
        # По сумме: крупные сверху. Суммы нет — в конец, а не в начало.
        entries.sort(key=lambda item: (-_amount_value(item.amount), item.title))
    elif order == "importance":
        entries.sort(
            key=lambda item: (
                -(item.extra.get("importance") or 0),
                -(item.extra.get("worth") or 0),
                item.title,
            )
        )
    elif order == "model":
        entries.sort(key=lambda item: (item.source_name or "", item.title))
    else:
        entries.sort(key=lambda item: item.published_at or floor, reverse=True)
    return entries


def _amount_value(text: str | None) -> float:
    """Число из строки суммы для сортировки; нет суммы — -1 (в конец)."""
    if not text:
        return -1.0
    digits = "".join(ch for ch in text.split(";")[0] if ch.isdigit() or ch == ".")
    try:
        return float(digits)
    except ValueError:
        return -1.0


async def counts(session: AsyncSession, owner_id: uuid.UUID) -> dict[str, int]:
    """Visible corpus totals, not loaded-page counts or counts after kinds/limit.

    Includes merged offers and scanner rows lacking display metadata, as before.
    Owner-linked rows are restricted identically to collect; unlinked data is shared.
    """
    offers = await session.scalar(
        text("SELECT count(*) FROM findings WHERE owner_id = :owner"), {"owner": owner_id}
    )
    feeds = await session.scalar(text("SELECT count(*) " + _FEED_FROM), {"owner": owner_id})
    telegram = await session.scalar(
        text("SELECT count(*) " + _TELEGRAM_FROM), {"owner": owner_id}
    )
    # source_items/source_cursors are shared scanner data, without owner linkage.
    sources = await session.scalar(text("SELECT count(*) FROM source_items"))
    return {
        "offer": int(offers or 0),
        "feed": int(feeds or 0) + int(telegram or 0),
        "source": int(sources or 0),
    }
