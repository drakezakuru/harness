"""SSE-лог агента из реестра: `GET /api/agent-registry/{agent_id}/log/stream`.

Модуль отдельный, чтобы не редактировать общий `api/routes/agent_registry.py`:
`discover_routers()` подхватывает его автоматически по имени файла (точка подключения —
ничего вставлять в `api/app.py` не нужно).

Доступ — только владелец. Путь к логу заново проверяется по разрешённым корням; содержимое
отдаётся хвостом и с редактированием секретов (`agent_log_stream`).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import agent_log_stream as log_stream_service
from swarmdeck.services import agent_registry
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


async def _resolve_log_path(session: AsyncSession, agent_id: uuid.UUID) -> str | None:
    """Путь из записи реестра, повторно проверенный на разрешённый корень (не доверяем БД)."""
    entry = await agent_registry._entry(session, agent_id)
    path = agent_registry._log_path(entry.log_path, roots=agent_registry.DEFAULT_LOG_ROOTS)
    # канонизация через realpath + запрет секретов/dontdo: SSE не открывает к ним доступ
    return log_stream_service.safe_log_path(path, roots=agent_registry.DEFAULT_LOG_ROOTS)


@router.get("/api/agent-registry/{agent_id}/log/stream")
async def agent_log_stream(
    request: Request,
    agent_id: uuid.UUID,
    lines: int = 200,
    auth: AuthContext = Depends(authenticate),
) -> Any:
    owner_of(auth)
    if type(lines) is not int or not 1 <= lines <= log_stream_service.MAX_STREAM_LINES:
        raise SwarmError(ErrorCode.validation_error)
    async with transaction(sessionmaker_of(request)) as session:
        path = await _resolve_log_path(session, agent_id)
    stream = log_stream_service.stream_log(path, agent_id=str(agent_id), max_lines=lines)
    return StreamingResponse(stream, media_type="text/event-stream", headers=log_stream_service.SSE_HEADERS)