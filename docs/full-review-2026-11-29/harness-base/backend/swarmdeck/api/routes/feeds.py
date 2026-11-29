"""Реестр источников информации для владельца: список с фасетами, создание, правка по CAS, ручной сбор, записи."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.gateway.safe_fetch import SystemResolver
from swarmdeck.services import feed_readers, feeds
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c19_feeds import Feed, FeedItemList, FeedList
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import parse_time, rev_to_int

router = APIRouter()
_THROTTLE = feed_readers.HostThrottle()


class _Free(BaseModel):
    """Тело команды проверяет сервис (строгая схема), здесь — только объект."""

    model_config = ConfigDict(extra="allow")


def _fetcher(request: Request) -> feed_readers.Fetcher:
    """Тесты подставляют `app.state.feeds_fetch`; по умолчанию — `safe_fetch` с системным резолвером."""
    return getattr(request.app.state, "feeds_fetch", None) or feed_readers.make_fetcher(SystemResolver())


def _outcome(feed: Feed, **extra: Any) -> Outcome:
    return Outcome(entity_type="feed", entity_id=uuid.UUID(feed.feed_id), revision=rev_to_int(feed.revision), result={**feed.model_dump(mode="json"), **extra})


@router.get("/api/feeds", response_model=FeedList)
async def list_feeds(
    request: Request, auth: AuthContext = Depends(authenticate), platform: str | None = None, language: str | None = None,
    country: str | None = None, size_class: str | None = None, enabled: bool | None = None, q: str | None = Query(None, max_length=100),
) -> FeedList:
    owner = owner_of(auth)
    filters = feeds.Filters(platform=platform, language=language, country=country, size_class=size_class, enabled=enabled, q=q)
    async with transaction(sessionmaker_of(request)) as session:
        return await feeds.list_feeds(session, filters, owner_id=owner)


@router.get("/api/feeds/items", response_model=FeedItemList)
async def recent_items(
    request: Request, auth: AuthContext = Depends(authenticate), since: str | None = None, limit: int = Query(100, ge=1, le=200)
) -> FeedItemList:
    owner = owner_of(auth)
    moment: datetime | None = None
    if since is not None:
        try:
            moment = parse_time(since)
        except ValueError:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="since", code="invalid")]) from None
    async with transaction(sessionmaker_of(request)) as session:
        return FeedItemList(items=await feeds.list_items(session, since=moment, limit=limit, owner_id=owner))


@router.get("/api/feeds/{feed_id}/items", response_model=FeedItemList)
async def feed_items(
    feed_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate), limit: int = Query(20, ge=1, le=200)
) -> FeedItemList:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return FeedItemList(items=await feeds.list_items(session, feed_id=feed_id, limit=limit, owner_id=owner))


@router.post("/api/feeds")
async def create_feed(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        return _outcome(await feeds.create_feed(session, envelope.payload))

    return await execute(
        request, auth=auth, command_kind="feed.create", target_scope="feed:new", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.patch("/api/feeds/{feed_id}")
async def patch_feed(feed_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = _Free.model_validate(envelope.payload)

    async def handler(session) -> Outcome:
        return _outcome(await feeds.update_feed(session, feed_id, expected_revision=revision, patch=envelope.payload, owner_id=owner))

    return await execute(
        request, auth=auth, command_kind="feed.patch", target_scope=f"feed:{feed_id}", target_id=feed_id,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/feeds/{feed_id}/run")
async def run_feed(feed_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    payload = _Free.model_validate(envelope.payload)
    sm = sessionmaker_of(request)

    async def handler(session) -> Outcome:
        report = await feeds.run_feed(sm, feed_id, fetch=_fetcher(request), throttle=_THROTTLE, owner_id=owner)
        return _outcome(await feeds.get_feed(session, feed_id, owner_id=owner), run=report.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="feed.run", target_scope=f"feed:{feed_id}", target_id=feed_id,
        envelope=envelope, payload=payload, handler=handler,
    )
