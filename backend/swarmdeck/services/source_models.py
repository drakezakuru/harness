"""Настройка моделей источника (пределы выхода, платность, подтверждённая бесплатность); сеть здесь не выполняется.

Любое изменение поднимает ревизию источника и ревизию цены: верхняя оценка резерва зависит от этих полей, а
уже допущенные вызовы остаются привязанными к ревизиям, при которых прошли допуск.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.credentials import SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.services import sources
from swarmdeck.wire.c18_credentials import SourceRead
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import int_to_rev

_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_MAX_TOKENS = 2_000_000


def _positive_int(value: object, field: str, *, limit: int = _MAX_TOKENS) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= limit:
        raise sources._validation_error(field)
    return value


def _fee(value: Decimal | str | int) -> Decimal:
    try:
        fee = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise sources._validation_error("fixed_fee_usd") from None
    if not fee.is_finite() or fee < 0 or fee > Decimal("1000000"):
        raise sources._validation_error("fixed_fee_usd")
    return fee


async def set_source_model(
    session: AsyncSession,
    source_id: uuid.UUID | str,
    *,
    expected_revision: str | int,
    alias: str,
    upstream_model: str,
    max_output_cap: int,
    default_max_output: int,
    actor_id: str,
    owner_authorized: bool,
    enforces_max_tokens: bool = True,
    paid: bool = True,
    free_confirmed: bool = False,
    fixed_fee_usd: Decimal | str | int = 0,
    context_limit: int | None = None,
    enabled: bool = True,
) -> SourceRead:
    """Создаёт или меняет модель источника. «Бесплатно» подтверждает только владелец и только для неплатной модели."""
    if not owner_authorized:
        raise SwarmError(ErrorCode.forbidden)
    if not actor_id or len(actor_id) > 128:
        raise sources._validation_error("actor_id")
    if not isinstance(alias, str) or not _ALIAS.fullmatch(alias):
        raise sources._validation_error("alias")
    if not isinstance(upstream_model, str) or not 1 <= len(upstream_model) <= 200 or upstream_model != upstream_model.strip():
        raise sources._validation_error("upstream_model")
    cap = _positive_int(max_output_cap, "max_output_cap")
    default = _positive_int(default_max_output, "default_max_output")
    if default > cap:
        raise sources._validation_error("default_max_output")
    for flag, field in ((enforces_max_tokens, "enforces_max_tokens"), (paid, "paid"), (free_confirmed, "free_confirmed"), (enabled, "enabled")):
        if not isinstance(flag, bool):
            raise sources._validation_error(field)
    if paid and free_confirmed:
        raise sources._validation_error("free_confirmed")
    window = None if context_limit is None else _positive_int(context_limit, "context_limit", limit=100_000_000)
    fee = _fee(fixed_fee_usd)

    target = sources._uuid(source_id, "source_id")
    expected = sources._revision(expected_revision)
    source = await session.get(SourceRow, target, with_for_update=True, populate_existing=True)
    if source is None:
        raise SwarmError(ErrorCode.not_found)
    if source.revision != expected:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(source.revision))
    if alias not in source.model_aliases:
        raise sources._validation_error("alias")
    if free_confirmed and any(
        value is not None and value > 0 for value in (source.input_price_usd_per_million, source.output_price_usd_per_million, fee)
    ):
        # «бесплатно» без резерва и с нулевой записью стоимости при положительном тарифе — это расход мимо бюджета
        raise sources._validation_error("free_confirmed")

    row = await session.get(SourceModelRow, (target, alias), with_for_update=True)
    values = {
        "upstream_model": upstream_model,
        "max_output_cap": cap,
        "default_max_output": default,
        "enforces_max_tokens": enforces_max_tokens,
        "paid": paid,
        "free_confirmed": free_confirmed,
        "fixed_fee_usd": fee,
        "context_limit": window,
        "enabled": enabled,
    }
    if row is None:
        session.add(SourceModelRow(source_id=target, alias=alias, **values))
    else:
        for name, value in values.items():
            setattr(row, name, value)
        row.updated_at = func.now()
    await session.flush()

    await session.execute(
        update(SourceRow)
        .where(SourceRow.source_id == target, SourceRow.revision == expected)
        .values(revision=SourceRow.revision + 1, consecutive_failures=0, price_revision=SourceRow.price_revision + 1, updated_at=func.now())
    )
    source = await session.scalar(
        select(SourceRow).where(SourceRow.source_id == target).execution_options(populate_existing=True)
    )
    credential = await sources._credential_for_source(session, source.credential_id)
    sources._record_source_audit(session, source, credential, actor_id, "source_model_set")
    return sources._source_dto(source)
