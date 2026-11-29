"""Находки парсеров предложений (all-finds.jsonl) — только чтение и только маска (B6)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import researchers_parsers_view

router = APIRouter()


@router.get("/api/researchers/finds")
async def list_parsers_finds(
    limit: int = 50,
    offset: int = 0,
    source: str | None = None,
    q: str | None = None,
    gate: str | None = None,
    value_guess: str | None = None,
    only_credentials: bool = False,
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    owner_of(auth)
    # `_load` читает и парсит весь свод: в event loop это блокирует другие запросы.
    payload = await asyncio.to_thread(
        researchers_parsers_view.query,
        limit=limit,
        offset=offset,
        source=source,
        q=q,
        gate=gate,
        value_guess=value_guess,
        only_credentials=only_credentials,
    )
    return JSONResponse({"schema_version": "0.2", **payload}, headers={"Cache-Control": "no-store"})


@router.get("/api/researchers/summary")
async def parsers_summary(auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    payload = await asyncio.to_thread(researchers_parsers_view.summary)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})