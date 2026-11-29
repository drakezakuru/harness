"""B9: патчи агентов — владелец загружает diff, смотрит и принимает или отклоняет. Принятие не применяет и не выкладывает патч."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import execute, parse_payload, read_envelope, require_revision
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import patch_candidates, patches
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


def _seeds(request: Request) -> Path | None:
    return getattr(request.app.state, "patch_seeds_root", None)


class ProposePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    diff: str
    base_label: str
    summary: str
    task_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None


class DecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision: Literal["accept", "reject"]


@router.get("/api/patches")
async def list_patches(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return {"schema_version": "0.2", "items": await patches.list_patches(session)}


@router.get("/api/patches/{patch_id}")
async def get_patch(patch_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return {"schema_version": "0.2", "data": await patches.get_patch(session, patch_id, seeds_root=_seeds(request))}


@router.post("/api/patches")
async def propose_patch(request: Request, auth: AuthContext = Depends(authenticate)):
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(ProposePayload, envelope)

    async def handler(session) -> Outcome:
        result = await patches.propose_patch(
            session, diff=payload.diff, base_label=payload.base_label, summary=payload.summary,
            task_id=payload.task_id, run_id=payload.run_id,
        )
        return Outcome(entity_type="patch", entity_id=uuid.UUID(result["patch_id"]), revision=rev_to_int(result["revision"]), result=result)

    return await execute(
        request, auth=auth, command_kind="patch.propose", target_scope="owner:patches", target_id=None,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )


@router.post("/api/patches/{patch_id}/decision")
async def decide_patch(patch_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(DecisionPayload, envelope)

    async def handler(session) -> Outcome:
        result = await patches.decide_patch(
            session, owner_id=owner, patch_id=patch_id, accept=payload.decision == "accept",
            expected_revision=revision, operation_id=uuid.UUID(envelope.command_id), seeds_root=_seeds(request),
        )
        return Outcome(entity_type="patch", entity_id=patch_id, revision=rev_to_int(result["revision"]), result=result)

    return await execute(
        request, auth=auth, command_kind="patch.decide", target_scope=f"patch:{patch_id}", target_id=patch_id,
        envelope=envelope, payload=payload, handler=handler,
    )


class CandidatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@router.get("/api/patches/{patch_id}/candidate")
async def get_candidate(patch_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        return {"schema_version": "0.2", "data": await patch_candidates.get_candidate(session, patch_id)}


@router.post("/api/patches/{patch_id}/candidate")
async def prepare_candidate(patch_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Подготовка кандидата релиза из принятого патча; выкладку не создаёт (→ п. B41)."""
    owner_of(auth)
    envelope = await read_envelope(request)
    payload = parse_payload(CandidatePayload, envelope)

    async def handler(session) -> Outcome:
        result = await patch_candidates.prepare_candidate(session, patch_id, seeds_root=_seeds(request))
        return Outcome(entity_type="patch", entity_id=patch_id, revision=rev_to_int(result["revision"]), result=result)

    return await execute(
        request, auth=auth, command_kind="patch.prepare_candidate", target_scope=f"patch:{patch_id}", target_id=patch_id,
        envelope=envelope, payload=payload, handler=handler, ok_status=201,
    )
