from __future__ import annotations

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.budget import assert_paid_dispatch, assert_reservation_transition


def test_paid_dispatch_requires_known_price_and_held_reservation() -> None:
    with pytest.raises(GuardViolation) as unknown:
        assert_paid_dispatch(
            paid=True,
            price_known=False,
            free_confirmed=False,
            reservation_id=None,
            reservation_state=None,
            approval=True,
            important=True,
            autostop_enabled=False,
        )
    assert unknown.value.code == "budget_unknown"

    with pytest.raises(GuardViolation) as missing:
        assert_paid_dispatch(
            paid=True,
            price_known=True,
            free_confirmed=False,
            reservation_id=None,
            reservation_state=None,
        )
    assert missing.value.code == "budget_unknown"

    assert_paid_dispatch(
        paid=True,
        price_known=True,
        free_confirmed=False,
        reservation_id=object(),
        reservation_state="held",
    )


def test_free_confirmed_is_not_unknown_price() -> None:
    assert_paid_dispatch(
        paid=False,
        price_known=True,
        free_confirmed=True,
        reservation_id=None,
        reservation_state=None,
    )
    with pytest.raises(GuardViolation) as caught:
        assert_paid_dispatch(
            paid=False,
            price_known=False,
            free_confirmed=True,
            reservation_id=None,
            reservation_state=None,
        )
    assert caught.value.code == "budget_unknown"


def test_release_requires_proven_not_sent_and_unknown_reserves_never_expire() -> None:
    assert_reservation_transition("held", "released", sent="no")
    for state in ("held", "dispatched", "uncertain"):
        with pytest.raises(GuardViolation):
            assert_reservation_transition(state, "released", sent="unknown")
    for state in ("dispatched", "uncertain"):
        with pytest.raises(GuardViolation):
            assert_reservation_transition(state, "released", sent="no")
    assert_reservation_transition("dispatched", "uncertain", sent="unknown")
    assert_reservation_transition("uncertain", "settled", sent="yes")
