"""Owner-only read API for model aliases and their configured sources."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services.model_aliases import list_model_aliases

router = APIRouter()


@router.get("/api/settings/model-aliases")
async def get_model_aliases(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        items = await list_model_aliases(session)
    return JSONResponse(
        {"schema_version": "0.2", "data": {"items": items}},
        headers={"Cache-Control": "no-store"},
    )
