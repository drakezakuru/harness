"""C11: ручная сверка модели (приблизительная). Единственный словарь вердиктов — `resembles / discrepancies / insufficient_evidence`.

Результат — сигнал для владельца, а не доказательство подлинности и не вход маршрутизации. Значений `genuine`/`fake` в схеме нет."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictBool, StrictStr

from swarmdeck.wire.types import ID, Count, Money, Revision, Time, text_max

METHOD_VERSION = "v1-selfreport"
MAX_SELECTIONS = 5
Short = text_max(512)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Verdict(StrEnum):
    resembles = "resembles"  # «похоже» на заявленное семейство по доступным сигналам
    discrepancies = "discrepancies"  # «есть расхождения»: наблюдаемое противоречит заявленному
    insufficient_evidence = "insufficient_evidence"  # «недостаточно данных» (в т. ч. технический отказ)


class Availability(StrEnum):
    ok = "ok"
    technical_error = "technical_error"


class VerificationSelection(_Strict):
    source_id: ID
    alias: StrictStr


class VerificationCommandPayload(_Strict):
    selections: list[VerificationSelection]
    budget_limit_usd: Money | None = None  # обязателен, если среди выбранных есть платные модели


class ModelCheckObservation(_Strict):
    check_id: ID
    request_id: ID
    source_id: ID
    alias: StrictStr
    declared_model: StrictStr
    availability: Availability
    protocol_ok: StrictBool | None
    reported_model: Short | None  # type: ignore[valid-type]
    usage_reported: StrictBool
    tokens_in: Count | None
    tokens_out: Count | None
    observations: list[Short]  # type: ignore[valid-type]
    limitations: list[Short]  # type: ignore[valid-type]
    verdict: Verdict
    method_version: StrictStr


class VerificationReport(_Strict):
    per_source: list[ModelCheckObservation]
    discrepancies: list[ID]
    insufficient_evidence: list[ID]
    technical_errors: list[ID]
    budget_limit_usd: Money | None
    unknown_cost_count: Count
    method_version: StrictStr
    limitations: list[Short]  # type: ignore[valid-type]


class VerificationRequest(_Strict):
    request_id: ID
    revision: Revision
    state: Literal["queued", "running", "completed", "failed"]
    selections: list[VerificationSelection]
    budget_limit_usd: Money | None
    method_version: StrictStr
    created_at: Time
    finished_at: Time | None
    error: Short | None  # type: ignore[valid-type]
    report: VerificationReport | None
