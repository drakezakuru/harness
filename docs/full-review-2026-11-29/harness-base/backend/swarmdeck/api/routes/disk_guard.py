"""Owner API настроек автоочистки диска: панель правит пороги, сторож на хостах их читает."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, StrictInt

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.services import disk_guard_settings as dgs
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class DiskGuardSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    clean_pct: StrictInt
    full_pct: StrictInt
    retention_days: StrictInt
    keep_releases: StrictInt
    keep_backups: StrictInt
    workroy_max_gb: StrictInt


@router.get("/api/disk-guard")
async def get_disk_guard(auth: AuthContext = Depends(authenticate)) -> dict:
    return {"settings": dgs.load(), "usage_pct": dgs.usage_percent()}


@router.put("/api/disk-guard")
async def put_disk_guard(body: DiskGuardSettings, auth: AuthContext = Depends(authenticate)) -> dict:
    try:
        saved = dgs.save(body.model_dump())
    except dgs.DiskGuardSettingsError as exc:
        raise SwarmError(ErrorCode.validation_error, str(exc)) from None
    return {"settings": saved, "usage_pct": dgs.usage_percent()}
