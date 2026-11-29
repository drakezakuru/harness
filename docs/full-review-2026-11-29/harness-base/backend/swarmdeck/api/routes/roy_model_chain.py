"""Node-token endpoint с упорядоченной fallback-цепочкой моделей (P32).

Worker не имеет доступа к БД и не должен знать имена моделей: он спрашивает
мастера. Путь уникален относительно ``roy_control.routes`` (там ``/api/roy``),
поэтому регистрация отдельная — новый файл подхватывается ``discover_routers``
без правки ``api/app.py``.

Ответ: ``{"schema_version":"0.2","models":["...", ...]}`` — только порядок
владельца (``roy_settings.models`` + ``conductor_settings.fallback_models``).
Токен узла проверяется тем же ``roy_control.nodes.authenticate``, что claim.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from swarmdeck.api.app import sessionmaker_of
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import nodes
from swarmdeck.services import model_fallback
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise SwarmError(ErrorCode.unauthenticated)
    token = header.split(" ", 1)[1].strip()
    if not token:
        raise SwarmError(ErrorCode.unauthenticated)
    return token


@router.get("/api/roy/model-chain")
async def get_model_chain(request: Request) -> dict[str, Any]:
    async with transaction(sessionmaker_of(request)) as session:
        await nodes.authenticate(session, _bearer(request))
        models = await model_fallback.load_configured_models(session)
    return {"schema_version": "0.2", "models": models}
