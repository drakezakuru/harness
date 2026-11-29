"""Результат прогона harness (B1): owner-scoped манифест и дескриптор скачивания. Только чтение, cookie владельца."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import harness_results
from swarmdeck.wire.harness_results import RunResultEnvelope

router = APIRouter()


@router.get("/api/harness/runs/{run_id}/result", response_model=RunResultEnvelope)
async def get_run_result(run_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await harness_results.get_result(session, owner_id=owner, run_id=run_id)
    return JSONResponse(RunResultEnvelope(data=data).model_dump(mode="json"), headers={"Cache-Control": "no-store"})
