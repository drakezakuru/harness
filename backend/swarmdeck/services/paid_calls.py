"""Платный вызов от допуска до расчёта (→ B29, B30): единый порядок блокировок и правил.

    admit ─commit→ dispatch ─commit→ внешний вызов ВНЕ транзакции ─→ settle_success | settle_unknown | abandon_unsent
                                                                        позднее: reconcile_unknown

Каждый шаг идёт в транзакции вызывающего (commit — за ним) и берёт блокировки в порядке Wire C0:
бюджетные scopes → операция → попытка → резерв. Сеть под блокировкой не вызывается. Резерв освобождается только
при доказанной неотправке; неизвестный исход держит ПОЛНУЮ границу до сверки.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.usage import UsageEventRow
from swarmdeck.services import budget, operations
from swarmdeck.services import usage as usage_service
from swarmdeck.wire.c06_budget import BudgetScope, Reservation
from swarmdeck.wire.c07_usage import UsageDraft, UsageEvent, UsageKind
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState, Sent
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, utc_now

log = logging.getLogger("swarmdeck.paid_calls")
ORPHAN_AFTER = timedelta(minutes=30)  # дольше любого честного вызова: чтение ответа до 120 с, остановка потока до 60 с
ORPHAN_LIMITATION = "orphaned_dispatch"
_DEFAULT_SCOPES: tuple[BudgetScope | str, ...] = (BudgetScope.paid_global,)


@dataclass(frozen=True)
class Admission:
    operation: ExternalOperation
    attempt: OperationAttempt
    reservation: Reservation | None
    created: bool  # False — повтор того же logical_action_key: новый допуск не выдавался


@dataclass(frozen=True)
class Settlement:
    operation: ExternalOperation
    attempt: OperationAttempt
    event: UsageEvent
    changed: bool


def usage_draft(
    *,
    operation_id: uuid.UUID,
    service: str,
    outcome: str | None,
    sent: str,
    paid: bool | None = True,
    cost_usd: str | None = None,
    cost_basis: str | None = None,
    model: str | None = None,
    kind: str = "llm_request",
    purpose: str = "task",
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    task_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    source_id: uuid.UUID | None = None,
    credential_id: uuid.UUID | None = None,
    source_revision: int | None = None,
    price_revision: int | None = None,
    occurred_at: datetime | None = None,
    limitations: Iterable[str] = (),
    account_ref: str | None = None,
    reported_model: str | None = None,
    transport_protocol: str | None = None,
) -> UsageDraft:
    """Полный абсолютный снимок учёта попытки; неизвестное остаётся null, а не 0."""
    when = occurred_at or utc_now()
    known = cost_usd is not None
    return UsageDraft(
        operation_id=str(operation_id),
        task_id=None if task_id is None else str(task_id),
        run_id=None if run_id is None else str(run_id),
        credential_id=None if credential_id is None else str(credential_id),
        source_id=None if source_id is None else str(source_id),
        service=service,
        account_ref=account_ref,
        model=model,
        agent_role=None,
        purpose=purpose,
        kind=kind,
        paid=paid,
        outcome=outcome,
        sent=sent,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cache_read_tokens=None,
        cache_write_tokens=None,
        credits=None,
        cost_usd=cost_usd,
        cost_basis=cost_basis or ("provider_reported" if known else "unknown"),
        occurred_at=format_time(when),
        incurred_at=format_time(when) if known else None,
        source_revision=None if source_revision is None else str(source_revision),
        price_revision=None if price_revision is None else str(price_revision),
        meta={
            "limitations": list(limitations),
            "reported_model": reported_model,
            "reported_model_trust": "provider_reported" if reported_model else None,
            "transport_protocol": transport_protocol,
        },
    )


def _coerce(draft: UsageDraft | Mapping[str, Any]) -> UsageDraft:
    return draft if isinstance(draft, UsageDraft) else UsageDraft.model_validate(draft)


def _require_consistent(draft: UsageDraft, *, outcomes: tuple[str, ...], sent: str) -> UsageDraft:
    """Итог учёта обязан совпадать с исходом операции: иначе ledger и журнал расходятся."""
    if (draft.outcome.value if draft.outcome is not None else None) not in outcomes or draft.sent.value != sent:
        raise SwarmError(ErrorCode.validation_error)
    return draft


async def admit(
    session: AsyncSession,
    *,
    kind: OperationKind,
    logical_action_key: str,
    arguments_hash: str,
    upper_bound_usd: Decimal | str | None,
    source_revision: int | None,
    price_revision: int | None,
    task_id: uuid.UUID | None = None,
    workflow_scope: str | None = None,
    origin_run_id: uuid.UUID | None = None,
    safety: OperationSafety = OperationSafety.read_only,
    scopes: Iterable[BudgetScope | str] = _DEFAULT_SCOPES,
    paid: bool = True,
    price_known: bool = True,
    free_confirmed: bool = False,
    remote_idempotency_key: str | None = None,
) -> Admission:
    """Допуск: намерение + резерв ДО отправки, одной транзакцией (в ней же проверка паузы системы).

    Неизвестная цена, исчерпанный лимит, пауза или блокировка по аномалии — ошибка без единой строки:
    транзакция вызывающего откатывается целиком.
    """
    await operations._share_system(session)
    prepared = await operations.prepare(
        session,
        kind=kind,
        safety=safety,
        logical_action_key=logical_action_key,
        arguments_hash=arguments_hash,
        task_id=task_id,
        workflow_scope=workflow_scope,
        origin_run_id=origin_run_id,
        source_revision=source_revision,
        remote_idempotency_key=remote_idempotency_key,
    )
    if not prepared.created and prepared.attempt.state != "prepared":
        return Admission(prepared.operation, prepared.attempt, None, False)  # допуск уже пройден раньше
    reservation = await budget.reserve_budget(
        session,
        prepared.attempt.attempt_id,
        upper_bound_usd=upper_bound_usd,
        source_revision=source_revision,
        price_revision=price_revision,
        scopes=scopes,
        paid=paid,
        price_known=price_known,
        free_confirmed=free_confirmed,
    )
    await session.refresh(prepared.attempt)
    return Admission(prepared.operation, prepared.attempt, reservation, prepared.created)


async def admit_retry(
    session: AsyncSession,
    operation_id: uuid.UUID,
    *,
    expected_revision: int,
    upper_bound_usd: Decimal | str | None,
    source_revision: int | None,
    price_revision: int | None,
    scopes: Iterable[BudgetScope | str] = _DEFAULT_SCOPES,
    paid: bool = True,
    price_known: bool = True,
    free_confirmed: bool = False,
    provider_window_ok: bool = False,
) -> Admission:
    """Новая попытка той же операции получает собственный резерв; слепой повтор неизвестного исхода запрещён."""
    prepared = await operations.retry(
        session,
        operation_id,
        expected_revision=expected_revision,
        provider_window_ok=provider_window_ok,
    )
    reservation = await budget.reserve_budget(
        session,
        prepared.attempt.attempt_id,
        upper_bound_usd=upper_bound_usd,
        source_revision=source_revision,
        price_revision=price_revision,
        scopes=scopes,
        paid=paid,
        price_known=price_known,
        free_confirmed=free_confirmed,
    )
    await session.refresh(prepared.attempt)
    return Admission(prepared.operation, prepared.attempt, reservation, True)


async def dispatch(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    expected_revision: int,
    paid: bool = True,
    price_known: bool = True,
    free_confirmed: bool = False,
    authority_check: operations.AuthorityCheck | None = None,
) -> operations.Prepared:
    """prepared → dispatched вместе с резервом held → dispatched. После commit эффект разрешён."""
    return await operations.dispatch(
        session,
        attempt_id,
        expected_revision=expected_revision,
        paid=paid,
        price_known=price_known,
        free_confirmed=free_confirmed,
        authority_check=authority_check,
    )


async def settle_success(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    usage: UsageDraft | Mapping[str, Any],
    event_key: str,
    evidence_id: uuid.UUID | None = None,
    result_artifact_id: uuid.UUID | None = None,
    provider_request_ref: str | None = None,
    at: datetime | None = None,
) -> Settlement:
    """Успех: операция succeeded + attempt_final + расчёт резерва одной транзакцией. Повтор идемпотентен."""
    draft = _require_consistent(_coerce(usage), outcomes=("success",), sent=Sent.yes.value)
    finalized = await operations.finalize_success(
        session,
        attempt_id,
        evidence_id=evidence_id,
        result_artifact_id=result_artifact_id,
        provider_request_ref=provider_request_ref,
    )
    event = await usage_service.record_attempt_final(session, attempt_id, event_key=event_key, usage=draft, at=at)
    return Settlement(finalized.operation, finalized.attempt, event, finalized.changed)


async def settle_unknown(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    reason: str,
    usage: UsageDraft | Mapping[str, Any],
    event_key: str,
    at: datetime | None = None,
) -> Settlement:
    """Таймаут/обрыв после dispatch: исход неизвестен, резерв → uncertain с ПОЛНОЙ границей (не 0, не по таймеру)."""
    draft = _require_consistent(_coerce(usage), outcomes=("unknown", "cancelled", "error"), sent=Sent.unknown.value)
    finalized = await operations.mark_unknown(session, attempt_id, reason=reason)
    event = await usage_service.record_attempt_final(session, attempt_id, event_key=event_key, usage=draft, at=at)
    return Settlement(finalized.operation, finalized.attempt, event, finalized.changed)


async def settle_error(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    evidence_id: uuid.UUID,
    usage: UsageDraft | Mapping[str, Any],
    event_key: str,
    at: datetime | None = None,
) -> Settlement:
    """Провайдер ответил ошибкой ПОСЛЕ отправки: операция failed (с evidence), но деньги неизвестны —
    стоимость null, резерв uncertain с полной границей до сверки (failed ≠ бесплатно)."""
    draft = _require_consistent(_coerce(usage), outcomes=("error",), sent=Sent.yes.value)
    free_zero = draft.paid is False and draft.cost_basis.value == "free_confirmed" and draft.cost_usd is not None and Decimal(str(draft.cost_usd)) == 0
    if draft.cost_usd is not None and not free_zero:  # «ошибка ≠ бесплатно» — только для платных; подтверждённо бесплатный вызов стоит 0
        raise SwarmError(ErrorCode.validation_error)
    finalized = await operations.finalize_failure(
        session, attempt_id, evidence_id=evidence_id, sent=Sent.yes
    )
    event = await usage_service.record_attempt_final(session, attempt_id, event_key=event_key, usage=draft, at=at)
    return Settlement(finalized.operation, finalized.attempt, event, finalized.changed)


async def abandon_unsent(
    session: AsyncSession,
    attempt_id: uuid.UUID,
    *,
    evidence_id: uuid.UUID,
    usage: UsageDraft | Mapping[str, Any],
    event_key: str,
    at: datetime | None = None,
) -> Settlement:
    """Отказ ДО отправки с доказательством: операция failed, резерв released. Без доказательства — ошибка."""
    draft = _require_consistent(_coerce(usage), outcomes=("error", "cancelled"), sent=Sent.no.value)
    finalized = await operations.finalize_failure(
        session, attempt_id, evidence_id=evidence_id, sent=Sent.no
    )
    event = await usage_service.record_attempt_final(session, attempt_id, event_key=event_key, usage=draft, at=at)
    return Settlement(finalized.operation, finalized.attempt, event, finalized.changed)


async def reconcile_unknown(
    session: AsyncSession,
    operation_id: uuid.UUID,
    *,
    outcome: OperationState,
    evidence_id: uuid.UUID,
    usage: UsageDraft | Mapping[str, Any],
    event_key: str,
    invalidation_evidence_id: uuid.UUID | None = None,
    at: datetime | None = None,
) -> Settlement:
    """Сверка неизвестного исхода по доказательству + абсолютная поправка учёта (резерв uncertain → settled).

    Известная часть стоимости фиксируется полностью; неизвестная остаётся null и держит границу.
    """
    draft = _coerce(usage)
    finalized = await operations.reconcile(
        session, operation_id, outcome=outcome, evidence_id=evidence_id
    )
    event = await usage_service.record_adjustment(
        session,
        finalized.attempt.attempt_id,
        event_key=event_key,
        usage=draft,
        invalidation_evidence_id=invalidation_evidence_id,
        at=at,
    )
    return Settlement(finalized.operation, finalized.attempt, event, finalized.changed)


async def recover_orphaned_dispatches(
    sessionmaker: async_sessionmaker[AsyncSession], *, older_than: timedelta = ORPHAN_AFTER,
    limit: int = 50, non_llm_after: timedelta | None = None,
) -> list[uuid.UUID]:
    """Платные вызовы, у которых резерв так и остался `dispatched` без итога: процесс упал посреди вызова или базу
    восстановили из копии (там такие попытки уже `unknown`, а резерв и итоговая запись — нет). Без этого резерв держал бы границу
    бессрочно, не показывался владельцу (в обзоре только `uncertain`) и не давал снять блокировку.

    Каждый такой вызов получает итог «исход неизвестен» (стоимость неизвестна, резерв → `uncertain` с полной границей), и владелец
    сверяет его обычным путём. Старше `older_than` — чтобы не тронуть живой вызов другого процесса. Возвращает id попыток."""
    async with transaction(sessionmaker) as session:
        attempt_ids = list(
            (
                await session.scalars(
                    select(OperationAttempt.attempt_id)
                    .join(BudgetReservation, BudgetReservation.attempt_id == OperationAttempt.attempt_id)
                    .join(ExternalOperation, ExternalOperation.operation_id == OperationAttempt.operation_id)
                    .where(
                        # LLM закрываем через 30 минут. Остальные виды — только
                        # через отдельный, гораздо более длинный long-stop порог.
                        (and_(ExternalOperation.kind == OperationKind.llm.value,
                              OperationAttempt.started_at < func.now() - older_than)
                         if non_llm_after is None else
                         or_(and_(ExternalOperation.kind == OperationKind.llm.value,
                                  OperationAttempt.started_at < func.now() - older_than),
                             and_(ExternalOperation.kind != OperationKind.llm.value,
                                  OperationAttempt.started_at < func.now() - non_llm_after))),
                        BudgetReservation.state == "dispatched",
                        ~exists().where(
                            UsageEventRow.attempt_id == OperationAttempt.attempt_id, UsageEventRow.entry_kind == "attempt_final"
                        ),
                    )
                    .order_by(OperationAttempt.started_at)
                    .limit(limit)
                )
            ).all()
        )
    recovered: list[uuid.UUID] = []
    for attempt_id in attempt_ids:
        try:
            async with transaction(sessionmaker) as session:
                attempt = await session.get(OperationAttempt, attempt_id)
                operation = None if attempt is None else await session.get(ExternalOperation, attempt.operation_id)
                if attempt is None or operation is None:
                    continue
                usage_kind = (
                    UsageKind.llm_request.value if operation.kind == OperationKind.llm.value else
                    UsageKind.registration.value if operation.kind == OperationKind.registration.value else
                    UsageKind.other.value
                )
                draft = usage_draft(
                    operation_id=operation.operation_id,
                    service="gateway" if operation.kind == OperationKind.llm.value else operation.kind,
                    kind=usage_kind, outcome="unknown", sent="unknown", paid=True,
                    task_id=operation.task_id, run_id=attempt.run_id, source_id=attempt.source_id,
                    source_revision=attempt.source_revision, price_revision=attempt.price_revision,
                    occurred_at=attempt.started_at, limitations=(ORPHAN_LIMITATION,),
                )
                await settle_unknown(
                    session, attempt_id, reason="процесс остановился до ответа источника", usage=draft, event_key=f"final:{attempt_id}"
                )
            recovered.append(attempt_id)
        except SwarmError as exc:  # итог успели записать иначе (живой вызов дошёл до конца): так и остаётся
            log.info("осиротевший вызов %s пропущен: %s", attempt_id, exc.code.value)
    return recovered
