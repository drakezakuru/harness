"""Локальная конфигурация источников credentials; сеть здесь не выполняется."""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.network import allowed_bridge_url, parse_fetch_url, validate_resolution
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialRow, SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import events
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c18_credentials import (
    BreakerState,
    SourceKind,
    SourceProtocol,
    SourceRead,
    TechnicalHealth,
)
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.types import format_time, int_to_rev, rev_to_int

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")


def _uuid(value: uuid.UUID | str, field: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise _validation_error(field) from None


def _revision(value: str | int, field: str = "expected_revision") -> int:
    try:
        result = rev_to_int(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        raise _validation_error(field) from None
    if isinstance(result, bool) or not isinstance(result, int) or result < 0:
        raise _validation_error(field)
    return result


def _validation_error(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _validate_names(values: list[str], field: str) -> list[str]:
    if not isinstance(values, list) or len(values) > 128:
        raise _validation_error(field)
    result: list[str] = []
    for value in values:
        if not isinstance(value, str) or not _NAME.fullmatch(value):
            raise _validation_error(field)
        try:
            assert_no_secrets(value)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None
        if value not in result:
            result.append(value)
    return result


def _price(value: Decimal | str | int | None, field: str) -> Decimal | None:
    if value is None:
        return None
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise _validation_error(field) from None
    if not amount.is_finite() or amount < 0 or amount >= Decimal("1000000000000"):
        raise _validation_error(field)
    return amount


def _base_url(value: str, kind: str = "provider") -> str:
    if not isinstance(value, str):
        raise _validation_error("base_url")
    if kind == "bridge" and allowed_bridge_url(value):
        return value.strip().rstrip("/")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        raise _validation_error("base_url") from None
    if len(encoded) > 2048:
        raise _validation_error("base_url")
    try:
        target = parse_fetch_url(value)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    parts = urlsplit(value)
    if parts.query or parts.fragment or not target.host or target.scheme != "https":  # ключ провайдера не уходит открытым текстом
        raise _validation_error("base_url")
    try:
        assert_no_secrets({"base_url": value})
        if target.is_ip_literal:
            validate_resolution([target.host])  # частные, петлевые и метаданные-адреса отсекаются сразу, а не только при соединении
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    host = f"[{target.host}]" if target.is_ip_literal and ":" in target.host else target.host
    default_port = 443 if target.scheme == "https" else 80
    netloc = host if target.port == default_port else f"{host}:{target.port}"
    path = parts.path.rstrip("/")
    return urlunsplit((target.scheme, netloc, path, "", ""))


def _source_dto(row: SourceRow) -> SourceRead:
    return SourceRead(
        source_id=str(row.source_id),
        revision=int_to_rev(row.revision),
        credential_id=str(row.credential_id),
        endpoint_policy_id=str(row.endpoint_policy_id),
        protocol=row.protocol,
        model_aliases=list(row.model_aliases),
        capabilities=list(row.capabilities),
        manual_enabled=row.manual_enabled,
        breaker=row.breaker,
        retry_at=format_time(row.retry_at) if row.retry_at is not None else None,
        technical_health=row.health,
    )


async def list_sources(session: AsyncSession, *, limit: int = 200) -> list[SourceRead]:
    rows = await session.scalars(select(SourceRow).order_by(SourceRow.created_at.desc(), SourceRow.source_id).limit(limit))
    return [_source_dto(row) for row in rows]


async def _source(session: AsyncSession, source_id: uuid.UUID) -> SourceRow:
    row = await session.get(SourceRow, source_id)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


async def _credential_for_source(session: AsyncSession, credential_id: uuid.UUID) -> CredentialRow:
    row = await session.get(CredentialRow, credential_id)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row


def _record_source_audit(
    session: AsyncSession, source: SourceRow, credential: CredentialRow, actor_id: str, action: str
) -> None:
    session.add(
        CredentialAuditRow(
            audit_id=uuid.uuid4(),
            credential_id=credential.credential_id,
            source_id=source.source_id,
            actor_id=actor_id,
            context_kind="owner",
            action=action,
            purpose=None,
            outcome="success",
            credential_revision=credential.revision,
            secret_version=credential.secret_version,
            source_revision=source.revision,
            details={},
        )
    )


async def create_source(
    session: AsyncSession,
    *,
    credential_id: uuid.UUID | str,
    kind: SourceKind | str,
    base_url: str,
    endpoint_policy_id: uuid.UUID | str,
    protocol: SourceProtocol | str,
    model_aliases: list[str],
    capabilities: list[str],
    actor_id: str,
    owner_authorized: bool,
    input_price_usd_per_million: Decimal | str | int | None = None,
    output_price_usd_per_million: Decimal | str | int | None = None,
) -> SourceRead:
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    if not actor_id or len(actor_id) > 128:
        raise _validation_error("actor_id")
    try:
        assert_no_secrets(actor_id)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    try:
        credential_uuid = uuid.UUID(str(credential_id))
        policy_uuid = uuid.UUID(str(endpoint_policy_id))
        source_kind = SourceKind(kind)
        source_protocol = SourceProtocol(protocol)
    except (ValueError, TypeError, AttributeError):
        raise _validation_error("source") from None
    endpoint = _base_url(base_url, source_kind.value)
    models = _validate_names(model_aliases, "model_aliases")
    features = _validate_names(capabilities, "capabilities")
    input_price = _price(input_price_usd_per_million, "input_price_usd_per_million")
    output_price = _price(output_price_usd_per_million, "output_price_usd_per_million")
    credential = await _credential_for_source(session, credential_uuid)
    if credential.endpoint_policy_id is not None and credential.endpoint_policy_id != policy_uuid:
        raise _validation_error("endpoint_policy_id")  # ключ выдан под одну политику адреса — источник под другую не создаётся
    source = SourceRow(
        source_id=uuid.uuid4(),
        credential_id=credential_uuid,
        kind=source_kind.value,
        base_url=endpoint,
        endpoint_policy_id=policy_uuid,
        protocol=source_protocol.value,
        model_aliases=models,
        capabilities=features,
        manual_enabled=False,
        health="unverified",
        breaker=BreakerState.closed.value,
        retry_at=None,
        input_price_usd_per_million=input_price,
        output_price_usd_per_million=output_price,
        price_revision=1,
        revision=1,
    )
    session.add(source)
    await session.flush()
    _record_source_audit(session, source, credential, actor_id, "source_created")
    return _source_dto(source)


async def set_source_manual_enabled(
    session: AsyncSession,
    source_id: uuid.UUID | str,
    enabled: bool,
    *,
    expected_revision: str | int,
    actor_id: str,
    owner_authorized: bool,
) -> SourceRead:
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    if not isinstance(enabled, bool) or not actor_id:
        raise _validation_error("manual_enabled")
    target_id = _uuid(source_id, "source_id")
    expected = _revision(expected_revision)
    source = await _source(session, target_id)
    if source.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(source.revision))
    if source.manual_enabled == enabled:
        return _source_dto(source)
    result = await session.execute(
        update(SourceRow)
        .where(SourceRow.source_id == target_id, SourceRow.revision == expected)
        .values(
            manual_enabled=enabled,
            revision=SourceRow.revision + 1,
            consecutive_failures=0,
            updated_at=func.now(),
        )
        .returning(SourceRow.revision)
    )
    if result.scalar_one_or_none() is None:
        current = await session.get(SourceRow, target_id, populate_existing=True)
        if current is None:
            raise SwarmError(ErrorCode.not_found)
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    source = await session.scalar(
        select(SourceRow).where(SourceRow.source_id == target_id).execution_options(populate_existing=True)
    )
    credential = await _credential_for_source(session, source.credential_id)
    _record_source_audit(
        session, source, credential, actor_id, "source_enabled" if enabled else "source_disabled"
    )
    return _source_dto(source)


async def update_source_health(
    session: AsyncSession,
    source_id: uuid.UUID | str,
    availability: str,
    *,
    expected_revision: str | int,
    actor_id: str,
    retry_at: datetime | None = None,
) -> SourceRead:
    try:
        health = (
            TechnicalHealth.unverified
            if availability == "unsupported"
            else TechnicalHealth(availability)
        )
        target_id = _uuid(source_id, "source_id")
        expected = _revision(expected_revision)
    except (ValueError, TypeError, AttributeError):
        raise _validation_error("availability") from None
    if not actor_id or (retry_at is not None and retry_at.tzinfo is None):
        raise _validation_error("actor_id")
    try:
        assert_no_secrets(actor_id)
    except GuardViolation as violation:
        raise error_from_guard(violation) from None
    source = await _source(session, target_id)
    if source.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(source.revision))
    next_breaker = (
        BreakerState.closed.value
        if health == TechnicalHealth.healthy
        else BreakerState.open.value
        if health in {TechnicalHealth.dead, TechnicalHealth.exhausted, TechnicalHealth.transient}
        else BreakerState.closed.value
    )
    result = await session.execute(
        update(SourceRow)
        .where(SourceRow.source_id == target_id, SourceRow.revision == expected)
        .values(
            health=health.value,
            breaker=next_breaker,
            retry_at=retry_at,
            revision=SourceRow.revision + 1,
            consecutive_failures=0,
            updated_at=func.now(),
        )
        .returning(SourceRow.revision)
    )
    if result.scalar_one_or_none() is None:
        current = await session.get(SourceRow, target_id, populate_existing=True)
        if current is None:
            raise SwarmError(ErrorCode.not_found)
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    source = await session.scalar(
        select(SourceRow).where(SourceRow.source_id == target_id).execution_options(populate_existing=True)
    )
    credential = await _credential_for_source(session, source.credential_id)
    _record_source_audit(session, source, credential, actor_id, "source_health_updated")
    return _source_dto(source)


async def update_source_prices(
    session: AsyncSession,
    source_id: uuid.UUID | str,
    *,
    expected_revision: str | int,
    actor_id: str,
    owner_authorized: bool,
    input_price_usd_per_million: Decimal | str | int | None,
    output_price_usd_per_million: Decimal | str | int | None,
) -> SourceRead:
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    if not actor_id:
        raise _validation_error("actor_id")
    target_id = _uuid(source_id, "source_id")
    expected = _revision(expected_revision)
    input_price = _price(input_price_usd_per_million, "input_price_usd_per_million")
    output_price = _price(output_price_usd_per_million, "output_price_usd_per_million")
    source = await _source(session, target_id)
    if source.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(source.revision))
    if any(price is not None and price > 0 for price in (input_price, output_price)) and await session.scalar(
        select(func.count()).select_from(SourceModelRow).where(SourceModelRow.source_id == target_id, SourceModelRow.free_confirmed.is_(True))
    ):
        raise _validation_error("input_price_usd_per_million")  # у источника есть модель, подтверждённая бесплатной: положительный тариф ей противоречит
    result = await session.execute(
        update(SourceRow)
        .where(SourceRow.source_id == target_id, SourceRow.revision == expected)
        .values(
            input_price_usd_per_million=input_price,
            output_price_usd_per_million=output_price,
            price_revision=SourceRow.price_revision + 1,
            revision=SourceRow.revision + 1,
            consecutive_failures=0,
            updated_at=func.now(),
        )
        .returning(SourceRow.revision)
    )
    if result.scalar_one_or_none() is None:
        current = await session.get(SourceRow, target_id, populate_existing=True)
        if current is None:
            raise SwarmError(ErrorCode.not_found)
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    source = await session.scalar(
        select(SourceRow).where(SourceRow.source_id == target_id).execution_options(populate_existing=True)
    )
    credential = await _credential_for_source(session, source.credential_id)
    _record_source_audit(session, source, credential, actor_id, "source_prices_updated")
    return _source_dto(source)


# ---- выключатель источника по исходам вызовов шлюза (GW-02) ------------------------------------------------------


class CallOutcome(StrEnum):
    success = "success"  # ответ получен: источник работает
    reachable = "reachable"  # источник жив, но отказал по существу запроса (400/404/413/422): здоровье не меняется
    rate_limited = "rate_limited"  # 429 → breaker open до retry_at
    quota_exhausted = "quota_exhausted"  # квота ключа исчерпана → breaker open до reset_at; ключ жив, здоровье не меняется
    auth_failed = "auth_failed"  # 401 → ключ мёртв (health dead)
    transient = "transient"  # 5xx, таймаут, обрыв → breaker open на короткий cooldown


TRANSIENT_COOLDOWN = timedelta(seconds=30)
TRANSIENT_MAX_COOLDOWN = timedelta(seconds=600)
TRANSIENT_FAILURE_THRESHOLD = 3  # подряд сбоев (5xx, таймаут, обрыв) в `closed` до открытия breaker; сбой пробы открывает сразу


def transient_backoff(failures: int, source_id: uuid.UUID) -> timedelta:
    """Capped exponential backoff + deterministic per-source jitter.

    Провайдерский `Retry-After` имеет приоритет и сюда не входит. Jitter нужен,
    чтобы очередь агентов не ударяла в один источник одновременно; он детерминирован
    по UUID, поэтому повторные тесты/рестарт не меняют расписание неожиданно.
    """
    if failures < 1:
        raise ValueError("failures")
    base_seconds = 30 * (2 ** min(failures - 1, 5))
    jitter = 0.85 + (source_id.int % 31) / 100
    return timedelta(seconds=min(TRANSIENT_MAX_COOLDOWN.total_seconds(), base_seconds * jitter))
HALF_OPEN_LEASE = timedelta(minutes=2)  # пробу держит один запрос; не вернулся — lease истекает, пробуют снова
GATEWAY_ACTOR = "gateway"


def probe_ready():
    """Условие «источник можно пробовать»: cooldown вышел (`open` и `retry_at` в прошлом) или lease пробы истёк."""
    return or_(
        and_(SourceRow.breaker == BreakerState.open.value, SourceRow.retry_at.is_not(None), SourceRow.retry_at <= func.now()),
        and_(SourceRow.breaker == BreakerState.half_open.value, SourceRow.updated_at < func.now() - HALF_OPEN_LEASE),
    )


async def claim_half_open(session: AsyncSession, source_id: uuid.UUID | str) -> bool:
    """Одна CAS-проба: победитель переводит источник в `half_open` и пропускает один обычный запрос; остальные — нет."""
    claimed = await session.scalar(
        update(SourceRow)
        .where(SourceRow.source_id == _uuid(source_id, "source_id"), probe_ready())
        .values(breaker=BreakerState.half_open.value, updated_at=func.now())
        .returning(SourceRow.source_id)
    )
    return claimed is not None


async def record_call_outcome(
    session: AsyncSession,
    source_id: uuid.UUID | str,
    outcome: CallOutcome,
    *,
    retry_after: timedelta | None = None,
) -> bool:
    """Исход вызова обновляет breaker/health источника. Ручное решение владельца (`manual_enabled`) не трогается.

    `revision` не растёт: это рабочее состояние, а не конфигурация; иначе каждый сбой отзывал бы допуск параллельных запросов
    с закреплённой ревизией источника. Возвращает `True`, если состояние изменилось (в аудит пишется только переход)."""
    target = _uuid(source_id, "source_id")
    source = await session.scalar(
        select(SourceRow).where(SourceRow.source_id == target).with_for_update().execution_options(populate_existing=True)
    )
    if source is None:
        raise SwarmError(ErrorCode.not_found)
    was_dead = source.health == TechnicalHealth.dead.value  # до update: ORM синхронизирует объект с новыми значениями
    values: dict[str, object] = {}
    if outcome in (CallOutcome.success, CallOutcome.reachable):
        if source.breaker != BreakerState.closed.value:
            values.update(breaker=BreakerState.closed.value, retry_at=None)
        if source.consecutive_failures:
            values["consecutive_failures"] = 0
        if outcome is CallOutcome.success and source.health == TechnicalHealth.transient.value:
            values["health"] = TechnicalHealth.healthy.value
    elif outcome is CallOutcome.rate_limited:
        delay = retry_after if retry_after is not None else TRANSIENT_COOLDOWN
        values.update(breaker=BreakerState.open.value, retry_at=func.now() + delay)
    elif outcome is CallOutcome.quota_exhausted:
        # квота — не сетевой сбой и не мёртвый ключ: здоровье не меняем, но источник закрыт
        # до reset_at; reset не назван — экспоненциальный бэкофф с потолком по числу подряд квот-отказов
        failures = source.consecutive_failures + 1
        values["consecutive_failures"] = failures
        delay = retry_after if retry_after is not None else transient_backoff(failures, target)
        values.update(breaker=BreakerState.open.value, retry_at=func.now() + delay)
    elif outcome is CallOutcome.transient:
        failures = source.consecutive_failures + 1
        values["consecutive_failures"] = failures
        if source.breaker != BreakerState.closed.value or failures >= TRANSIENT_FAILURE_THRESHOLD:
            values.update(breaker=BreakerState.open.value, retry_at=func.now() + transient_backoff(failures, target))
    elif outcome is CallOutcome.auth_failed:
        values.update(health=TechnicalHealth.dead.value, breaker=BreakerState.open.value, retry_at=None)
    if not values:
        return False
    transition = values.keys() != {"consecutive_failures"}
    await session.execute(
        update(SourceRow).where(SourceRow.source_id == target).values(updated_at=func.now(), **values)
    )
    if not transition:
        return False  # счётчик сбоев растёт без аудита: в журнал идёт только смена breaker/health
    credential = await _credential_for_source(session, source.credential_id)
    _record_source_audit(session, source, credential, GATEWAY_ACTOR, f"source_call_{outcome.value}")
    if values.get("health") == TechnicalHealth.dead.value and not was_dead:
        # ключ перестал приниматься: владелец узнаёт сразу (одно уведомление на переход), а не при следующем провале задачи
        await events.emit(
            session,
            events.DomainEvent(
                event_type=EventType.credential_changed.value, entity_type=EntityType.credential.value,
                entity_id=credential.credential_id, entity_revision=credential.revision, correlation_id=uuid.uuid4(),
                payload={"invalidate": True, "reason": "changed"}, consumers=("telegram",),
            ),
        )
    return True
