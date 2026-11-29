"""Фоновые задачи по расписанию: что настроено и чем закончился последний запуск (только чтение для владельца)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import scheduler
from swarmdeck.wire.types import format_time

router = APIRouter()


class LastRun(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    detail: str | None
    due_at: str
    finished_at: str | None


class JobItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_key: str
    name: str
    subject: str | None
    enabled: bool
    schedule: dict[str, Any]
    last_run: LastRun | None


class JobList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[JobItem]


@router.get("/api/jobs", response_model=JobList)
async def list_jobs(request: Request, auth: AuthContext = Depends(authenticate)) -> JobList:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        statuses = await scheduler.list_status(session)
    return JobList(items=[
        JobItem(
            job_key=s.job.job_key, name=s.job.name, subject=s.job.subject, enabled=s.job.enabled, schedule=s.job.schedule,
            last_run=None if s.last_status is None else LastRun(
                status=s.last_status, detail=s.last_detail, due_at=format_time(s.last_due_at),
                finished_at=None if s.last_finished_at is None else format_time(s.last_finished_at),
            ),
        )
        for s in statuses
    ])
