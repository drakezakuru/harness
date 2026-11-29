# SPDX-License-Identifier: AGPL-3.0-or-later
"""Волны роя: экран «Волна», карточка diff/REPORT и локальный откат к SHA до мержа.

`GET /api/roy/waves*` — данные экрана «Волна роя» (a14-dashboard).
`POST /api/roy/waves/{wave_id}/rollback` возвращает `rollback_sha` и фактический `head_sha`;
откат локальный, push не делается (a14-merge-core).

Маршруты подхватываются автопоиском `api/discovery.py`; общий `api/app.py`
править не нужно. Пути к цепочке и репозиторию — из окружения:
- `SWARMDECK_ROY_CHAIN_DIR` (по умолчанию `/srv/swarmdeck/data/roy-master`);
- `SWARMDECK_ROY_REPO` (по умолчанию `/srv/swarmdeck/app`).
Секреты не читаются.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_rollback, roy_wave_dashboard
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}

DEFAULT_STATE_DIR = "/srv/swarmdeck/data/roy-master"
DEFAULT_REPO = "/srv/swarmdeck/app"


def _data(value: dict) -> JSONResponse:
    return JSONResponse({"schema_version": "0.2", "data": value}, headers=_NO_STORE)


def _paths() -> tuple[Path, Path]:
    state_raw = os.environ.get("SWARMDECK_ROY_CHAIN_DIR", DEFAULT_STATE_DIR).strip()
    repo_raw = os.environ.get("SWARMDECK_ROY_REPO", DEFAULT_REPO).strip()
    if not state_raw.startswith("/") or not repo_raw.startswith("/"):
        raise SwarmError(ErrorCode.validation_error, "пути волн должны быть абсолютными")
    return Path(state_raw), Path(repo_raw)


@router.get("/api/roy/waves")
async def get_waves(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_wave_dashboard.dashboard(session, owner_id=owner)
    return _data(data)


@router.get("/api/roy/waves/tasks/{task_id}")
async def get_wave_task(
    request: Request, task_id: str, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner = owner_of(auth)
    try:
        parsed = uuid.UUID(task_id)
    except (ValueError, TypeError):
        raise SwarmError(ErrorCode.validation_error) from None
    storage = getattr(request.app.state, "artifact_storage", None)
    async with transaction(sessionmaker_of(request)) as session:
        data = await roy_wave_dashboard.task_card(
            session, owner_id=owner, task_id=parsed, storage=storage
        )
    return _data(data)


@router.get("/api/roy/waves/agents/{agent_name}")
async def get_wave_agent(
    request: Request, agent_name: str, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    owner_of(auth)
    chain, root = roy_wave_dashboard.load_state()
    data = roy_wave_dashboard.agent_card(chain, agent_name, root=root)
    return _data(data)


@router.post("/api/roy/waves/{wave_id}/rollback")
async def rollback_wave_endpoint(
    request: Request,
    wave_id: str = PathParam(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    expected_sha: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    owner_of(auth)
    state_dir, repo = _paths()
    result = await run_in_threadpool(
        roy_rollback.rollback_wave,
        state_dir,
        wave_id,
        repo=repo,
        expected_sha=expected_sha,
    )
    return {"schema_version": "0.2", **result.as_dict()}