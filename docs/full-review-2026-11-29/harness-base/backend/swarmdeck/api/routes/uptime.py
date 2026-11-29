"""Статус-страница uptime-сторожа для панели (только чтение, владелец).

Отдаёт снимок, который пишет периодический круг `services/uptime.py` (файл — точка подключения,
путь приходит в `app.state.uptime_status_path`). Файла ещё нет — честный «нет данных», а при
настроенном реестре служб — живой разовый опрос без истории (деградация по окну там невозможна,
поэтому ответ помечается `history: false`).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import uptime

router = APIRouter()


@router.get("/api/uptime")
async def get_uptime(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    path = getattr(request.app.state, "uptime_status_path", None)
    if path:
        status = uptime.read_status(path)
        if status is not None:
            return JSONResponse(status, headers={"Cache-Control": "no-store"})
    entries = getattr(request.app.state, "service_registry", None) or []
    if not entries:
        return JSONResponse(
            {"schema_version": uptime.SCHEMA_VERSION, "configured": False, "overall": "no_data", "services": []},
            headers={"Cache-Control": "no-store"},
        )
    # Живой разовый опрос (статус-файл ещё не пишется): латентность есть, истории окна нет.
    watch = uptime.UptimeWatch()
    snapshot = await uptime.probe_round(entries, watch)
    return JSONResponse(
        {**snapshot, "configured": True, "history": False, "stale": False},
        headers={"Cache-Control": "no-store"},
    )
