"""services.usage: допуск записи об использовании, непогашенная граница, разбор черновика — без БД."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from swarmdeck.services import usage
from swarmdeck.wire.c07_usage import UsageDraft
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

OP, RUN = uuid.uuid4(), uuid.uuid4()
SECRET = "sk-" + "a" * 40


def draft(**over) -> UsageDraft:
    base = {
        "operation_id": str(OP), "task_id": None, "run_id": None, "credential_id": None, "source_id": None, "service": "synthetic",
        "account_ref": "acc", "model": "m", "agent_role": None, "purpose": "task", "kind": "llm_request", "paid": True,
        "outcome": "success", "sent": "yes", "tokens_in": 10, "tokens_out": 5, "cache_read_tokens": 0, "cache_write_tokens": 0,
        "credits": None, "cost_usd": "0.5", "cost_basis": "provider_reported", "occurred_at": format_time(datetime(2026, 10, 12, tzinfo=UTC)),
        "incurred_at": format_time(datetime(2026, 10, 12, tzinfo=UTC)), "source_revision": "1", "price_revision": "1", "meta": {"limitations": []},
    }
    return UsageDraft.model_validate({**base, **over})


def attempt(state="dispatched", run_id=None):
    return SimpleNamespace(state=state, operation_id=OP, run_id=run_id)


def reservation(state="dispatched", bound="2"):
    return SimpleNamespace(state=state, upper_bound_usd=Decimal(bound))


def code_of(call, *args, **kwargs):
    with pytest.raises(SwarmError) as info:
        call(*args, **kwargs)
    return info.value.code


def test_an_unsent_attempt_needs_no_reservation_or_dispatch():
    usage._check_admission(draft(sent="no", outcome="error", cost_usd=None, cost_basis="unknown"), None, attempt("prepared"))


def test_a_sent_call_needs_a_dispatched_or_final_attempt():
    assert code_of(usage._check_admission, draft(), reservation(), attempt("prepared")) == ErrorCode.state_conflict
    for state in ("dispatched", "final"):
        usage._check_admission(draft(), reservation(), attempt(state))


def test_without_a_reservation_only_a_confirmed_free_call_is_admitted():
    assert code_of(usage._check_admission, draft(paid=True), None, attempt()) == ErrorCode.budget_unknown
    with pytest.raises(ValueError):  # «бесплатный» вызов без подтверждения не создаётся даже на уровне контракта
        draft(paid=False, cost_basis="provider_reported")
    usage._check_admission(draft(paid=False, cost_basis="free_confirmed", cost_usd="0"), None, attempt())


@pytest.mark.parametrize(("state", "ok"), [("dispatched", True), ("uncertain", True), ("settled", True), ("held", False), ("released", False)])
def test_a_reservation_must_be_past_dispatch_to_take_usage(state, ok):
    if ok:
        usage._check_admission(draft(), reservation(state), attempt())
    else:
        assert code_of(usage._check_admission, draft(), reservation(state), attempt()) == ErrorCode.state_conflict


def test_usage_for_another_operation_or_run_is_refused():
    assert code_of(usage._check_admission, draft(operation_id=str(uuid.uuid4())), reservation(), attempt()) == ErrorCode.state_conflict
    assert code_of(usage._check_admission, draft(run_id=str(uuid.uuid4())), reservation(), attempt(run_id=RUN)) == ErrorCode.state_conflict
    usage._check_admission(draft(run_id=str(RUN)), reservation(), attempt(run_id=RUN))
    usage._check_admission(draft(run_id=str(uuid.uuid4())), reservation(), attempt(run_id=None))  # у попытки нет запуска — сравнивать не с чем
    usage._check_admission(draft(operation_id=None), reservation(), attempt())


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"reservation": None, "draft": draft()}, "0"),
        ({"reservation": reservation(bound="2"), "draft": draft(sent="no", outcome="error", cost_usd=None, cost_basis="unknown")}, "0"),
        ({"reservation": reservation(bound="2"), "draft": draft(cost_usd=None, cost_basis="unknown")}, "2"),
        ({"reservation": reservation(bound="2"), "draft": draft(outcome="unknown", cost_usd="0.5")}, "1.5"),
        ({"reservation": reservation(bound="2"), "draft": draft(outcome="unknown", cost_usd="5")}, "0"),
        ({"reservation": reservation(bound="2"), "draft": draft(outcome="success", cost_usd="0.5")}, "0"),
    ],
    ids=["no-reservation", "unsent", "cost-unknown", "partial-unknown", "overrun-unknown", "settled-success"],
)
def test_the_pending_liability_is_the_unreconciled_part_of_the_bound(kwargs, expected):
    assert usage._pending_liability(kwargs["draft"], kwargs["reservation"]) == Decimal(expected)


async def test_the_clock_accepts_aware_times_and_refuses_naive_ones():
    aware = datetime(2026, 10, 12, tzinfo=UTC)
    assert await usage._db_now(None, aware) is aware
    with pytest.raises(SwarmError) as info:
        await usage._db_now(None, datetime(2026, 10, 12))
    assert info.value.code == ErrorCode.validation_error


def test_a_draft_is_validated_and_neither_the_fields_nor_the_event_key_may_hold_secrets():
    ok = usage._draft(draft().model_dump(mode="python"), "key-1")
    assert isinstance(ok, UsageDraft) and usage._draft(draft(), "key-1") == ok
    assert code_of(usage._draft, draft(), f"ключ {SECRET}") is not None
    assert code_of(usage._draft, {**draft().model_dump(mode="python"), "service": SECRET}, "key-1") is not None
    assert code_of(usage._draft, {**draft().model_dump(mode="python"), "tokens_in": -1}, "key-1") == ErrorCode.validation_error
