from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from swarmdeck.wire.c06_budget import (
    BudgetPolicy,
    BudgetScope,
    Reservation,
    ReservationScopeRef,
    ReservationState,
)
from swarmdeck.wire.c07_usage import (
    CreditsByUnit,
    UsageAggregate,
    UsageCoverage,
    UsageDraft,
    UsageEntryKind,
    UsageEvent,
    UsageKind,
)


def _id() -> str:
    return str(uuid.uuid4())


def _draft(**overrides):
    return {
        "operation_id": _id(),
        "task_id": None,
        "run_id": None,
        "credential_id": None,
        "source_id": None,
        "service": "synthetic-provider",
        "account_ref": None,
        "model": "fixture-model",
        "agent_role": None,
        "purpose": "task",
        "kind": "llm_request",
        "paid": True,
        "outcome": "unknown",
        "sent": "unknown",
        "tokens_in": None,
        "tokens_out": None,
        "cache_read_tokens": None,
        "cache_write_tokens": None,
        "credits": None,
        "cost_usd": None,
        "cost_basis": "unknown",
        "occurred_at": "2026-10-08T12:00:00.000000Z",
        "incurred_at": None,
        "source_revision": "1",
        "price_revision": "1",
        "meta": {},
        **overrides,
    }


def test_budget_policy_and_reservation_dtos_match_c06() -> None:
    policy = BudgetPolicy(
        scope=BudgetScope.paid_global,
        revision="1",
        currency="USD",
        limit="50",
        window_seconds=86400,
        enabled=True,
        configured=True,
    )
    assert policy.limit == "50"
    with pytest.raises(ValidationError):
        BudgetPolicy.model_validate({**policy.model_dump(), "extra": True})

    reservation = Reservation(
        reservation_id=_id(),
        revision="2",
        attempt_id=_id(),
        scope_refs=[ReservationScopeRef(scope="paid_global", policy_revision="1")],
        upper_bound_usd="0.75",
        source_revision="2",
        price_revision="1",
        state=ReservationState.uncertain,
        actual_cost_usd=None,
        settlement_event_id=None,
        created_at="2026-10-08T12:00:00.000000Z",
        dispatched_at="2026-10-08T12:00:01.000000Z",
    )
    assert reservation.state is ReservationState.uncertain


def test_usage_dtos_reject_float_and_keep_unknown_distinct_from_free() -> None:
    assert UsageDraft.model_validate(_draft()).cost_usd is None
    with pytest.raises(ValidationError):
        UsageDraft.model_validate(_draft(cost_usd=0.6, cost_basis="provider_reported"))
    with pytest.raises(ValidationError):
        UsageDraft.model_validate(_draft(paid=False))
    free = UsageDraft.model_validate(
        _draft(paid=False, cost_usd="0", cost_basis="free_confirmed", outcome="success", sent="yes")
    )
    assert free.cost_basis.value == "free_confirmed"


def test_usage_event_shape_and_aggregate_units() -> None:
    draft = UsageDraft.model_validate(_draft())
    event = UsageEvent(
        event_id=_id(),
        schema_version="0.2",
        event_key="synthetic-event",
        entry_kind=UsageEntryKind.attempt_final,
        accounting_revision="1",
        correction_of=None,
        attempt_id=_id(),
        **draft.model_dump(mode="python"),
        observed_at="2026-10-08T12:00:01.000000Z",
    )
    assert event.entry_kind is UsageEntryKind.attempt_final
    aggregate = UsageAggregate(
        llm_requests=1,
        registrations=0,
        captcha_solves=0,
        other_requests=0,
        not_sent_count=0,
        known_cost_usd="0.6",
        cost_usd=None,
        unknown_cost_count=1,
        reserved_upper_bound_usd="0.15",
        uncertain_count=1,
        tokens_in=None,
        tokens_out=3,
        credits_by_unit=[
            CreditsByUnit(service="provider-a", unit="points", known_amount="2", unknown_count=0),
            CreditsByUnit(service="provider-b", unit="credits", known_amount="7", unknown_count=0),
        ],
        coverage=UsageCoverage.partial,
    )
    assert len(aggregate.credits_by_unit) == 2
    assert aggregate.cost_usd is None and aggregate.known_cost_usd == "0.6"
    with pytest.raises(ValidationError):
        UsageEvent.model_validate({**event.model_dump(mode="python"), "future": 1})


def test_token_applicability_is_kind_specific() -> None:
    with pytest.raises(ValidationError):
        UsageDraft.model_validate(_draft(kind=UsageKind.registration.value, tokens_in=2))
