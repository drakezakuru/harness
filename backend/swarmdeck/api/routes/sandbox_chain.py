"""Owner-only API for the CLI coder chain read from the sandbox config file."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import sandbox_chain_settings
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


class ChainBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"]
    expected_revision: StrictStr
    chain: dict[str, Any]


@router.get("/api/settings/sandbox-chain")
async def get_sandbox_chain(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    chain = sandbox_chain_settings.read_chain(sandbox_chain_settings.configured_path())
    async with transaction(sessionmaker_of(request)) as session:
        revision = await sandbox_chain_settings.current_revision(session)
    return JSONResponse(
        {
            "schema_version": "0.2",
            "data": {"chain": chain, "revision": str(revision), "apply_mode": "restart_required"},
        },
        headers={"Cache-Control": "no-store"},
    )


@router.put("/api/settings/sandbox-chain")
async def put_sandbox_chain(request: Request, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_id = owner_of(auth)
    try:
        raw = await read_body(request, limit=64 * 1024)  # лимит применяется при чтении, а не после буферизации всего тела
        body = ChainBody.model_validate(json.loads(raw, object_pairs_hook=_unique_json_object))
    except (json.JSONDecodeError, UnicodeDecodeError, ValidationError, ValueError):
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as session:
        chain, revision, changed = await sandbox_chain_settings.update_chain(
            session,
            body.chain,
            expected_revision=rev_to_int(body.expected_revision),
            actor_id=owner_id,
        )
    return JSONResponse(
        {
            "schema_version": "0.2",
            "data": {
                "chain": chain,
                "revision": str(revision),
                "changed": changed,
                "message": "Изменение применится после перезапуска службы swarmdeck.",
            },
        },
        headers={"Cache-Control": "no-store"},
    )
