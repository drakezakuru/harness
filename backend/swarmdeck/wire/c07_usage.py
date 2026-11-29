"""C07: immutable usage events, SQL aggregate DTOs, and report filters."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, model_validator

from swarmdeck.wire.types import ID, Count, Cursor, DecimalQuantity, Money, Revision, Time


class UsageEntryKind(StrEnum):
    attempt_final = "attempt_final"
    adjustment = "adjustment"
    balance_snapshot = "balance_snapshot"


class UsagePurpose(StrEnum):
    task = "task"
    credential_check = "credential_check"
    verify = "verify"
    claim = "claim"
    reconciliation = "reconciliation"
    system = "system"


class UsageKind(StrEnum):
    llm_request = "llm_request"
    registration = "registration"
    captcha_solve = "captcha_solve"
    balance_snapshot = "balance_snapshot"
    other = "other"


class UsageOutcome(StrEnum):
    success = "success"
    error = "error"
    cancelled = "cancelled"
    unknown = "unknown"


class UsageSent(StrEnum):
    yes = "yes"
    no = "no"
    unknown = "unknown"


class UsageCostBasis(StrEnum):
    provider_reported = "provider_reported"
    tariff_calculated = "tariff_calculated"
    free_confirmed = "free_confirmed"
    unknown = "unknown"


class UsageCoverage(StrEnum):
    complete = "complete"
    partial = "partial"


class UsageRange(StrEnum):
    hour = "1h"
    day = "24h"
    week = "7d"
    month = "30d"
    all = "all"


class UsageBucket(StrEnum):
    hour = "hour"
    day = "day"
    month = "month"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class UsageMeta(_Strict):
    transport_protocol: StrictStr | None = None
    reported_model: StrictStr | None = None
    reported_model_trust: StrictStr | None = None
    limitations: list[StrictStr] = Field(default_factory=list)


class UsageCredits(_Strict):
    amount: DecimalQuantity
    unit: StrictStr


class UsageDraft(_Strict):
    """Full absolute accounting snapshot accepted by the usage service."""

    operation_id: ID | None
    task_id: ID | None
    run_id: ID | None
    credential_id: ID | None
    source_id: ID | None
    service: StrictStr
    account_ref: StrictStr | None
    model: StrictStr | None
    agent_role: StrictStr | None
    purpose: UsagePurpose
    kind: UsageKind
    paid: StrictBool | None
    outcome: UsageOutcome | None
    sent: UsageSent
    tokens_in: Count | None
    tokens_out: Count | None
    cache_read_tokens: Count | None
    cache_write_tokens: Count | None
    credits: UsageCredits | None
    cost_usd: Money | None
    cost_basis: UsageCostBasis
    occurred_at: Time
    incurred_at: Time | None
    source_revision: Revision | None
    price_revision: Revision | None
    meta: UsageMeta

    @model_validator(mode="after")
    def _validate_cost_and_metrics(self) -> UsageDraft:
        if self.cost_basis is UsageCostBasis.unknown and self.cost_usd is not None:
            raise ValueError("unknown_cost_has_value")
        if self.cost_basis is UsageCostBasis.free_confirmed and (
            self.paid is not False
            or self.cost_usd is None
            or Decimal(self.cost_usd) != 0
        ):
            raise ValueError("free_confirmation")
        if self.paid is False and self.cost_basis is not UsageCostBasis.free_confirmed:
            raise ValueError("free_requires_confirmation")
        if self.kind is not UsageKind.llm_request and any(
            value is not None
            for value in (
                self.tokens_in,
                self.tokens_out,
                self.cache_read_tokens,
                self.cache_write_tokens,
            )
        ):
            raise ValueError("tokens_not_applicable")
        return self


class UsageEvent(_Strict):
    event_id: ID
    schema_version: Literal["0.2"]
    event_key: StrictStr
    entry_kind: UsageEntryKind
    accounting_revision: Revision
    correction_of: ID | None
    attempt_id: ID | None
    operation_id: ID | None
    task_id: ID | None
    run_id: ID | None
    credential_id: ID | None
    source_id: ID | None
    service: StrictStr
    account_ref: StrictStr | None
    model: StrictStr | None
    agent_role: StrictStr | None
    purpose: UsagePurpose
    kind: UsageKind
    paid: StrictBool | None
    outcome: UsageOutcome | None
    sent: UsageSent
    tokens_in: Count | None
    tokens_out: Count | None
    cache_read_tokens: Count | None
    cache_write_tokens: Count | None
    credits: UsageCredits | None
    cost_usd: Money | None
    cost_basis: UsageCostBasis
    occurred_at: Time
    incurred_at: Time | None
    observed_at: Time
    source_revision: Revision | None
    price_revision: Revision | None
    meta: UsageMeta

    @model_validator(mode="after")
    def _validate_shape(self) -> UsageEvent:
        if not self.event_key or len(self.event_key.encode("utf-8")) > 512:
            raise ValueError("event_key")
        if self.entry_kind is UsageEntryKind.attempt_final and (
            self.attempt_id is None or self.correction_of is not None or self.accounting_revision != "1"
        ):
            raise ValueError("attempt_final_shape")
        if self.entry_kind is UsageEntryKind.adjustment and (
            self.attempt_id is None
            or self.correction_of is None
            or int(self.accounting_revision) <= 1
        ):
            raise ValueError("adjustment_shape")
        if self.entry_kind is UsageEntryKind.balance_snapshot and (
            self.attempt_id is not None
            or self.correction_of is not None
            or self.kind is not UsageKind.balance_snapshot
        ):
            raise ValueError("balance_snapshot_shape")
        if self.kind is UsageKind.balance_snapshot and self.entry_kind is not UsageEntryKind.balance_snapshot:
            raise ValueError("balance_snapshot_kind")
        return self


class CreditsByUnit(_Strict):
    service: StrictStr
    unit: StrictStr
    known_amount: DecimalQuantity
    unknown_count: Count


class UsageAggregate(_Strict):
    llm_requests: Count
    registrations: Count
    captcha_solves: Count
    other_requests: Count
    not_sent_count: Count
    known_cost_usd: Money
    cost_usd: Money | None
    unknown_cost_count: Count
    reserved_upper_bound_usd: Money
    uncertain_count: Count
    tokens_in: Count | None
    tokens_out: Count | None
    credits_by_unit: list[CreditsByUnit]
    coverage: UsageCoverage


class UsageSeriesPoint(_Strict):
    bucket_start: Time
    bucket_label: StrictStr
    totals: UsageAggregate


class UsageModelTotal(_Strict):
    model: StrictStr | None
    totals: UsageAggregate


class UsageAccountTotal(_Strict):
    account_ref: StrictStr | None
    totals: UsageAggregate


class UsageResponse(_Strict):
    schema_version: Literal["0.2"]
    timezone: StrictStr
    as_of: Time
    series: list[UsageSeriesPoint]
    totals: UsageAggregate
    by_model: list[UsageModelTotal]
    by_account: list[UsageAccountTotal]
    next_cursor: Cursor | None


__all__ = [
    "CreditsByUnit",
    "UsageAccountTotal",
    "UsageAggregate",
    "UsageBucket",
    "UsageCostBasis",
    "UsageCoverage",
    "UsageDraft",
    "UsageEntryKind",
    "UsageEvent",
    "UsageKind",
    "UsageMeta",
    "UsageModelTotal",
    "UsageOutcome",
    "UsagePurpose",
    "UsageRange",
    "UsageResponse",
    "UsageSent",
    "UsageSeriesPoint",
]
