import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.operations import (
    forbid_blind_retry,
    forbid_paid_dispatch_without_reservation,
    require_failure_evidence,
    require_reconcile_evidence,
)


@pytest.mark.parametrize("state", ["dispatched", "unknown"])
def test_nonrepeatable_unresolved_is_never_retried(state):
    with pytest.raises(GuardViolation) as caught:
        forbid_blind_retry(safety="nonrepeatable", state=state, provider_window_ok=True)
    assert caught.value.rule == "B30" and caught.value.code == "operation_unknown"


def test_read_only_and_known_outcomes_retry_freely():
    for state in ("dispatched", "unknown", "failed", "prepared"):
        forbid_blind_retry(safety="read_only", state=state)
    for safety in ("nonrepeatable", "remote_idempotent", "read_only"):
        forbid_blind_retry(safety=safety, state="failed")


def test_remote_idempotent_needs_a_proven_provider_window():
    with pytest.raises(GuardViolation):
        forbid_blind_retry(safety="remote_idempotent", state="unknown")
    forbid_blind_retry(safety="remote_idempotent", state="unknown", provider_window_ok=True)


def test_failure_and_reconcile_need_evidence():
    for check in (require_failure_evidence, require_reconcile_evidence):
        with pytest.raises(GuardViolation) as caught:
            check(None)
        assert caught.value.rule == "B30" and caught.value.code == "validation_error"
        check("evidence")


def test_paid_dispatch_needs_a_reservation():
    with pytest.raises(GuardViolation) as caught:
        forbid_paid_dispatch_without_reservation(paid=True, reservation_id=None)
    assert caught.value.rule == "B29" and caught.value.code == "budget_unknown"
    forbid_paid_dispatch_without_reservation(paid=True, reservation_id="r")
    forbid_paid_dispatch_without_reservation(paid=False, reservation_id=None)
