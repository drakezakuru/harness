"""Верхняя оценка и фактическая стоимость запроса (Decimal; резерв округляется вверх до 12 знаков)."""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from swarmdeck.gateway.models import ModelSpec

_MILLION = Decimal(1_000_000)
_QUANT = Decimal(1).scaleb(-12)


def _up(value: Decimal) -> Decimal:
    return value.quantize(_QUANT, rounding=ROUND_CEILING)


def upper_bound_usd(spec: ModelSpec, *, input_bytes: int, max_output_tokens: int) -> Decimal | None:
    """Доказуемая верхняя оценка или None.

    Токенов не больше, чем байт тела (токен ≥ 1 байта), поэтому вход оценивается числом байт; выход — заданным
    `max_tokens`, который источник обязан соблюдать. Неизвестная цена или несоблюдаемый предел → оценки нет.
    """
    if (
        spec.input_usd_per_mtok is None
        or spec.output_usd_per_mtok is None
        or not spec.enforces_max_tokens
        or max_output_tokens < 0
        or input_bytes < 0
    ):
        return None
    cost = (
        Decimal(input_bytes) * spec.input_usd_per_mtok / _MILLION
        + Decimal(max_output_tokens) * spec.output_usd_per_mtok / _MILLION
        + spec.fixed_fee_usd
    )
    return _up(cost)


def actual_cost_usd(spec: ModelSpec, tokens_in: int | None, tokens_out: int | None) -> Decimal | None:
    """Стоимость по тарифу из usage провайдера; нет usage или цены — None (не 0)."""
    if (
        tokens_in is None
        or tokens_out is None
        or spec.input_usd_per_mtok is None
        or spec.output_usd_per_mtok is None
    ):
        return None
    cost = (
        Decimal(tokens_in) * spec.input_usd_per_mtok / _MILLION
        + Decimal(tokens_out) * spec.output_usd_per_mtok / _MILLION
        + spec.fixed_fee_usd
    )
    return _up(cost)
