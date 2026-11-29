import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.spawn import validate_owner_task_role, validate_spawn


@pytest.mark.parametrize("role", ["claim", "verify"])
def test_spawn_rejects_restricted_roles(role: str) -> None:
    with pytest.raises(GuardViolation):
        validate_spawn(role=role, parent_capabilities=set(), child_capabilities=set())


def test_spawn_does_not_expand_parent_capabilities() -> None:
    with pytest.raises(GuardViolation):
        validate_spawn(
            role="researcher",
            parent_capabilities={"search"},
            child_capabilities={"search", "registration"},
        )


def test_spawn_accepts_a_subset_without_inheriting_all_capabilities() -> None:
    validate_spawn(
        role="finder",
        parent_capabilities={"search", "fetch"},
        child_capabilities={"search"},
    )


@pytest.mark.parametrize("role", ["claim", "verify"])
def test_owner_creation_rejects_restricted_roles(role: str) -> None:
    with pytest.raises(GuardViolation):
        validate_owner_task_role(role)
