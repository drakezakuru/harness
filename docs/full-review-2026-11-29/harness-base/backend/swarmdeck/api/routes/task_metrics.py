"""Метрики задач для панели (L8-METRICS): pass@1, цена, токены, wall-clock, доля координации.

`GET /api/task-metrics?days=30&task_class=…` — срез по классу задачи, по модели, по классу+модели
и `mode_comparison` с парой single/multi на одном классе с дельтами (владелец).
`GET /api/task-metrics/view?…` — те же числа страницей панели (services/task_metrics_view.py).
Модуль сам подхватывается `discover_routers`; править `api/app.py` не нужно. Данные — SQL-агрегаты
`services/task_metrics.py` по таблице `task_metrics`, которую пишет каждый терминальный переход
задачи (включая провал и отмену).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import task_metrics, task_metrics_view

router = APIRouter()


@router.get("/api/task-metrics")
async def get_task_metrics(
    request: Request,
    days: int = Query(default=task_metrics.DEFAULT_WINDOW_DAYS, ge=1, le=task_metrics.MAX_WINDOW_DAYS),
    task_class: str | None = Query(default=None, min_length=1, max_length=task_metrics.CLASS_MAX_LEN),
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        report = await task_metrics.collect_task_metrics(session, days=days, task_class=task_class)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.get("/api/task-metrics/view")
async def get_task_metrics_view(
    request: Request,
    days: int = Query(default=task_metrics.DEFAULT_WINDOW_DAYS, ge=1, le=task_metrics.MAX_WINDOW_DAYS),
    task_class: str | None = Query(default=None, min_length=1, max_length=task_metrics.CLASS_MAX_LEN),
    auth: AuthContext = Depends(authenticate),
) -> HTMLResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        report = await task_metrics.collect_task_metrics(session, days=days, task_class=task_class)
    return HTMLResponse(
        task_metrics_view.render_task_metrics_html(report), headers={"Cache-Control": "no-store"}
    )
