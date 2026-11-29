"""Разрешённые loopback-адреса мостов для владельца; env остаётся источником истины."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from dontdo.guards.network import BRIDGE_URLS_ENV, allowed_bridge_url
from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of

router = APIRouter()


@router.get("/api/bridge-urls")
async def get_bridge_urls(auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    urls = sorted({value.strip() for value in os.environ.get(BRIDGE_URLS_ENV, "").split(",")
                   if value.strip() and allowed_bridge_url(value.strip())})
    return JSONResponse({"schema_version": "0.2", "data": {"items": urls}}, headers={"Cache-Control": "no-store"})
