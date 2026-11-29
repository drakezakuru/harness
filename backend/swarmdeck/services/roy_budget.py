"""Бюджет роя: цена вызова, проверка до запуска и расчёт по логам.

Источники стоимости (решение владельца 2026-10-19, вопрос 20):
- логи opencode (`agent.log`) и счётчики моста — токены и, если провайдер их дал,
  готовые `cost_usd`;
- базовая таблица цен OpenRouter — USD за 1M входных/выходных токенов;
- цена владельца из JSON-файла `SWARMDECK_ROY_PRICES_FILE` или таблицы
  `roy_model_prices` (перекрывает базовую).

Правило B29: если цены модели нет ни в одном источнике, `cost_usd` остаётся
`None`, а агрегат считает такой вызов в `unknown_calls`. Ноль не подставляется.

Транзакциями управляет вызывающий код, как и в `roy_economy`.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import roy_economy as economy
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

MILLION = Decimal(1_000_000)

#: Доля цены input, которую провайдер берёт за токены из кеша промпта.
#: Значение — допущение (у разных провайдеров 0.1–0.5); переопределяется
#: переменной `SWARMDECK_CACHE_READ_FACTOR`, чтобы не пересобирать код.
CACHE_READ_FACTOR = Decimal(os.environ.get("SWARMDECK_CACHE_READ_FACTOR", "0.1"))
MONEY_QUANT = Decimal("1e-12")
MAX_MODEL_CHARS = economy.MAX_MODEL_CHARS


@dataclass(frozen=True)
class ModelPrice:
    """Цена модели в USD за 1M токенов."""

    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal


#: Базовая таблица OpenRouter (USD / 1M токенов). Значения — публичные базовые
#: тарифы OpenRouter; точную цену владельца можно задать в `roy_model_prices`
#: или в JSON-файле из `SWARMDECK_ROY_PRICES_FILE`.
OPENROUTER_BASE_PRICES: dict[str, ModelPrice] = {
    "openai/gpt-4o": ModelPrice(Decimal("2.50"), Decimal("10.00")),
    "openai/gpt-4o-mini": ModelPrice(Decimal("0.15"), Decimal("0.60")),
    "openai/gpt-4.1": ModelPrice(Decimal("2.00"), Decimal("8.00")),
    "openai/gpt-4.1-mini": ModelPrice(Decimal("0.40"), Decimal("1.60")),
    "openai/gpt-4.1-nano": ModelPrice(Decimal("0.10"), Decimal("0.40")),
    "openai/o3-mini": ModelPrice(Decimal("1.10"), Decimal("4.40")),
    "anthropic/claude-sonnet-4": ModelPrice(Decimal("3.00"), Decimal("15.00")),
    "anthropic/claude-3.5-sonnet": ModelPrice(Decimal("3.00"), Decimal("15.00")),
    "anthropic/claude-3.5-haiku": ModelPrice(Decimal("0.80"), Decimal("4.00")),
    "google/gemini-2.0-flash-001": ModelPrice(Decimal("0.10"), Decimal("0.40")),
    "google/gemini-2.5-flash": ModelPrice(Decimal("0.30"), Decimal("2.50")),
    "google/gemini-2.5-pro": ModelPrice(Decimal("1.25"), Decimal("10.00")),
    "deepseek/deepseek-chat": ModelPrice(Decimal("0.27"), Decimal("1.10")),
    "deepseek/deepseek-r1": ModelPrice(Decimal("0.55"), Decimal("2.19")),
    "moonshotai/kimi-k2": ModelPrice(Decimal("0.60"), Decimal("2.50")),
    "qwen/qwen-2.5-72b-instruct": ModelPrice(Decimal("0.35"), Decimal("0.40")),
    "meta-llama/llama-3.3-70b-instruct": ModelPrice(Decimal("0.12"), Decimal("0.30")),
    "x-ai/grok-2-1212": ModelPrice(Decimal("2.00"), Decimal("10.00")),
    "mistralai/mistral-large": ModelPrice(Decimal("2.00"), Decimal("6.00")),
    "cohere/command-r-plus": ModelPrice(Decimal("2.50"), Decimal("10.00")),
}

PRICES_FILE_ENV = "SWARMDECK_ROY_PRICES_FILE"


def _invalid(field_name: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field_name, code="invalid")])


def _decimal(value: Any, *, field_name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise _invalid(field_name)
    if isinstance(value, float):
        value = str(value)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise _invalid(field_name) from exc
    if not number.is_finite() or number < 0:
        raise _invalid(field_name)
    return number.quantize(MONEY_QUANT, rounding=ROUND_CEILING)


def _price_from_mapping(value: Mapping[str, Any]) -> ModelPrice | None:
    raw_input = value.get("input_usd_per_mtok", value.get("input"))
    raw_output = value.get("output_usd_per_mtok", value.get("output"))
    if raw_input is None or raw_output is None:
        return None
    try:
        return ModelPrice(_decimal(raw_input, field_name="input"), _decimal(raw_output, field_name="output"))
    except SwarmError:
        return None


def normalize_model(model: str | None) -> str | None:
    if not isinstance(model, str):
        return None
    cleaned = " ".join(model.split())[:MAX_MODEL_CHARS].strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("openrouter/"):
        cleaned = cleaned[len("openrouter/") :]
    return cleaned


MODELS_FILE_ENV = "ROY_MODELS_FILE"
MODELS_FILE = "/etc/swarmdeck/models.json"


def load_registry_prices(path: str | os.PathLike[str] | None = None) -> dict[str, ModelPrice]:
    """Цены из реестра моделей (`roy-models`): по алиасу, по `провайдер/алиас` и по id апстрима.

    Ledger видит модель то в виде `zb/sonnet-5.5`, то как `openrouter/anthropic/claude-sonnet-5.5`
    из ответа моста — оба ключа ведут к одной цене. Нет файла или он битый — пусто.
    """
    configured = path if path is not None else (os.environ.get(MODELS_FILE_ENV, "").strip() or MODELS_FILE)
    try:
        payload = json.loads(Path(configured).read_text(encoding="utf-8"))
        providers = payload["providers"].items()
    except (OSError, ValueError, KeyError, AttributeError):
        return {}
    prices: dict[str, ModelPrice] = {}
    for provider_id, provider in providers:
        for alias, meta in (provider.get("models") or {}).items() if isinstance(provider, Mapping) else ():
            raw = meta.get("price") if isinstance(meta, Mapping) else None
            if not isinstance(raw, list) or len(raw) != 2:
                continue
            price = _price_from_mapping({"input": raw[0], "output": raw[1]})
            if price is None:
                continue
            for name in (alias, f"{provider_id}/{alias}", meta.get("id")):
                key = normalize_model(name if isinstance(name, str) else None)
                if key is not None:
                    prices[key] = price
    return prices


def load_price_overrides(path: str | os.PathLike[str] | None = None) -> dict[str, ModelPrice]:
    """Цены владельца: реестр моделей, поверх него JSON из `SWARMDECK_ROY_PRICES_FILE`.

    Битые/неполные записи пропускаются, не роняя учёт.
    """
    if path is None:
        return {**load_registry_prices(), **load_price_overrides_file(os.environ.get(PRICES_FILE_ENV, ""))}
    return load_price_overrides_file(path)


def load_price_overrides_file(path: str | os.PathLike[str]) -> dict[str, ModelPrice]:
    configured = path
    if not configured:
        return {}
    try:
        payload = json.loads(Path(configured).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    prices: dict[str, ModelPrice] = {}
    for model, value in payload.items():
        key = normalize_model(model if isinstance(model, str) else None)
        if key is None or not isinstance(value, Mapping):
            continue
        price = _price_from_mapping(value)
        if price is not None:
            prices[key] = price
    return prices


def _model_keys(model: str | None) -> tuple[str, ...]:
    """Ключи для поиска цены: имя как есть и без префикса провайдера.

    Базовая таблица хранит `openai/gpt-4o`, а цены владельца заводятся по имени
    модели (`deepseek-v4.1-flash-1017`). Узел присылает `ds/deepseek-v4.1-flash-1017`.
    Без второго ключа цена не находилась и ledger писал пустую стоимость
    (живой прогон 2026-10-20).
    """
    key = normalize_model(model)
    if key is None:
        return ()
    keys = [key]
    if "/" in key:
        _, _, tail = key.partition("/")
        if tail and tail != key:
            keys.append(tail)
    return tuple(keys)


def resolve_price(model: str | None, overrides: Mapping[str, ModelPrice] | None = None) -> ModelPrice | None:
    for key in _model_keys(model):
        if overrides:
            price = overrides.get(key)
            if price is not None:
                return price
        price = OPENROUTER_BASE_PRICES.get(key)
        if price is not None:
            return price
    return None


def cost_usd(
    price: ModelPrice | None,
    tokens_in: int,
    tokens_out: int,
    cache_read: int = 0,
    cache_write: int = 0,
) -> Decimal | None:
    """Стоимость по цене; нет цены — `None` (не ноль).

    `cache_read` — токены, прочитанные из кеша промпта. Провайдер берёт за них
    меньше, но не ноль: на прогоне a14 кеш составлял 265 млн токенов против 6 млн
    «свежего» input, и без его учёта расход занижался в разы. Считаем по цене
    input с коэффициентом 0.1 (типичная скидка провайдера на кеш).
    """
    if price is None:
        return None
    for value in (tokens_in, tokens_out, cache_read, cache_write):
        if isinstance(value, bool):
            raise _invalid("tokens")
        if value < 0:
            raise _invalid("tokens")
    cache_factor = CACHE_READ_FACTOR
    billed_in = Decimal(tokens_in) + Decimal(cache_read) * cache_factor + Decimal(cache_write)
    amount = (
        billed_in * price.input_usd_per_mtok + Decimal(tokens_out) * price.output_usd_per_mtok
    ) / MILLION
    return amount.quantize(MONEY_QUANT, rounding=ROUND_CEILING)


def apply_pricing(
    records: Iterable[economy.TokenRecord],
    overrides: Mapping[str, ModelPrice] | None = None,
) -> tuple[economy.TokenRecord, ...]:
    """Заполняет `cost_usd` там, где цена известна; `None` у неизвестной модели сохраняется.

    Строки с `cost_usd == 0` при `tokens > 0` переоцениваются по тарифу с `cost_basis='estimated'`,
    если тариф модели не является подтверждённым нулём.
    """
    priced: list[economy.TokenRecord] = []
    for record in records:
        has_tokens = (record.tokens_in + record.tokens_out + record.cache_read + record.cache_write) > 0
        if record.cost_usd is not None and not (record.cost_usd == 0 and has_tokens):
            priced.append(record)
            continue
        price = resolve_price(record.model, overrides)
        if price is None:
            priced.append(record)
            continue
        computed = cost_usd(price, record.tokens_in, record.tokens_out, record.cache_read, record.cache_write)
        if record.cost_usd == 0 and has_tokens and (computed is None or computed == 0):
            priced.append(record)
            continue
        priced.append(
            replace(
                record,
                cost_usd=computed,
                cost_basis="estimated",
            )
        )
    return tuple(priced)


def records_from_log(
    path: str | os.PathLike[str],
    *,
    source: str = "opencode",
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
    model: str | None = None,
    max_bytes: int | None = None,
    overrides: Mapping[str, ModelPrice] | None = None,
) -> economy.ParseResult:
    """`roy_economy.parse_log_file` + базовая цена OpenRouter.

    `model` из задачи используется, только если строка лога не назвала модель.
    """
    parsed = economy.parse_log_file(
        path,
        source=source,
        job_id=job_id,
        wave_id=wave_id,
        owner_id=owner_id,
        agent=agent,
        max_bytes=max_bytes,
    )
    records = parsed.records
    if model:
        records = tuple(
            replace(record, model=record.model or model) for record in records
        )
    return economy.ParseResult(
        records=apply_pricing(records, overrides),
        malformed=parsed.malformed,
        skipped=parsed.skipped,
        duplicates=parsed.duplicates,
        bytes_read=parsed.bytes_read,
        truncated=parsed.truncated,
    )


def parse_bridge_counters(
    payload: Any,
    *,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
    model: str | None = None,
    fallback_time: datetime | None = None,
    overrides: Mapping[str, ModelPrice] | None = None,
) -> tuple[economy.TokenRecord, ...]:
    """Счётчики моста (`usage`/`tokens`) → факты расхода с ценой, если она известна.

    `model` из задачи подставляется только тем записям, где мост модель не назвал.
    """
    items: Sequence[Any] = payload if isinstance(payload, list) else [payload]
    moment = fallback_time or datetime.now(UTC)
    records: list[economy.TokenRecord] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        digest = hashlib.sha256(
            json.dumps(item, sort_keys=True, default=str).encode("utf-8", "replace")
        ).hexdigest()
        record = economy.record_from_object(
            item,
            source="bridge",
            fallback_key=f"bridge:{index}:{digest}",
            fallback_time=moment,
            job_id=job_id,
            wave_id=wave_id,
            owner_id=owner_id,
            agent=agent,
        )
        if record is not None:
            records.append(record)
    if model:
        records = [replace(record, model=record.model or model) for record in records]
    return apply_pricing(records, overrides)


# ----------------------------------------------------------------------------------------------------------------------
# Бюджет задачи
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class JobBudget:
    job_id: uuid.UUID
    limit_usd: Decimal | None
    spent_usd: Decimal
    calls: int
    unknown_calls: int
    projected_usd: Decimal
    remaining_usd: Decimal | None
    reason: str | None

    @property
    def cost_known(self) -> bool:
        return self.unknown_calls == 0

    @property
    def exceeded(self) -> bool:
        return self.reason == "budget_exceeded"

    @property
    def claimable(self) -> bool:
        return self.reason is None

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": str(self.job_id),
            "limit_usd": None if self.limit_usd is None else str(self.limit_usd),
            "spent_usd": str(self.spent_usd),
            "projected_usd": str(self.projected_usd),
            "remaining_usd": None if self.remaining_usd is None else str(self.remaining_usd),
            "calls": self.calls,
            "unknown_calls": self.unknown_calls,
            "cost_known": self.cost_known,
            "claimable": self.claimable,
            "reason": self.reason,
        }


def evaluate_job_budget(
    job_id: uuid.UUID,
    limit_usd: Decimal | None,
    usage: economy.UsageTotals,
    *,
    additional_usd: Decimal = Decimal(0),
) -> JobBudget:
    """Чистая проверка остатка. Неизвестная цена не считается нулём."""
    spent = usage.known_cost_usd
    projected = (spent + additional_usd).quantize(MONEY_QUANT, rounding=ROUND_CEILING)
    remaining: Decimal | None
    if limit_usd is None:
        remaining = None
        reason: str | None = None
    else:
        remaining = max(Decimal(0), limit_usd - projected)
        if usage.unknown_calls:
            reason = "budget_unknown"
        elif projected >= limit_usd:
            reason = "budget_exceeded"
        else:
            reason = None
    return JobBudget(
        job_id=job_id,
        limit_usd=limit_usd,
        spent_usd=spent,
        calls=usage.calls,
        unknown_calls=usage.unknown_calls,
        projected_usd=projected,
        remaining_usd=remaining,
        reason=reason,
    )


async def _table_exists(session: AsyncSession, name: str) -> bool:
    try:
        return await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}) is not None
    except Exception:  # noqa: BLE001 — не Postgres/нет прав: считаем, что данных нет
        return False


async def price_overrides_from_db(session: AsyncSession) -> dict[str, ModelPrice]:
    """Цены владельца из `roy_model_prices`; таблицы нет — пусто (базовая таблица остаётся)."""
    if not await _table_exists(session, "roy_model_prices"):
        return {}
    rows = (
        await session.execute(
            text("SELECT model, input_usd_per_mtok, output_usd_per_mtok FROM roy_model_prices")
        )
    ).all()
    overrides: dict[str, ModelPrice] = {}
    for row in rows:
        key = normalize_model(row.model)
        if key is None:
            continue
        try:
            overrides[key] = ModelPrice(
                _decimal(row.input_usd_per_mtok, field_name="input"),
                _decimal(row.output_usd_per_mtok, field_name="output"),
            )
        except SwarmError:
            continue
    return overrides


async def set_model_price(
    session: AsyncSession,
    *,
    model: str,
    input_usd_per_mtok: Decimal | str | int,
    output_usd_per_mtok: Decimal | str | int,
    updated_by: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Цена владельца для модели (upsert в `roy_model_prices`)."""
    key = normalize_model(model)
    if key is None:
        raise _invalid("model")
    if not await _table_exists(session, "roy_model_prices"):
        raise SwarmError(ErrorCode.dependency_unavailable, "Таблица roy_model_prices недоступна.")
    price_in = _decimal(input_usd_per_mtok, field_name="input_usd_per_mtok")
    price_out = _decimal(output_usd_per_mtok, field_name="output_usd_per_mtok")
    row = (
        await session.execute(
            text(
                "INSERT INTO roy_model_prices (model, input_usd_per_mtok, output_usd_per_mtok, updated_by) "
                "VALUES (:model, :input, :output, :updated_by) "
                "ON CONFLICT (model) DO UPDATE SET "
                "input_usd_per_mtok = EXCLUDED.input_usd_per_mtok, "
                "output_usd_per_mtok = EXCLUDED.output_usd_per_mtok, "
                "updated_by = EXCLUDED.updated_by, updated_at = clock_timestamp() "
                "RETURNING model, input_usd_per_mtok, output_usd_per_mtok, updated_at"
            ),
            {"model": key, "input": price_in, "output": price_out, "updated_by": updated_by},
        )
    ).one()
    return {
        "model": row.model,
        "input_usd_per_mtok": str(row.input_usd_per_mtok),
        "output_usd_per_mtok": str(row.output_usd_per_mtok),
        "updated_at": row.updated_at.isoformat(),
    }


async def job_budget(
    session: AsyncSession,
    job_id: uuid.UUID,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
) -> JobBudget:
    limit = await economy.get_job_limit(session, job_id)
    if await _table_exists(session, "roy_usage_ledger"):
        usage = await economy.job_usage(session, job_id)
    else:
        # Журнала ещё нет: расход неизвестен, но нулевой лимит всё равно не даёт остатка.
        usage = economy.UsageTotals(0, 0, 0, 0, Decimal(0), 0)
    additional = economy._money(additional_usd, field_name="additional_usd")  # noqa: SLF001 — общая проверка денег
    return evaluate_job_budget(job_id, limit, usage, additional_usd=additional)


async def claim_reason(session: AsyncSession, spec: Any) -> str | None:
    """Причина не отдавать задачу из очереди или `None`, если бюджет позволяет."""
    limit = getattr(spec, "budget_limit", None)
    if limit is None:
        return None
    limit_value = economy._money(limit)  # noqa: SLF001 — общая проверка денег
    if await _table_exists(session, "roy_usage_ledger"):
        usage = await economy.job_usage(session, spec.task_id)
    else:
        # Учёта ещё нет: нулевой лимит всё равно не даёт остатка, а ненулевой не блокируется ложно.
        usage = economy.UsageTotals(0, 0, 0, 0, Decimal(0), 0)
    state = evaluate_job_budget(spec.task_id, limit_value, usage)
    return state.reason


async def check_before_launch(
    session: AsyncSession,
    job_id: uuid.UUID,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
) -> dict[str, Any]:
    """Проверка перед `_launch`: лимит задачи, затем дневной лимит владельца.

    Бросает `budget_exceeded`/`budget_unknown` — воркер обязан вызвать
    `_fail(..., "budget_exceeded")`.
    """
    state = await job_budget(session, job_id, additional_usd=additional_usd)
    if state.reason == "budget_exceeded":
        raise SwarmError(ErrorCode.budget_exceeded, "Лимит задачи исчерпан.")
    if state.reason == "budget_unknown":
        raise SwarmError(ErrorCode.budget_unknown, "Лимит задачи: стоимость части вызовов неизвестна.")
    owner_id = await session.scalar(
        text("SELECT owner_id FROM roy_job_specs WHERE task_id = :job_id"), {"job_id": job_id}
    )
    daily: dict[str, Any] | None = None
    if owner_id is not None:
        status = await economy.enforce_daily_budget(session, owner_id, additional_usd=additional_usd)
        daily = status.as_dict()
    return {"job": state.as_dict(), "daily": daily}


async def settle_log(
    session: AsyncSession,
    *,
    path: str | os.PathLike[str],
    job_id: uuid.UUID,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
    model: str | None = None,
    source: str | None = None,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """Разобрать лог задачи и записать факты в `roy_usage_ledger`."""
    chosen_source = source or ("bridge" if "bridge" in Path(path).name.lower() else "opencode")
    overrides = load_price_overrides()
    overrides.update(await price_overrides_from_db(session))
    parsed = records_from_log(
        path,
        source=chosen_source,
        job_id=job_id,
        wave_id=wave_id,
        owner_id=owner_id,
        agent=agent,
        model=model,
        max_bytes=max_bytes,
        overrides=overrides,
    )
    inserted = await economy.record_usage(session, parsed.records)
    summary = economy.totals(parsed.records).as_dict()
    return {
        "inserted": inserted,
        "job_id": str(job_id),
        "wave_id": None if wave_id is None else str(wave_id),
        "model": model,
        "source": chosen_source,
        "parse": parsed.as_dict(),
        "totals": summary,
    }