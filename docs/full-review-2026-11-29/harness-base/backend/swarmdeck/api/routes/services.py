"""Состояние служб и мостов этого сервера (только чтение, M1 плана «несколько серверов»)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import service_registry

router = APIRouter()


@router.get("/api/services")
async def list_services(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    entries = getattr(request.app.state, "service_registry", None) or []
    items = await service_registry.probe_all(entries)
    return JSONResponse({"schema_version": "0.2", "configured": bool(entries), "items": items}, headers={"Cache-Control": "no-store"})
