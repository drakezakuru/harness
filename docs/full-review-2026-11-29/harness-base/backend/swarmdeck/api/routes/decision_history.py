"""`GET /api/history`: история решений с фильтрами и `GET /api/history/export.csv`."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import decision_history

router = APIRouter()
EXPORT_MAX = 5000


@router.get("/api/history")
async def history(
    request: Request, kind: str | None = None, project: uuid.UUID | None = None, actor: uuid.UUID | None = None,
    since: datetime | None = None, until: datetime | None = None, cursor: str | None = None, limit: int = 50,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return await decision_history.query(
            session, kind=kind, project_id=project, actor_id=actor, since=since, until=until, cursor=cursor, limit=limit, viewer=owner,
        )


@router.get("/api/history/export.csv")
async def export_csv(
    request: Request, kind: str | None = None, project: uuid.UUID | None = None, actor: uuid.UUID | None = None,
    since: datetime | None = None, until: datetime | None = None, auth: AuthContext = Depends(authenticate),
) -> Response:
    owner = owner_of(auth)
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    async with transaction(sessionmaker_of(request)) as session:
        while len(items) < EXPORT_MAX:
            page = await decision_history.query(
                session, kind=kind, project_id=project, actor_id=actor, since=since, until=until, cursor=cursor,
                limit=decision_history.PAGE_MAX, viewer=owner,
            )
            items.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
    return Response(
        decision_history.to_csv(items), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="decision-history.csv"'},
    )
