# SPDX-License-Identifier: AGPL-3.0-or-later
"""Владелец: локальный архив событий роя (список месяцев, скачивание, ручной прогон).

Горячие события живут в `roy_agent_events` 30 дней; ежедневный таймер переносит
старые в `tar.gz` по месяцам (см. `services/roy_archive.py`). Здесь только доступ
по запросу: список, скачивание одного месяца и ручной запуск переноса.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_archive
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


def _data(value) -> JSONResponse:
    return JSONResponse({"schema_version": "0.2", "data": value}, headers=_NO_STORE)


@router.get("/api/roy/archive")
async def list_archive(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    try:
        items = roy_archive.list_archives()
    except ValueError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    return _data({"hot_days": roy_archive.HOT_DAYS, "items": items})


@router.get("/api/roy/archive/{month}")
async def download_archive(
    request: Request, month: str, auth: AuthContext = Depends(authenticate)
) -> StreamingResponse:
    owner_of(auth)
    try:
        name = roy_archive.archive_name(month)
        path = roy_archive.archive_path(roy_archive.archive_dir(), month)
    except ValueError:
        raise SwarmError(ErrorCode.validation_error) from None
    if not path.is_file():
        raise SwarmError(ErrorCode.not_found)
    headers = {
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
        "Content-Length": str(path.stat().st_size),
    }
    return StreamingResponse(
        roy_archive.stream_archive(path), media_type="application/gzip", headers=headers
    )


@router.post("/api/roy/archive/run")
async def run_archive(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Ручной прогон того же переноса, что делает таймер (идемпотентно)."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        report = await roy_archive.run_daily(session)
    return _data(report)