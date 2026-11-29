"""Маршрут настроек автопилота: чтение и изменение без перезапуска службы."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import autopilot_settings, harness_autopilot_status, swarm_progress

router = APIRouter()

FIELDS = (
    "enabled",
    "max_parallel",
    "model",
    "retry_limit",
    "model_restart",
    "max_agents_per_node",
    "browser_max_contexts",
    "waits_give_up_minutes",
    "browser_engine",
    "browser_ram_mb",
    "browser_cpu_millicores",
    "browser_pids",
    "browser_navigation_timeout_s",
    "browser_settle_ms",
    "browser_max_text_chars",
    "browser_max_artifact_mb",
    "agent_ram_mb",
    "agent_cpu_percent",
    "agent_home_quota_mb",
    "agent_log_mb",
    "agent_log_files",
    "agent_stop_grace_s",
    "disk_reserve_gb",
    "min_free_ram_mb",
)


@router.get("/api/autopilot")
async def get_autopilot(auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)  # только владелец установки
    return {"schema_version": "0.2", "data": autopilot_settings.load().as_dict()}


@router.get("/api/autopilot/progress")
async def autopilot_progress(auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Процент выполнения по трём роям: главный, Codex, сайт.

    Считается по файлам автопилота (очередь, аудит, REPORT.md), а не по базе: так видно и то,
    что ещё в работе, и то, что отвергнуто гейтом.
    """
    owner_of(auth)
    return {"schema_version": "0.2", "data": swarm_progress.collect()}


@router.get("/api/autopilot/harness")
async def harness_autopilot(auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Этапы, попытки, события и текущая работа автопилота харнесса (снимок, только чтение)."""
    owner_of(auth)
    return {"schema_version": "0.2", "data": harness_autopilot_status.collect()}


@router.put("/api/autopilot")
async def put_autopilot(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    values = {key: body[key] for key in FIELDS if key in body}
    return {"schema_version": "0.2", "data": autopilot_settings.save(values).as_dict()}
