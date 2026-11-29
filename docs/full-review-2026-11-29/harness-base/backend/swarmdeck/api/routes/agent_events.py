"""История шагов агента и SSE-канал задачи (`Last-Event-ID`, бэкфилл из agent_events)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_events, projects
from swarmdeck.services import tasks as task_service

router = APIRouter()


def _project_of(params: dict[str, Any] | None) -> uuid.UUID | None:
    value = (params or {}).get("project_id")
    try:
        return uuid.UUID(value) if value else None
    except (ValueError, TypeError):
        return None


@router.get("/api/agents/{task_id}/events")
async def task_events(
    request: Request, task_id: uuid.UUID, after: str | None = None, limit: int = 200, auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    cursor = agent_events.parse_after(after)
    async with transaction(sessionmaker_of(request)) as session:
        task = await task_service.require_live_access(session, task_id, owner)
        patterns = await projects.display_patterns(session, _project_of(task.params))
        rows = await agent_events.list_after(session, task_id, cursor, limit)
    items = [agent_events.project_view(row, patterns, full=True) for row in rows]
    return {"schema_version": "0.2", "items": items, "next_after": items[-1]["seq"] if items else cursor}


@router.get("/api/agents/{task_id}/stream")
async def task_event_stream(request: Request, task_id: uuid.UUID, auth: AuthContext = Depends(authenticate)) -> StreamingResponse:
    owner = owner_of(auth)
    sm = sessionmaker_of(request)
    cursor = agent_events.parse_after(request.headers.get("last-event-id") or request.query_params.get("after"))
    async with transaction(sm) as session:
        task = await task_service.require_live_access(session, task_id, owner)
        patterns = await projects.display_patterns(session, _project_of(task.params))
    return stream_response(request, task_id, patterns, cursor)


def stream_response(
    request: Request, task_id: uuid.UUID, patterns: list[str], cursor: int,
    still_allowed: Callable[[], Awaitable[bool]] | None = None,
) -> StreamingResponse:
    sm = sessionmaker_of(request)

    async def read(after: int) -> list[dict[str, Any]]:
        async with transaction(sm) as session:
            rows = await agent_events.list_after(session, task_id, after)
        return [agent_events.project_view(row, patterns, full=True) for row in rows]

    revoked = False

    async def fetch(after: int) -> list[dict[str, Any]]:
        nonlocal revoked
        if still_allowed is not None and not await still_allowed():
            revoked = True
            return []
        # Обрыв клиента посреди запроса не должен рвать соединение пула: запрос дочитывается до конца.
        return await asyncio.shield(read(after))

    poll = float(getattr(request.app.state, "stream_poll", 1.0))

    async def gen():
        async for chunk in agent_events.stream(fetch, after=cursor, poll_seconds=poll, still_open=lambda: not revoked):
            if await request.is_disconnected():
                return
            yield chunk

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
