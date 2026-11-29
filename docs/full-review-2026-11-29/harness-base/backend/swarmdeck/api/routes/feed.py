"""Чтение для панели: лента событий и snapshot (C09), расход (C07). Только владелец."""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.api.sse import stream_events
from swarmdeck.core.db import transaction
from swarmdeck.services import approvals, feed, tasks, usage
from swarmdeck.services import stop as stop_service
from swarmdeck.wire.c07_usage import UsageEvent, UsageResponse
from swarmdeck.wire.c09_feed import (
    FeedFilter,
    FeedPage,
    Snapshot,
    SnapshotScope,
    reconcile_last_event_id,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()
LIST_LIMIT = 200


class UsageRawEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[UsageEvent]


def _signing_key(request: Request) -> bytes:
    key = request.app.state.feed_signing_key
    if key is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return key


def _state_reader(owner_id: uuid.UUID):
    async def read(session, scope: SnapshotScope, task_id: str | None) -> dict[str, Any]:
        if scope is SnapshotScope.system:
            page = await tasks.list_task_snapshots(session, limit=LIST_LIMIT)
            system = await stop_service.get_system_snapshot(session)
            decisions = await approvals.list_approvals(session, owner_id=owner_id, limit=LIST_LIMIT)
            return {
                "system": system.model_dump(mode="json"),
                "tasks": {"items": [t.model_dump(mode="json") for t in page.items], "next_cursor": page.next_cursor},
                "approvals": {"items": [a.model_dump(mode="json") for a in decisions], "next_cursor": None},
            }
        task = await tasks.get_task_snapshot(session, uuid.UUID(str(task_id)))
        children = await tasks.list_task_snapshots(session, parent_task_id=task.task_id, limit=LIST_LIMIT)
        return {
            "task": task.model_dump(mode="json"),
            "children": {
                "items": [t.model_dump(mode="json") for t in children.items], "next_cursor": children.next_cursor
            },
        }

    return read


@router.get("/api/feed", response_model=FeedPage)
async def get_feed(
    request: Request,
    cursor: str | None = None,
    limit: int = 100,
    task_id: str | None = None,
    run_id: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> FeedPage:
    owner_of(auth)
    key = _signing_key(request)
    try:
        flt = FeedFilter(task_id=task_id, run_id=run_id)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    async with transaction(sessionmaker_of(request)) as session:
        return await feed.page(
            session, principal_id=str(auth.principal_id), signing_key=key, cursor=cursor, limit=limit, filters=flt
        )


@router.get("/api/snapshot", response_model=Snapshot)
async def get_snapshot(
    request: Request,
    scope: SnapshotScope = SnapshotScope.system,
    task_id: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> Snapshot:
    owner = owner_of(auth)
    key = _signing_key(request)
    async with transaction(sessionmaker_of(request), isolation_level="REPEATABLE READ") as session:
        return await feed.snapshot(
            session, principal_id=str(auth.principal_id), signing_key=key, state_reader=_state_reader(owner),
            scope=scope, task_id=task_id,
        )


@router.get("/api/usage", response_model=UsageResponse)
async def get_usage(
    request: Request,
    range: str = "24h",
    bucket: str = "hour",
    timezone: str = "UTC",
    cursor: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> UsageResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await usage.get_usage_report(
            session, range=range, bucket=bucket, timezone=timezone, cursor=cursor
        )


@router.get("/api/usage/raw", response_model=UsageRawEnvelope)
async def get_usage_raw(
    request: Request, tail: int = 100, auth: AuthContext = Depends(authenticate)
) -> UsageRawEnvelope:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return UsageRawEnvelope(items=await usage.get_usage_raw(session, tail=tail))


@router.get("/sse/events")
async def sse_events(
    request: Request,
    cursor: str | None = None,
    task_id: str | None = None,
    last_event_id: str | None = Header(default=None),
    auth: AuthContext = Depends(authenticate),
) -> StreamingResponse:
    owner_of(auth)
    key = _signing_key(request)
    start = reconcile_last_event_id(last_event_id, cursor)
    if start is None:
        raise SwarmError(ErrorCode.validation_error)
    try:
        flt = FeedFilter(task_id=task_id)
    except ValueError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    principal = str(auth.principal_id)
    sessionmaker = sessionmaker_of(request)
    # Курсор проверяется до начала потока: протухший даёт обычный HTTP 410.
    async with transaction(sessionmaker) as session:
        await feed.page(session, principal_id=principal, signing_key=key, cursor=start, limit=1, filters=flt)

    async def authorized() -> None:
        owner_of(await request.app.state.authenticator.authenticate(request))

    return StreamingResponse(
        stream_events(
            sessionmaker, principal_id=principal, signing_key=key, cursor=start, filters=flt,
            still_authorized=authorized,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
