"""Матрица прав owner/author/invited/observer/other и флаг отката."""

import uuid

import pytest

from swarmdeck.services import roles
from swarmdeck.services.roles import Action, Role
from swarmdeck.wire.errors import SwarmError

OWNER, AUTHOR, INVITED, OBSERVER, OTHER = (uuid.uuid4() for _ in range(5))


def r(p):
    return roles.role_of(
        p, owner_id=OWNER, author_id=AUTHOR, invited=frozenset({INVITED}), observers=frozenset({OBSERVER})
    )


def test_role_resolution():
    assert [r(p) for p in (OWNER, AUTHOR, INVITED, OBSERVER, OTHER)] == [
        Role.owner, Role.author, Role.invited, Role.observer, Role.other
    ]


@pytest.mark.parametrize("role,action,allowed", [
    (Role.other, Action.view_status, True), (Role.other, Action.view_live, False),
    (Role.observer, Action.view_live, True), (Role.observer, Action.view_unmasked, False),
    (Role.observer, Action.write, False), (Role.invited, Action.view_unmasked, True),
    (Role.invited, Action.write, True), (Role.invited, Action.invite, False),
    (Role.invited, Action.manage, False), (Role.author, Action.invite, True),
    (Role.owner, Action.manage, True),
])
def test_matrix(role, action, allowed):
    assert roles.can(role, action) is allowed


def test_require_403_and_flag_off(monkeypatch):
    with pytest.raises(SwarmError) as exc:
        roles.require(Role.other, Action.view_live)
    assert exc.value.code.value == "forbidden"
    monkeypatch.setenv("SWARMDECK_AGENTS_ROLES_V1", "0")
    roles.require(Role.other, Action.view_live)
