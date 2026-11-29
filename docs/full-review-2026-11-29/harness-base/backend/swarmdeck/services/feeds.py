"""Реестр источников информации: CRUD с CAS по ревизии, фильтры и фасеты, ручной и плановый сбор.

Источник не удаляется — выключается. Находки из записей автоматически не создаются: их берёт искатель (`list_items`)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import lolz as lolz_guard
from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import REDACTED, SENSITIVE_KEYS, redact_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.feeds import FeedItemRow, InfoFeed
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import feed_readers as readers
from swarmdeck.services.common import database_errors
from swarmdeck.wire.c19_feeds import (
    Facets,
    Feed,
    FeedHealth,
    FeedInput,
    FeedItem,
    FeedList,
    FeedMeta,
    FeedPatch,
    FeedPlatform,
    RunReport,
)
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev, rev_to_int

LIST_LIMIT = 500
ITEMS_LIMIT = 200
SWEEP_MAX_FEEDS = 50
SWEEP_PLATFORMS = (FeedPlatform.rss, FeedPlatform.web, FeedPlatform.reddit)
RUNNABLE = {FeedPlatform.rss, FeedPlatform.web, FeedPlatform.reddit, FeedPlatform.other}
_SECRET_KEYS = re.compile(r"(?i)(token|key|secret|pass|pwd|auth|sig|session|sid|code|bearer|cookie)")
_TRACKING = re.compile(r"(?i)^(utm_\w+|fbclid|gclid|yclid|ref_src)$")
_TG_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
_X_NAME = re.compile(r"[A-Za-z0-9_]{1,15}")
_DISCORD_CODE = re.compile(r"[A-Za-z0-9-]{2,32}")
_OTHER_TEXT = re.compile(r"[^\x00-\x1f]{1,200}")


def _bad(field: str = "url_or_handle", code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def _path_parts(parts) -> list[str]:
    return [p for p in parts.path.split("/") if p]


def _host_of(value: str):
    """Разбор значения как URL (допускает ввод без схемы, «t.me/name»)."""
    raw = value.strip()
    if "://" not in raw and "." in raw.split("/", 1)[0]:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"}:
        return None
    return parts, (parts.hostname or "").lower().removeprefix("www.")


def guess_platform(value: str) -> FeedPlatform:
    value = value.strip()
    if value.startswith("lolz:"):
        return FeedPlatform.lolz
    if value.startswith("r/"):
        return FeedPlatform.reddit
    if value.startswith("@"):
        return FeedPlatform.telegram
    found = _host_of(value)
    if found is None:
        return FeedPlatform.other
    parts, host = found
    path = parts.path.lower()
    if host in {"t.me", "telegram.me"}:
        return FeedPlatform.telegram
    if host in {"reddit.com", "old.reddit.com"} and path.startswith("/r/"):
        return FeedPlatform.reddit
    if host in {"x.com", "twitter.com", "mobile.twitter.com"}:
        return FeedPlatform.x
    if host in {"discord.gg", "discord.com", "discordapp.com"}:
        return FeedPlatform.discord
    if host in {"lolz.live", "zelenka.guru", "lolz.guru"}:
        return FeedPlatform.lolz
    if path.endswith((".rss", ".xml", "/feed", "/feed/", "/rss", "/atom")) or "/rss" in path or "/feed" in path:
        return FeedPlatform.rss
    return FeedPlatform.web


def canonical_url(value: str) -> str:
    """Публичный http(s)-адрес без userinfo и ключей в запросе; схема и хост — в нижнем регистре, фрагмент отброшен."""
    try:
        target = net.parse_fetch_url(value.strip())
    except GuardViolation:
        raise _bad() from None
    if target.is_ip_literal:
        raise _bad()
    query = []
    for key, val in parse_qsl(urlsplit(value.strip()).query, keep_blank_values=True):
        if _TRACKING.match(key):
            continue
        if _SECRET_KEYS.search(key):
            raise _bad("url_or_handle", "secret_in_url")
        query.append((key, val))
    path = urlsplit(target.path_query).path
    default = 443 if target.scheme == "https" else 80
    host = target.host if target.port == default else f"{target.host}:{target.port}"
    return f"{target.scheme}://{host}{path}" + (f"?{urlencode(query)}" if query else "")


def canonical_handle(platform: FeedPlatform, value: str) -> str:
    value = value.strip()
    if not value or len(value) > 2048:
        raise _bad()
    found = _host_of(value) if "://" in value or "/" in value else None
    parts, host = found if found else (None, "")
    segments = _path_parts(parts) if parts else []
    match platform:
        case FeedPlatform.telegram:
            name = value.removeprefix("@")
            if parts:
                if host not in {"t.me", "telegram.me"} or not segments:
                    raise _bad()
                name = segments[1] if segments[0] == "s" and len(segments) > 1 else segments[0]
            if _TG_NAME.fullmatch(name) is None:
                raise _bad()
            return "@" + name.lower()
        case FeedPlatform.lolz:
            raw = value.removeprefix("lolz:")
            if parts:
                if host not in {"lolz.live", "zelenka.guru", "lolz.guru"} or len(segments) < 2 or segments[0] != "forums":
                    raise _bad()
                raw = segments[1]
            if not raw.isdecimal():
                raise _bad()
            try:
                lolz_guard.validate_forum(int(raw))
            except GuardViolation:
                raise _bad("url_or_handle", "forum_not_allowed") from None
            return f"lolz:{int(raw)}"
        case FeedPlatform.reddit:
            name = value.removeprefix("r/")
            if parts:
                if host not in {"reddit.com", "old.reddit.com"} or len(segments) < 2 or segments[0].lower() != "r":
                    raise _bad()
                name = segments[1]
            if readers.REDDIT_NAME.fullmatch(name) is None:
                raise _bad()
            return f"r/{name.lower()}"
        case FeedPlatform.x:
            name = value.removeprefix("@")
            if parts:
                if host not in {"x.com", "twitter.com", "mobile.twitter.com"} or not segments:
                    raise _bad()
                name = segments[0]
            if _X_NAME.fullmatch(name) is None:
                raise _bad()
            return "@" + name.lower()
        case FeedPlatform.discord:
            if not parts:
                raise _bad()
            if host == "discord.gg" and segments:
                code = segments[0]
            elif host in {"discord.com", "discordapp.com"} and len(segments) == 2 and segments[0] == "invite":
                code = segments[1]
            else:
                raise _bad()
            if _DISCORD_CODE.fullmatch(code) is None:
                raise _bad()
            return f"https://discord.gg/{code}"
        case FeedPlatform.rss | FeedPlatform.web:
            return canonical_url(value)
        case _:
            if value.startswith(("http://", "https://")):
                return canonical_url(value)
            if _OTHER_TEXT.fullmatch(value) is None:
                raise _bad()
            return value


def _iso(value: datetime | None) -> str | None:
    return None if value is None else format_time(value)


def _visibility(owner_id: uuid.UUID | None, *, system: bool = False):
    """Only trusted background callers opt into all linked feeds explicitly.

    No owner means shared/unlinked feeds only, never implicit system access.
    The registry link, not the platform label, determines ownership.
    """
    if system:
        if owner_id is not None:
            raise ValueError("owner and system scopes are mutually exclusive")
        return True
    shared = InfoFeed.telegram_registry_id.is_(None)
    if owner_id is None:
        return shared
    owned = select(TelegramRegistry.id).where(TelegramRegistry.owner_id == owner_id)
    return or_(shared, InfoFeed.telegram_registry_id.in_(owned))


def _public_value(value: Any) -> Any:
    """Reuse the shared secret guard without changing C19's DTO shape."""
    if isinstance(value, str):
        return redact_text(value)[0]
    if isinstance(value, dict):
        return {
            redact_text(str(key))[0]: REDACTED if str(key).lower() in SENSITIVE_KEYS else _public_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_public_value(item) for item in value]
    return value


def _public_url(value: str | None) -> str | None:
    return None if value is not None and redact_text(value)[1] else value


def _dto(row: InfoFeed) -> Feed:
    return Feed.model_validate(
        _public_value({
            "feed_id": str(row.id), "revision": int_to_rev(row.revision), "platform": row.platform, "url_or_handle": row.url_or_handle,
            "title": row.title, "language": row.language, "country": row.country, "size_class": row.size_class, "tags": list(row.tags or []),
            "notes": row.notes, "enabled": row.enabled, "health": row.health, "health_detail": row.health_detail,
            "last_run_at": _iso(row.last_run_at), "last_ok_at": _iso(row.last_ok_at),
            "telegram_registry_id": None if row.telegram_registry_id is None else str(row.telegram_registry_id),
            "lolz_source_ref": row.lolz_source_ref, "created_at": format_time(row.created_at),
        })
    )


def _item_dto(row: FeedItemRow) -> FeedItem:
    return FeedItem.model_validate(
        _public_value({
            "item_id": str(row.id), "feed_id": str(row.feed_id), "external_id": row.external_id, "url": _public_url(row.url), "title": row.title,
            "text": row.body, "published_at": _iso(row.published_at), "fetched_at": format_time(row.fetched_at),
        })
    )


@database_errors
async def create_feed(
    session: AsyncSession, data: Mapping[str, Any], *, telegram_registry_id: uuid.UUID | None = None, lolz_source_ref: str | None = None,
    health: FeedHealth = FeedHealth.unknown, health_detail: str | None = None,
) -> Feed:
    try:
        parsed = FeedInput.model_validate(dict(data))
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    handle = canonical_handle(parsed.platform, parsed.url_or_handle)
    if await session.scalar(select(InfoFeed.id).where(InfoFeed.platform == parsed.platform.value, InfoFeed.url_or_handle == handle)):
        raise SwarmError(ErrorCode.state_conflict, field_errors=[FieldError(field="url_or_handle", code="duplicate")])
    if parsed.platform in readers.HINTS and health is FeedHealth.unknown:
        health, health_detail = FeedHealth.session_missing, readers.HINTS[parsed.platform]
    row = InfoFeed(
        id=uuid.uuid4(), platform=parsed.platform.value, url_or_handle=handle, title=parsed.title, language=parsed.language,
        country=parsed.country, size_class=parsed.size_class.value, tags=list(parsed.tags), notes=parsed.notes, enabled=parsed.enabled,
        revision=1, health=health.value, health_detail=health_detail, telegram_registry_id=telegram_registry_id, lolz_source_ref=lolz_source_ref,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return _dto(row)


async def _locked(session: AsyncSession, feed_id: uuid.UUID | str, *, owner_id: uuid.UUID | None = None, system: bool = False) -> InfoFeed:
    row = await session.scalar(
        select(InfoFeed).where(InfoFeed.id == uuid.UUID(str(feed_id)), _visibility(owner_id, system=system)).with_for_update().execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


@database_errors
async def update_feed(session: AsyncSession, feed_id: uuid.UUID | str, *, expected_revision: str | int, patch: Mapping[str, Any], owner_id: uuid.UUID | None = None) -> Feed:
    if not patch:
        raise _bad("patch", "empty")
    try:
        parsed = FeedPatch.model_validate(dict(patch))
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    row = await _locked(session, feed_id, owner_id=owner_id)
    if row.revision != rev_to_int(str(expected_revision)):
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    merged = {
        "title": row.title, "language": row.language, "country": row.country, "size_class": row.size_class, "tags": list(row.tags or []),
        "notes": row.notes, "enabled": row.enabled,
    }
    for name in patch:  # явный null у language/country/notes очищает поле
        value = getattr(parsed, name)
        merged[name] = value.value if hasattr(value, "value") else value
    try:
        meta = FeedMeta.model_validate(merged)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    row.title, row.language, row.country, row.size_class = meta.title, meta.language, meta.country, meta.size_class.value
    row.tags, row.notes, row.enabled = list(meta.tags), meta.notes, meta.enabled
    row.revision += 1
    row.updated_at = func.now()
    await session.flush()
    await session.refresh(row)
    return _dto(row)


@database_errors
async def get_feed(session: AsyncSession, feed_id: uuid.UUID | str, *, owner_id: uuid.UUID | None = None, system: bool = False) -> Feed:
    row = await session.scalar(select(InfoFeed).where(InfoFeed.id == uuid.UUID(str(feed_id)), _visibility(owner_id, system=system)).execution_options(populate_existing=True))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _dto(row)


@dataclass(frozen=True)
class Filters:
    platform: str | None = None
    language: str | None = None
    country: str | None = None
    size_class: str | None = None
    enabled: bool | None = None
    q: str | None = None


def _where(f: Filters, skip: str | None = None) -> list:
    cond = []
    for name in ("platform", "language", "country", "size_class"):
        value = getattr(f, name)
        if value and name != skip:
            cond.append(getattr(InfoFeed, name) == value)
    if f.enabled is not None:
        cond.append(InfoFeed.enabled.is_(f.enabled))
    if f.q and f.q.strip():
        like = "%" + re.sub(r"([\\%_])", r"\\\1", f.q.strip()[:100]) + "%"
        cond.append(or_(InfoFeed.title.ilike(like), InfoFeed.url_or_handle.ilike(like), InfoFeed.notes.ilike(like), func.array_to_string(InfoFeed.tags, " ").ilike(like)))
    return cond


@database_errors
async def list_feeds(session: AsyncSession, filters: Filters | None = None, *, owner_id: uuid.UUID | None = None, system: bool = False) -> FeedList:
    """Строки и фасеты имеют одинаковую owner-границу до LIMIT и подсчёта."""
    f = filters or Filters()
    visible = _visibility(owner_id, system=system)
    rows = await session.scalars(select(InfoFeed).where(visible, *_where(f)).order_by(InfoFeed.created_at, InfoFeed.id).limit(LIST_LIMIT))
    facets: dict[str, dict[str, int]] = {}
    for name in ("platform", "language", "country", "size_class"):
        column = getattr(InfoFeed, name)
        counted = await session.execute(select(column, func.count()).where(visible, *_where(f, name), column.is_not(None)).group_by(column))
        facets[name] = {str(key): int(count) for key, count in counted}
    return FeedList(items=[_dto(r) for r in rows], facets=Facets(**facets))


@database_errors
async def list_items(
    session: AsyncSession, *, feed_id: uuid.UUID | str | None = None, since: datetime | None = None, limit: int = 100,
    owner_id: uuid.UUID | None = None, system: bool = False,
) -> list[FeedItem]:
    """Записи источников от новых к старым. Для искателя и панели; находок из них автоматически не создаётся."""
    query = select(FeedItemRow).join(InfoFeed, InfoFeed.id == FeedItemRow.feed_id).where(_visibility(owner_id, system=system)).order_by(FeedItemRow.fetched_at.desc(), FeedItemRow.id).limit(max(1, min(limit, ITEMS_LIMIT)))
    if feed_id is not None:
        await get_feed(session, feed_id, owner_id=owner_id, system=system)
        query = query.where(FeedItemRow.feed_id == uuid.UUID(str(feed_id)))
    if since is not None:
        query = query.where(FeedItemRow.fetched_at > since)
    return [_item_dto(r) for r in await session.scalars(query)]


AGENT_TEXT_CHARS = 500


@database_errors
async def read_for_agent(
    session: AsyncSession, *, platform: str | None = None, feed_id: str | None = None, query: str | None = None, limit: int = 10,
    owner_id: uuid.UUID | None = None, system: bool = False,
) -> list[dict[str, Any]]:
    """Свежие записи включённых источников для искателя: короткие строки без служебных полей; фильтры — площадка, источник, подстрока."""
    stmt = (
        select(FeedItemRow, InfoFeed.title, InfoFeed.platform).join(InfoFeed, InfoFeed.id == FeedItemRow.feed_id)
        .where(InfoFeed.enabled.is_(True), _visibility(owner_id, system=system)).order_by(FeedItemRow.fetched_at.desc(), FeedItemRow.id).limit(max(1, min(limit, 30)))
    )
    if platform:
        stmt = stmt.where(InfoFeed.platform == platform)
    if feed_id:
        await get_feed(session, feed_id, owner_id=owner_id, system=system)
        stmt = stmt.where(FeedItemRow.feed_id == uuid.UUID(feed_id))
    if query and query.strip():
        like = "%" + re.sub(r"([\\%_])", r"\\\1", query.strip()[:100]) + "%"
        stmt = stmt.where(or_(FeedItemRow.title.ilike(like), FeedItemRow.body.ilike(like)))
    return [
        {"feed": _public_value(title), "platform": plat, "title": _public_value(row.title or "")[:200], "url": _public_url(row.url), "published_at": _iso(row.published_at),
         "text": _public_value(row.body or "")[:AGENT_TEXT_CHARS]}
        for row, title, plat in await session.execute(stmt)
    ]


async def _store(sm: async_sessionmaker[AsyncSession], feed_id: uuid.UUID, outcome: readers.ReadOutcome, now: datetime) -> RunReport:
    new = 0
    async with transaction(sm) as session:
        row = await _locked(session, feed_id, system=True)
        for entry in outcome.entries[: readers.MAX_ITEMS_PER_RUN]:
            stmt = (
                insert(FeedItemRow)
                .values(
                    id=uuid.uuid4(), feed_id=feed_id, external_id=entry.external_id, url=entry.url, title=entry.title, body=entry.text,
                    published_at=entry.published_at, fetched_at=now,
                )
                .on_conflict_do_nothing(index_elements=["feed_id", "external_id"])
                .returning(FeedItemRow.id)
            )
            if await session.scalar(stmt) is not None:
                new += 1
        delegated = outcome.health is FeedHealth.unknown and outcome.detail == "собирается штатным ридером"
        if not delegated:
            row.health, row.health_detail, row.last_run_at = outcome.health.value, outcome.detail, now
            if outcome.health is FeedHealth.ok:
                row.last_ok_at = now
                if outcome.etag is not None:
                    row.etag = outcome.etag[:500]
                if outcome.last_modified is not None:
                    row.last_modified = outcome.last_modified[:200]
    if delegated:
        return RunReport(status="delegated", note=outcome.detail)
    return RunReport(status=outcome.health.value, new_items=new, seen_items=len(outcome.entries), note=outcome.detail)


async def run_feed(
    sm: async_sessionmaker[AsyncSession], feed_id: uuid.UUID | str, *, fetch: readers.Fetcher, throttle: readers.HostThrottle | None = None,
    now: datetime | None = None, owner_id: uuid.UUID | None = None, system: bool = False,
) -> RunReport:
    """Один сбор: сеть вне транзакции, затем запись новых записей и здоровья. Выключенный источник вручную собрать можно."""
    async with transaction(sm) as session:
        row = await session.scalar(select(InfoFeed).where(InfoFeed.id == uuid.UUID(str(feed_id)), _visibility(owner_id, system=system)).execution_options(populate_existing=True))
        if row is None:
            raise SwarmError(ErrorCode.not_found)
        # Collection uses the raw stored target, never a redacted public DTO.
        target_id, platform, target = row.id, row.platform, row.url_or_handle
        etag, last_modified = row.etag, row.last_modified
    outcome = await readers.read_feed(
        platform, target, fetch=fetch, throttle=throttle, etag=etag, last_modified=last_modified
    )
    report = await _store(sm, target_id, outcome, now or datetime.now(UTC))
    return RunReport.model_validate(_public_value(report.model_dump()))


async def sweep(
    sm: async_sessionmaker[AsyncSession], *, fetch: readers.Fetcher, throttle: readers.HostThrottle | None = None, now: datetime | None = None,
    min_gap: timedelta = timedelta(hours=1),
) -> dict[str, int]:
    """Плановый обход: только включённые rss/web/reddit, не чаще `min_gap`, не больше `SWEEP_MAX_FEEDS` за запуск."""
    now = now or datetime.now(UTC)
    throttle = throttle or readers.HostThrottle()
    async with transaction(sm) as session:
        ids = list(
            await session.scalars(
                select(InfoFeed.id)
                .where(
                    InfoFeed.enabled.is_(True), InfoFeed.platform.in_([p.value for p in SWEEP_PLATFORMS]),
                    or_(InfoFeed.last_run_at.is_(None), InfoFeed.last_run_at < now - min_gap),
                )
                .order_by(InfoFeed.last_run_at.asc().nullsfirst(), InfoFeed.id)
                .limit(SWEEP_MAX_FEEDS)
            )
        )
    totals = {"feeds": len(ids), "new_items": 0, "failed": 0}
    for feed_id in ids:
        report = await run_feed(sm, feed_id, fetch=fetch, throttle=throttle, now=now, system=True)
        totals["new_items"] += report.new_items
        totals["failed"] += report.status in {"error", "blocked"}
    return totals
