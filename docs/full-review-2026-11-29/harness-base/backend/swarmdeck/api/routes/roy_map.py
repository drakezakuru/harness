# SPDX-License-Identifier: AGPL-3.0-or-later
"""Владелец: карта роя — карточки узлов (нагрузка, агенты, очередь, стоимость).

Карточки собираются из таблиц волн 1–5; отсутствующие источники честно показываются
как «нет данных». Панель обновляет экран раз в 10 секунд.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_map
from swarmdeck.wire.types import format_time, utc_now

router = APIRouter()


@router.get("/api/roy/map")
async def get_map(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    now = utc_now()
    async with transaction(sessionmaker_of(request)) as session:
        cards = await roy_map.node_cards(session, now=now)
    return JSONResponse(
        {
            "schema_version": "0.2",
            "data": {
                "generated_at": format_time(now),
                "cost_window_hours": int(roy_map.COST_WINDOW.total_seconds() // 3600),
                "nodes": cards,
            },
        },
        headers={"Cache-Control": "no-store"},
    )