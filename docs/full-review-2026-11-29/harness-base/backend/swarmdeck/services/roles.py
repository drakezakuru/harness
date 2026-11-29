"""Матрица прав агентов/проектов: своё полностью, чужое — статус (решения владельца 2026-11-03)."""

from __future__ import annotations

import os
import uuid
from enum import StrEnum

from swarmdeck.wire.errors import ErrorCode, SwarmError


class Role(StrEnum):
    owner = "owner"
    author = "author"
    invited = "invited"
    observer = "observer"
    other = "other"


class Action(StrEnum):
    view_status = "view_status"
    view_live = "view_live"
    view_unmasked = "view_unmasked"
    write = "write"
    manage = "manage"
    invite = "invite"


_MATRIX: dict[Role, frozenset[Action]] = {
    Role.owner: frozenset(Action),
    Role.author: frozenset(Action),
    Role.invited: frozenset({Action.view_status, Action.view_live, Action.view_unmasked, Action.write}),
    Role.observer: frozenset({Action.view_status, Action.view_live}),
    Role.other: frozenset({Action.view_status}),
}


def enabled() -> bool:
    return os.environ.get("SWARMDECK_AGENTS_ROLES_V1", "1") != "0"


def role_of(principal: uuid.UUID, *, owner_id: uuid.UUID | None, author_id: uuid.UUID | None,
            invited: frozenset[uuid.UUID] = frozenset(), observers: frozenset[uuid.UUID] = frozenset()) -> Role:
    if principal == owner_id:
        return Role.owner
    if principal == author_id:
        return Role.author
    if principal in invited:
        return Role.invited
    if principal in observers:
        return Role.observer
    return Role.other


def can(role: Role, action: Action) -> bool:
    return not enabled() or action in _MATRIX[role]


def require(role: Role, action: Action) -> None:
    if not can(role, action):
        raise SwarmError(ErrorCode.forbidden, "недостаточно прав")


def author_role(principal: uuid.UUID, *authors: uuid.UUID | None) -> Role:
    """Автор ресурса (или автор его проекта) — полный доступ; остальные владельцы — только статус."""
    return Role.author if principal in authors else Role.other
