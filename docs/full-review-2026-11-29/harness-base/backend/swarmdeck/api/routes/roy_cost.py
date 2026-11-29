# SPDX-License-Identifier: AGPL-3.0-or-later
"""Стоимость роя: реальные токены/деньги по агенту и задаче, отчёт «оценка плана vs факт».

Один owner-эндпоинт `GET /api/roy/cost` для трёх экранов панели:

* `agents` — `tokens_in/out`, `cost_usd`, `unknown_calls` по агенту и моделям;
* `jobs` — те же поля по задаче (`job_id` = `tasks.id`);
* `waves` — оценка из `swarm_plans.estimated_cost_usd`, факт из `roy_usage_ledger`,
  отклонение в долларах и процентах.

Файл подхватывается автодискавери роутеров (`api/app.py`: «новый файл в `api/routes/`
с `router = APIRouter()` попадает в приложение без правки этого файла»). Отдельной
строки подключения не требуется.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_cost
from swarmdeck.wire.types import format_time, utc_now

router = APIRouter()


@router.get("/api/roy/cost")
async def get_cost(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner = owner_of(auth)
    now = utc_now()
    async with transaction(sessionmaker_of(request)) as session:
        agents = await roy_cost.agent_costs(session, owner)
        jobs = await roy_cost.job_costs(session, owner)
        waves = await roy_cost.wave_reports(session, owner)
        tools = await roy_cost.tool_costs(session, owner)
        tools_limit = await roy_cost.tools_daily_limit_usd(session)
        tools_today = await roy_cost.tools_spent_today(session)
    return JSONResponse(
        {
            "schema_version": "0.2",
            "data": {
                "generated_at": format_time(now),
                "agents": agents,
                "jobs": jobs,
                "waves": waves,
                # Платные инструменты (Parallel, TinyFish, X): расход рядом с токенами.
                "tools": tools,
                "tools_today_usd": str(tools_today),
                "tools_daily_limit_usd": None if tools_limit is None else str(tools_limit),
            },
        },
        headers={"Cache-Control": "no-store"},
    )