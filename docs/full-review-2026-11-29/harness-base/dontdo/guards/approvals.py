"""B31/B41: согласие владельца — на конкретное действие над конкретной целью и её версией.

Чистые проверки без БД: сервис передаёт факты согласия (с учётом срока) и запрос действия.
Общее «да», метка «важный», выключенный автостоп и согласие на другое действие согласием не считаются.
Согласие на принятие патча не разрешает развёртывание: это два разных действия (B41).

Канон 2026-10-15: claim автоматический (старые A10/B34 сняты) — для `claim` согласие не требуется,
свой номер правила у него больше нет; `rule_for("claim")` отдаёт общий B31.
"""

from __future__ import annotations

from dataclasses import dataclass

from dontdo.guards.base import GuardViolation

_RULES = {"patch_accept": "B41", "deploy": "B41"}


def rule_for(action_kind: str) -> str:
    return _RULES.get(action_kind, "B31")


@dataclass(frozen=True)
class ApprovalFacts:
    status: str  # действующий статус: просроченное pending/approved приходит как "expired"
    action_kind: str
    target_type: str
    target_id: str
    target_revision: int
    payload_hash: str


@dataclass(frozen=True)
class ActionRequest:
    action_kind: str
    target_type: str
    target_id: str
    target_revision: int
    payload_hash: str


_BOUND_FIELDS = ("action_kind", "target_type", "target_id", "target_revision", "payload_hash")


def require_consumable(approval: ApprovalFacts, request: ActionRequest) -> None:
    """Отказ, если согласие не действует или выдано на другое действие, цель, версию или содержимое."""
    rule = rule_for(request.action_kind)
    if approval.status != "approved":
        raise GuardViolation(rule, "нет действующего согласия владельца", code="approval_required")
    for name in _BOUND_FIELDS:
        if getattr(approval, name) != getattr(request, name):
            raise GuardViolation(
                rule,
                "согласие выдано на другое действие или другую версию: нужно новое",
                code="approval_required",
            )
