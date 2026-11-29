# SPDX-License-Identifier: AGPL-3.0-or-later
"""Владелец: экран согласия телеметрии и её выключатель.

Телеметрия выключена по умолчанию. Экран отдаёт короткий текст, полный список полей
и ссылку на документ; включение требует текущей версии согласия. Приёмник — отдельный
процесс `swarmdeck.roy_telemetry_receiver` на loopback CHI1.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_telemetry
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class _ConsentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: StrictBool
    consent_version: StrictStr = ""
    endpoint: StrictStr | None = None
    expected_revision: StrictStr = "0"


async def _consent_body(request: Request) -> _ConsentPayload:
    try:
        raw = json.loads(await read_body(request))
        return _ConsentPayload.model_validate(raw)
    except Exception:  # noqa: BLE001 — единый отказ без эха тела
        raise SwarmError(ErrorCode.validation_error) from None


def _view(settings: roy_telemetry.TelemetrySettings) -> dict:
    return {"schema_version": "0.2", "data": roy_telemetry.consent_view(settings)}


@router.get("/api/roy/telemetry")
async def get_telemetry(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        settings = await roy_telemetry.get_settings(session)
    return JSONResponse(_view(settings), headers={"Cache-Control": "no-store"})


@router.post("/api/roy/telemetry/consent")
async def set_consent(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_id = owner_of(auth)
    body = await _consent_body(request)
    try:
        revision = rev_to_int(body.expected_revision)
    except (ValueError, TypeError):
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as session:
        settings = await roy_telemetry.set_consent(
            session,
            enabled=body.enabled,
            consent_version=body.consent_version,
            endpoint=body.endpoint,
            expected_revision=revision,
            actor_id=owner_id,
        )
    return JSONResponse(_view(settings), headers={"Cache-Control": "no-store"})


@router.post("/api/roy/telemetry/test")
async def queue_test_event(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Поставить пробное событие в очередь — проверка, что согласие и приёмник работают."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        event_id = await roy_telemetry.enqueue(
            session,
            {"kind": "error", "error_type": "TestEvent", "error_message": "swarmdeck telemetry test"},
        )
    return JSONResponse(
        {"schema_version": "0.2", "data": {"queued": event_id is not None, "spool_id": event_id}},
        headers={"Cache-Control": "no-store"},
    )