"""Telegram boundaries: → B2, B3, B6, B29, B30, B31 (нумерация ЗАПРЕТЫ.md от 2026-10-15).

Канон 2026-10-15 (решение владельца): A13 (аккаунт-читатель только читает) и старый B46
(внешняя отправка выключена) сняты — аккаунт может вступать в каналы и писать. Остаются
гигиена секретов (не логировать и не отдавать) и механика согласий на конкретную отправку.
"""

from __future__ import annotations

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets


def metadata(values) -> None:
    assert_no_secrets(values)


def require_dispatch(*, external_enabled: bool, approved: bool, current: bool) -> None:
    # external_enabled: с 2026-10-15 отправка разрешена (старый B46 снят); параметр оставлен
    # для совместимости вызовов и намеренно не проверяется.
    if not approved or not current:
        raise GuardViolation(
            "B31", "current exact approval required", code="approval_required"
        )


def require_assignment(
    *, active: bool, action: str, actions: list[str], target: str, targets: list[str]
) -> None:
    if not active or action not in actions or target not in targets:
        raise GuardViolation("B31", "assignment unavailable", code="forbidden")


def require_media_budget(*, known_price: bool, reserved: bool) -> None:
    if not known_price:
        raise GuardViolation("B29", "price unavailable", code="budget_unknown")
    if not reserved:
        raise GuardViolation("B29", "reservation required", code="budget_exceeded")


def require_owner_account_read(kind: str, action: str) -> None:
    """С 2026-10-15 (A13 снят) аккаунту разрешены любые действия: чтение, вступление, отправка.

    Функция оставлена как единая точка проверки: если владелец вернёт ограничение,
    оно появится здесь, а вызывающий код менять не придётся.
    """
    return None
