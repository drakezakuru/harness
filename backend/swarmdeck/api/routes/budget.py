"""Бюджет владельца: обзор, лимиты, ручная сверка неопределённых вызовов, снятие блокировки (C06/C07, команды C0).

`GET /api/budget` — политики (автостоп по платному расходу, расходники), расход за окно, блокировка, неопределённые вызовы.
`PATCH /api/budget/{scope}` — лимит и включённость (ревизия политики обязательна). `POST /api/budget/settle` — фактическая стоимость
неопределённого вызова по данным провайдера. `POST /api/budget/unblock` — снять блокировку после расхода выше оценки."""

from __future__ import annotations

import uuid
from dataclasses import asdict
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr

from dontdo.guards.secrets import redact_text
from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_envelope,
    require_create,
    require_revision,
)
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.db import transaction
from swarmdeck.services import budget_admin
from swarmdeck.services.artifacts import put_artifact
from swarmdeck.services.commands import Outcome
from swarmdeck.wire.c06_budget import BudgetPolicy, BudgetScope
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import decimal_to_money, rev_to_int

router = APIRouter()


class ScopeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: BudgetPolicy
    known_cost_usd: str
    unsettled_bounds_usd: str
    held_bounds_usd: str
    total_usd: str
    remaining_usd: str | None
    blocked: bool


class UncertainOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    attempt_id: str
    operation_state: str
    reservation_state: str
    upper_bound_usd: str
    model: str | None
    occurred_at: str | None
    reason: str | None


class OverviewOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    scopes: list[ScopeOut]
    uncertain: list[UncertainOut]


class PolicyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    limit_usd: StrictStr | None
    enabled: StrictBool


class SettlePayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: uuid.UUID
    actual_cost_usd: StrictStr
    note: StrictStr | None = Field(default=None, max_length=500)  # номер счёта, строка из кабинета провайдера: пойдёт в файл-доказательство


class UnblockPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scopes: list[BudgetScope] = Field(min_length=1, max_length=2)


def _scope(name: str) -> BudgetScope:
    try:
        return BudgetScope(name)
    except ValueError:
        raise SwarmError(ErrorCode.not_found) from None


@router.get("/api/budget", response_model=OverviewOut)
async def get_overview(request: Request, auth: AuthContext = Depends(authenticate)) -> OverviewOut:
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        view = await budget_admin.overview(session)
    scopes = [
        ScopeOut(
            policy=s.policy, known_cost_usd=decimal_to_money(s.known_cost_usd), unsettled_bounds_usd=decimal_to_money(s.unsettled_bounds_usd),
            held_bounds_usd=decimal_to_money(s.held_bounds_usd), total_usd=decimal_to_money(s.total_usd),
            remaining_usd=None if s.remaining_usd is None else decimal_to_money(s.remaining_usd), blocked=s.blocked,
        )
        for s in view.scopes
    ]
    uncertain = [UncertainOut(**asdict(call)) for call in view.uncertain]
    return OverviewOut(scopes=scopes, uncertain=uncertain)


@router.patch("/api/budget/{scope}")
async def edit_policy(scope: str, request: Request, auth: AuthContext = Depends(authenticate)):
    """Лимит и включённость политики. `expected_revision` — ревизия политики из обзора; повтор и гонка отличимы по ревизии."""
    owner_of(auth)
    target = _scope(scope)
    envelope = await read_envelope(request)
    revision = rev_to_int(require_revision(envelope))
    payload = parse_payload(PolicyPayload, envelope)

    async def handler(session) -> Outcome:
        policy = await budget_admin.set_policy(
            session, target, expected_revision=revision, limit_usd=payload.limit_usd, enabled=payload.enabled
        )
        return Outcome(entity_type="budget_policy", entity_id=None, revision=rev_to_int(policy.revision), result=policy.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="budget.policy", target_scope=f"budget:{target.value}", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/budget/settle")
async def settle(request: Request, auth: AuthContext = Depends(authenticate)):
    """Владелец сообщает фактическую стоимость неопределённого вызова (0 — не списали). Повтор той же команды — тот же результат."""
    owner_of(auth)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(SettlePayload, envelope)
    owner_id = owner_of(auth)
    cost = budget_admin.parse_cost(payload.actual_cost_usd)
    evidence_artifact_id = None
    storage = getattr(request.app.state, "artifact_storage", None)
    if storage is not None:
        async with transaction(sessionmaker_of(request)) as session:
            if not await budget_admin.can_settle(session, payload.operation_id):
                storage = None  # заявление будет отклонено (или это повтор уже закрытого): файл-сирота не создаётся
    if storage is not None:  # без хранилища артефактов заявление остаётся строкой учёта, как раньше
        statement = f"owner_statement\noperation: {payload.operation_id}\nactual_cost_usd: {decimal_to_money(cost)}\nnote: {payload.note or ''}\n"
        statement, _ = redact_text(statement)
        async with sessionmaker_of(request)() as session:  # put_artifact открывает транзакцию метаданных сам
            artifact = await put_artifact(
                session, storage, owner_id=owner_id, created_by=owner_id, content=statement.encode("utf-8"), mime_type="text/plain",
                emit_event=False,
            )
            await session.commit()
        evidence_artifact_id = uuid.UUID(artifact.artifact_id)

    async def handler(session) -> Outcome:
        event = await budget_admin.settle_uncertain(
            session, payload.operation_id, actual_cost_usd=payload.actual_cost_usd, evidence_artifact_id=evidence_artifact_id
        )
        return Outcome(entity_type="usage_event", entity_id=uuid.UUID(event.event_id), revision=None, result=event.model_dump(mode="json"))

    return await execute(
        request, auth=auth, command_kind="budget.settle", target_scope=f"operation:{payload.operation_id}",
        target_id=payload.operation_id, envelope=envelope, payload=payload, handler=handler,
    )


@router.post("/api/budget/unblock")
async def unblock(request: Request, auth: AuthContext = Depends(authenticate)):
    """Снять блокировку платных вызовов после расхода выше оценки; пока в области есть неопределённые вызовы — 409 (сначала сверка)."""
    owner_of(auth)
    envelope = await read_envelope(request)
    require_create(envelope)
    payload = parse_payload(UnblockPayload, envelope)

    async def handler(session) -> Outcome:
        await budget_admin.unblock(session, list(payload.scopes))
        return Outcome(entity_type="budget_lock", entity_id=None, revision=None, result={"scopes": [s.value for s in payload.scopes]})

    return await execute(
        request, auth=auth, command_kind="budget.unblock", target_scope="budget:locks", target_id=None,
        envelope=envelope, payload=payload, handler=handler,
    )
