"""Перезапуск roy-worker из панели: отдельный модуль, чтобы не трогать чужие маршруты роя.

Проблема, которую закрывает кнопка: worker держит код в памяти и живёт сутками. После деплоя
он продолжает работать старым кодом (так не подхватился новый модуль ledger), пока его не
перезапустят руками. Маршрут делает это за владельца — с подтверждением и без shell.

Подтверждение в теле (`{"confirm": "restart"}`) нужно потому, что кнопка необратима: она рвёт
идущую работу worker'а. Без него маршрут отвечает `validation_error`, а не перезапускает службу.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import roy_control, roy_worker_restart
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.api.roy_worker")
router = APIRouter()

AUDIT_ACTION = "roy_worker.restart"
AUDIT_FAILED = "roy_worker.restart_failed"


class RestartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal["restart"]


def _owner(auth: AuthContext) -> uuid.UUID:
    """Рестарт worker'а — действие владельца, не оператора и не агента."""
    return owner_of(auth)


async def _audit(session: Any, *, owner_id: uuid.UUID, action: str, payload: dict[str, Any]) -> None:
    """Запись в цепочку роя. Цепочка append-only, поэтому исход — отдельные действия, а не правка записи."""
    if await session.scalar(text("SELECT to_regclass('public.roy_audit_log')")) is None:
        log.warning("журнал roy_audit_log ещё не создан: рестарт worker не записан")
        return
    await roy_audit.append(
        session,
        actor_kind="owner",
        actor_id=owner_id,
        action=action,
        target=f"roy_worker:{payload.get('unit') or roy_worker_restart.unit_name()}",
        payload=payload,
    )


@router.post("/api/roy/worker/restart")
async def restart_roy_worker(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Перезапустить `swarmdeck-roy-worker` и вернуть новое `ActiveEnterTimestamp`.

    Отказы: нет владельца — `forbidden`; нет `confirm` — `validation_error`; рестарт уже идёт —
    `state_conflict`; systemctl недоступен или вернул ошибку — `dependency_unavailable`
    (панель показывает общую причину, вывод systemctl остаётся в логе, не в ответе).
    """
    owner_id = _owner(auth)
    try:
        RestartBody.model_validate_json(await read_body(request))
    except ValidationError:
        # Подтверждение — часть контракта: без него рестарт не начинается, и это 422, а не 503.
        raise SwarmError(ErrorCode.validation_error) from None
    if roy_worker_restart.is_restarting():
        raise SwarmError(ErrorCode.state_conflict, message="Перезапуск worker уже идёт.")
    # Панель во время миграции только читает: рестарт — эффект, и он тоже ждёт.
    async with transaction(sessionmaker_of(request)) as session:
        await roy_control.ensure_writable(session)
    try:
        result = await roy_worker_restart.restart()
    except SwarmError as error:
        async with transaction(sessionmaker_of(request)) as session:
            await _audit(
                session,
                owner_id=owner_id,
                action=AUDIT_FAILED,
                payload={"unit": roy_worker_restart.unit_name(), "code": error.code.value},
            )
        raise
    async with transaction(sessionmaker_of(request)) as session:
        await _audit(session, owner_id=owner_id, action=AUDIT_ACTION, payload=result)
    return JSONResponse({"schema_version": "0.2", "data": result}, headers={"Cache-Control": "no-store"})
