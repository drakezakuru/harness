"""KPI роя для панели и `/metrics` для внешнего мониторинга.

`GET /api/kpi?days=30` — четыре KPI и история по дням (владелец).
`GET /metrics` — Prometheus 0.0.4: queue depth, active agents, failures, cost, heartbeat age.
Модуль сам подхватывается `discover_routers`; править `api/app.py` не нужно.

Если задан `SWARMDECK_METRICS_TOKEN`, scrape обязан прислать его как
`Authorization: Bearer <token>` (или `X-Metrics-Token`). Переменная читается из окружения,
значение в коде и логах не хранится.
"""

from __future__ import annotations

import hmac
import os
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, Response

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import kpi

router = APIRouter()

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_TOKEN_ENV = "SWARMDECK_METRICS_TOKEN"
_DISABLED_ENV = "SWARMDECK_METRICS_DISABLED"


def _expected_token() -> str | None:
    value = os.environ.get(_TOKEN_ENV, "").strip()
    return value or None


def _is_disabled() -> bool:
    return os.environ.get(_DISABLED_ENV, "").strip().lower() in ("1", "true", "yes")


def _supplied_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return request.headers.get("x-metrics-token", "").strip()


@router.get("/api/kpi")
async def get_kpi(
    request: Request,
    days: int = Query(default=kpi.DEFAULT_WINDOW_DAYS, ge=1, le=366),
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        report = await kpi.collect_kpi(session, days=days)
    return JSONResponse(report, headers={"Cache-Control": "no-store"})


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    if _is_disabled():
        return Response("metrics disabled\n", status_code=404, media_type="text/plain; charset=utf-8")
    expected = _expected_token()
    supplied = _supplied_token(request)
    if expected is None or not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        return Response("forbidden\n", status_code=403, media_type="text/plain; charset=utf-8")
    async with transaction(sessionmaker_of(request)) as session:
        snapshot = await kpi.collect_scrape(session, now=datetime.now(UTC))
    return Response(
        kpi.render_prometheus(snapshot),
        media_type=PROMETHEUS_CONTENT_TYPE,
        headers={"Cache-Control": "no-store"},
    )