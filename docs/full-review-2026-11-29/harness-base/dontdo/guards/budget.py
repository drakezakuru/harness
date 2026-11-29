"""Бюджетный guard: граница paid dispatch и переходов резерва."""

from __future__ import annotations

from dontdo.guards.base import GuardViolation


def assert_price_known(*, price_known: bool, free_confirmed: bool = False) -> None:
    if not price_known:
        raise GuardViolation("B29", "Стоимость не подтверждена.", code="budget_unknown")


def assert_paid_dispatch(
    *,
    paid: bool | None,
    price_known: bool,
    free_confirmed: bool,
    reservation_id: object | None,
    reservation_state: str | None,
    approval: bool = False,
    important: bool = False,
    autostop_enabled: bool = True,
) -> None:
    """Approval и выключенный автостоп не меняют требование цены и резерва."""
    _ = (approval, important, autostop_enabled)
    assert_price_known(price_known=price_known, free_confirmed=free_confirmed)
    if paid is False and free_confirmed:
        return
    if paid is not True or reservation_id is None or reservation_state != "held":
        raise GuardViolation("B29", "Платное действие требует активный резерв.", code="budget_unknown")


def assert_reservation_transition(
    previous: str,
    following: str,
    *,
    sent: str,
    invalidation_evidence: bool = False,
) -> None:
    allowed = (
        (previous == "held" and following == "dispatched")
        or (previous == "held" and following == "released" and sent == "no")
        or (previous == "dispatched" and following in {"settled", "uncertain"})
        or (previous == "uncertain" and following == "settled")
        or (previous == "settled" and following == "uncertain" and invalidation_evidence)
    )
    if not allowed:
        raise GuardViolation("B29", "Переход резерва не подтверждён.", code="state_conflict")
