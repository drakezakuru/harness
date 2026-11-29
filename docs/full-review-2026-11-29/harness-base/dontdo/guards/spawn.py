"""Границы ролей и capability-переноса для дочерних задач."""

from collections.abc import Collection

from dontdo.guards.base import GuardViolation

_SPAWN_ROLES = frozenset({"researcher", "finder", "browser", "coder"})
_RESTRICTED_ROLES = frozenset({"claim", "verify"})
_SYSTEM_ROLES = frozenset({"reviewer"})  # задачи этой роли ставит только сервер, не владелец и не агент


def validate_owner_task_role(role: str) -> None:
    if role in _RESTRICTED_ROLES or role in _SYSTEM_ROLES:
        raise GuardViolation("B34", "Роль задачи требует отдельного решения владельца.")


def validate_spawn(
    *, role: str, parent_capabilities: Collection[str], child_capabilities: Collection[str]
) -> None:
    if role in _RESTRICTED_ROLES:
        raise GuardViolation("B34", "Эта роль недоступна дочернему запуску.")
    if role not in _SPAWN_ROLES:
        raise GuardViolation("B43", "Роль дочернего запуска не разрешена.")
    if not set(child_capabilities).issubset(parent_capabilities):
        raise GuardViolation("B43", "Права дочерней задачи не могут расширять права родителя.")
