"""L1-3C: HTTP-поверхность режимов сессии, всплывающих разрешений и журнала решений.

Роутер подключается из уже зарегистрированного `routes/system.py`, поэтому работает в реальном
приложении без правки запрещённых общих файлов. Все маршруты — только для владельца.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import session_modes
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter()


class ActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: str = Field(min_length=1, max_length=128)
    target: str = Field(default="", max_length=256)
    description: str = Field(default="", max_length=2000)
    params: dict[str, Any] = Field(default_factory=dict)
    destructive: bool | None = None

    def to_action(self) -> session_modes.Action:
        return session_modes.Action(
            kind=self.kind,
            target=self.target,
            description=self.description,
            params=self.params,
            destructive=self.destructive,
        )


class ModeBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["observe", "confirm", "full"]


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approve: bool


def _gate(request: Request) -> session_modes.SessionGate:
    return session_modes.gate_for(request)


def _view(gate: session_modes.SessionGate) -> dict[str, Any]:
    return {
        "schema_version": "0.2",
        "mode": gate.mode.value,
        "policy": {mode.value: dict(rules) for mode, rules in session_modes.POLICY.items()},
        "destructive_threshold": session_modes.DESTRUCTIVE_THRESHOLD,
        "pending": [ticket.as_dict() for ticket in gate.pending_tickets()],
        "journal": gate.journal_tail(20),
    }


@router.get("/api/session")
async def get_session(request: Request, auth: AuthContext = Depends(authenticate)) -> dict[str, Any]:
    """Текущий режим, политика, ожидающие согласия и хвост журнала решений."""
    owner_of(auth)
    return _view(_gate(request))


@router.post("/api/session/mode")
async def set_mode(
    body: ModeBody, request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    """Переключить режим сессии. Это и есть поведение: смена режима меняет решения гейта."""
    owner_of(auth)
    gate = _gate(request)
    gate.set_mode(session_modes.SessionMode(body.mode))
    return _view(gate)


@router.get("/api/session/permissions")
async def list_permissions(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    """Ожидающие согласия владельца — для всплывающего окна панели."""
    owner_of(auth)
    gate = _gate(request)
    return {"schema_version": "0.2", "items": [ticket.as_dict() for ticket in gate.tickets()]}


@router.post("/api/session/permissions")
async def request_permission(
    body: ActionBody, request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    """Попросить согласие на конкретное действие (владелец или панель от его имени)."""
    owner = owner_of(auth)
    gate = _gate(request)
    ticket = gate.request_approval(body.to_action(), actor=str(owner))
    return {"schema_version": "0.2", "data": ticket.as_dict()}


@router.post("/api/session/permissions/{ticket_id}/decision")
async def decide_permission(
    ticket_id: str,
    body: DecisionBody,
    request: Request,
    auth: AuthContext = Depends(authenticate),
) -> dict[str, Any]:
    """Одобрить или отклонить заявку. Одобрение одноразовое и только для отпечатка её действия."""
    owner = owner_of(auth)
    gate = _gate(request)
    ticket = gate.decide(ticket_id, approve=body.approve, actor=str(owner))
    return {"schema_version": "0.2", "data": ticket.as_dict()}


@router.post("/api/session/check")
async def check_action(
    body: ActionBody, request: Request, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    """Сухой прогон: что гейт сделает с действием сейчас (без расхода согласия и записи в журнал)."""
    owner_of(auth)
    decision = await _gate(request).preview(body.to_action())
    return {"schema_version": "0.2", "data": decision.as_dict()}


@router.get("/api/session/journal")
async def journal(
    request: Request, limit: int = 50, auth: AuthContext = Depends(authenticate)
) -> dict[str, Any]:
    """Журнал решений гейта: каждая блокировка и каждое разрешение оставляют запись."""
    owner_of(auth)
    if limit < 1 or limit > session_modes.JOURNAL_LIMIT:
        raise SwarmError(ErrorCode.validation_error)
    gate = _gate(request)
    return {"schema_version": "0.2", "items": gate.journal_tail(limit)}
