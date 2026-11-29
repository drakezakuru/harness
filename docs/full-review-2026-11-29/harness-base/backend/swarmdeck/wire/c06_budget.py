"""C06: бюджетные политики и резервы."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, model_validator

from swarmdeck.wire.types import ID, Count, Money, Revision, Time


class BudgetScope(StrEnum):
    paid_global = "paid_global"
    consumables = "consumables"


class ReservationState(StrEnum):
    held = "held"
    dispatched = "dispatched"
    uncertain = "uncertain"
    settled = "settled"
    released = "released"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class BudgetPolicy(_Strict):
    scope: BudgetScope
    revision: Revision
    currency: Literal["USD"]
    limit: Money | None
    window_seconds: Count
    enabled: StrictBool
    configured: StrictBool

    @model_validator(mode="after")
    def _validate_configuration(self) -> BudgetPolicy:
        if self.window_seconds < 1:
            raise ValueError("budget_window")
        if self.configured != (self.limit is not None):
            raise ValueError("budget_configuration")
        return self


class ReservationScopeRef(_Strict):
    scope: BudgetScope
    policy_revision: Revision


class Reservation(_Strict):
    reservation_id: ID
    revision: Revision
    attempt_id: ID
    scope_refs: list[ReservationScopeRef]
    upper_bound_usd: Money
    source_revision: Revision
    price_revision: Revision
    state: ReservationState
    actual_cost_usd: Money | None
    settlement_event_id: ID | None
    created_at: Time
    dispatched_at: Time | None

    @model_validator(mode="after")
    def _validate_state(self) -> Reservation:
        scopes = [ref.scope for ref in self.scope_refs]
        if BudgetScope.paid_global not in scopes or len(scopes) != len(set(scopes)):
            raise ValueError("reservation_scopes")
        if self.state is ReservationState.settled and self.actual_cost_usd is None:
            raise ValueError("reservation_settlement")
        if self.state is ReservationState.released and self.actual_cost_usd is not None:
            raise ValueError("reservation_release")
        if self.state in {
            ReservationState.dispatched,
            ReservationState.uncertain,
            ReservationState.settled,
        } and self.dispatched_at is None:
            raise ValueError("reservation_dispatch_time")
        if self.state in {ReservationState.held, ReservationState.released} and self.dispatched_at is not None:
            raise ValueError("reservation_dispatch_time")
        return self
