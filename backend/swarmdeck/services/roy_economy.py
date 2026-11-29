"""Волна 5 «Экономика»: парсер токенов моста/opencode, лимит задачи и дневной лимит настроек.

Источники:
- `agent.log` opencode и логи моста — JSON-строки с `usage`/`tokens`/`cost`;
- обычный текст вида `input_tokens=… output_tokens=… cost=…`;
- денежные суммы — только `Decimal`; отсутствие цены — `None`, не ноль (B29).

Правила (план МАСТЕР-РОЙ, решения 13/50/61):
- лимит задачи — `roy_job_specs.budget_limit`, расход — `roy_usage_ledger`;
- дневной лимит — `roy_settings`; `roy_economy_settings` используется только без этой таблицы;
- неизвестная стоимость не считается нулём: проверка лимита возвращает `budget_unknown`;
- отчёт по волне — суммы по задачам, агентам, моделям и источникам.

Транзакциями управляет вызывающий код (как во всех сервисах проекта).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

DEFAULT_DAILY_LIMIT_USD = Decimal("100")
DEFAULT_WINDOW_HOURS = 24
MAX_WINDOW_HOURS = 168
MONEY_QUANT = Decimal("1e-12")
MAX_LINE_BYTES = 1024 * 1024
MAX_EVENT_KEY = 500
MAX_MODEL_CHARS = 200
MAX_AGENT_CHARS = 200
MAX_SOURCE_CHARS = 64


# ----------------------------------------------------------------------------------------------------------------------
# Разбор строк
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenRecord:
    """Один факт расхода. `cost_usd=None` — цена неизвестна (не ноль)."""

    source: str
    event_key: str
    tokens_in: int
    tokens_out: int
    observed_at: datetime
    job_id: uuid.UUID | None = None
    wave_id: uuid.UUID | None = None
    owner_id: uuid.UUID | None = None
    agent: str | None = None
    model: str | None = None
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: Decimal | None = None
    cost_basis: str | None = None
    # Режим «мышления» вызова (`--variant` opencode). Пусто — opencode его не записал,
    # и тогда значение берётся из настроек роли на момент задачи.
    reasoning: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class ParseResult:
    records: tuple[TokenRecord, ...]
    malformed: int = 0
    skipped: int = 0
    duplicates: int = 0
    bytes_read: int = 0
    truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "records": len(self.records),
            "tokens_in": sum(record.tokens_in for record in self.records),
            "tokens_out": sum(record.tokens_out for record in self.records),
            "malformed": self.malformed,
            "skipped": self.skipped,
            "duplicates": self.duplicates,
            "bytes_read": self.bytes_read,
            "truncated": self.truncated,
        }


@dataclass
class _Accumulator:
    malformed: int = 0
    skipped: int = 0
    duplicates: int = 0
    bytes_read: int = 0
    truncated: bool = False
    records: list[TokenRecord] = field(default_factory=list)


_INPUT_PATHS: tuple[tuple[str, ...], ...] = (
    ("tokens", "input"),
    ("usage", "input_tokens"),
    ("usage", "prompt_tokens"),
    ("tokens", "prompt"),
    ("input_tokens",),
    ("prompt_tokens",),
    ("tokens_in",),
    ("input",),
)
_OUTPUT_PATHS: tuple[tuple[str, ...], ...] = (
    ("tokens", "output"),
    ("usage", "output_tokens"),
    ("usage", "completion_tokens"),
    ("tokens", "completion"),
    ("output_tokens",),
    ("completion_tokens",),
    ("tokens_out",),
    ("output",),
)
_CACHE_PATHS: tuple[tuple[str, ...], ...] = (
    ("tokens", "cache", "read"),
    ("usage", "cache_read_input_tokens"),
    ("usage", "cache_read_tokens"),
    ("cache_read_input_tokens",),
    ("cache_read_tokens",),
    ("cache_read",),
)
_COST_PATHS: tuple[tuple[str, ...], ...] = (
    ("cost_usd",),
    ("total_cost_usd",),
    ("cost",),
    ("usage", "cost_usd"),
    ("usage", "cost"),
    ("part", "cost"),
    ("data", "cost"),
)
_MODEL_PATHS: tuple[tuple[str, ...], ...] = (
    ("model",),
    ("modelID",),
    ("model_id",),
    ("usage", "model"),
    ("part", "model"),
)
_EVENT_KEY_PATHS: tuple[tuple[str, ...], ...] = (
    ("event_key",),
    ("event_id",),
    ("message_id",),
    ("request_id",),
    ("response_id",),
    ("id",),
    ("part", "id"),
    ("sessionID",),
)
_TIME_PATHS: tuple[tuple[str, ...], ...] = (
    ("timestamp",),
    ("time",),
    ("created_at",),
    ("observed_at",),
    ("part", "time", "end"),
)

_TEXT_PAIR = re.compile(
    r"(?i)(?:tokens?|usage)[^\n]{0,60}?(\d[\d,_]*)\s*(?:in|input|вход)[^\n]{0,30}?(\d[\d,_]*)\s*(?:out|output|выход)"
)
_TEXT_IN = re.compile(r"(?i)(?:input[ _-]?tokens?|prompt[ _-]?tokens?|tokens_in)\s*[:=]\s*(\d[\d,_]*)")
_TEXT_OUT = re.compile(r"(?i)(?:output[ _-]?tokens?|completion[ _-]?tokens?|tokens_out)\s*[:=]\s*(\d[\d,_]*)")
_TEXT_CACHE = re.compile(r"(?i)(?:cache[ _-]?read(?:[ _-]?tokens)?)\s*[:=]\s*(\d[\d,_]*)")
_TEXT_COST = re.compile(r"(?i)(?:cost|spent|price)\s*[:=]\s*\$?([0-9]+(?:\.[0-9]+)?)")
_TEXT_MODEL = re.compile(r"(?i)\bmodel\s*[:=]\s*([A-Za-z0-9._:/+-]{1,200})")


def _get(obj: Any, path: Sequence[str]) -> Any:
    current = obj
    for part in path:
        if not isinstance(current, Mapping):
            return None
        current = current.get(part)
    return current


def _first(obj: Any, paths: Sequence[Sequence[str]]) -> Any:
    for path in paths:
        value = _get(obj, path)
        if value is not None:
            return value
    return None


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("_", "").strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int):
        number = Decimal(value)
    elif isinstance(value, str):
        cleaned = value.strip().lstrip("$").replace(",", "")
        try:
            number = Decimal(cleaned)
        except InvalidOperation:
            return None
    elif isinstance(value, float):
        number = Decimal(str(value))
    elif isinstance(value, Mapping):
        for key in ("usd", "amount", "value"):
            nested = _decimal(value.get(key))
            if nested is not None:
                return nested
        return None
    else:
        return None
    if not number.is_finite() or number < 0:
        return None
    return number.quantize(MONEY_QUANT, rounding=ROUND_CEILING)


def _time(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 10_000_000_000:  # миллисекунды
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return fallback
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return fallback


def _text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:limit] or None


def _event_key(value: Any, fallback: str) -> str:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        key = str(value).strip()
        if key and len(key) <= MAX_EVENT_KEY:
            return key
    digest = hashlib.sha256(fallback.encode("utf-8", "replace")).hexdigest()
    return f"sha256:{digest}"


def record_from_object(
    obj: Mapping[str, Any],
    *,
    source: str,
    fallback_key: str,
    fallback_time: datetime | None = None,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
) -> TokenRecord | None:
    """JSON-объект лога → факт расхода или None, если строки usage нет."""
    if not isinstance(obj, Mapping):
        raise ValueError("не объект")
    now = fallback_time or datetime.now(UTC)
    candidates = [obj]
    for key in ("part", "data", "usage", "message"):
        nested = obj.get(key)
        if isinstance(nested, Mapping):
            candidates.append(nested)
    tokens_in = tokens_out = cache = None
    for candidate in candidates:
        tokens_in = _int(_first(candidate, _INPUT_PATHS))
        tokens_out = _int(_first(candidate, _OUTPUT_PATHS))
        cache = _int(_first(candidate, _CACHE_PATHS))
        if tokens_in is not None or tokens_out is not None:
            break
    if tokens_in is None and tokens_out is None:
        return None
    cost = _decimal(_first(obj, _COST_PATHS))
    if cost is None:
        for candidate in candidates[1:]:
            cost = _decimal(_first(candidate, _COST_PATHS))
            if cost is not None:
                break
    model = _text(_first(obj, _MODEL_PATHS), MAX_MODEL_CHARS)
    if model is None:
        for candidate in candidates[1:]:
            model = _text(_first(candidate, _MODEL_PATHS), MAX_MODEL_CHARS)
            if model is not None:
                break
    key_value = _first(obj, _EVENT_KEY_PATHS)
    key = _event_key(key_value, fallback_key)
    observed = _time(_first(obj, _TIME_PATHS), now)
    return TokenRecord(
        source=_text(source, MAX_SOURCE_CHARS) or "unknown",
        event_key=key,
        tokens_in=tokens_in or 0,
        tokens_out=tokens_out or 0,
        cache_read=cache or 0,
        cost_usd=cost,
        observed_at=observed,
        job_id=job_id,
        wave_id=wave_id,
        owner_id=owner_id,
        agent=_text(agent, MAX_AGENT_CHARS),
        model=model,
    )


def record_from_text(
    line: str,
    *,
    source: str,
    fallback_key: str,
    fallback_time: datetime | None = None,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
) -> TokenRecord | None:
    """Текстовая строка лога → факт расхода или None."""
    pair = _TEXT_PAIR.search(line)
    if pair:
        tokens_in = int(pair.group(1).replace(",", "").replace("_", ""))
        tokens_out = int(pair.group(2).replace(",", "").replace("_", ""))
    else:
        in_match = _TEXT_IN.search(line)
        out_match = _TEXT_OUT.search(line)
        if not in_match and not out_match:
            return None
        tokens_in = int(in_match.group(1).replace(",", "").replace("_", "")) if in_match else 0
        tokens_out = int(out_match.group(1).replace(",", "").replace("_", "")) if out_match else 0
    cache_match = _TEXT_CACHE.search(line)
    cost_match = _TEXT_COST.search(line)
    model_match = _TEXT_MODEL.search(line)
    return TokenRecord(
        source=_text(source, MAX_SOURCE_CHARS) or "unknown",
        event_key=_event_key(None, fallback_key),
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cache_read=int(cache_match.group(1).replace(",", "").replace("_", "")) if cache_match else 0,
        cost_usd=_decimal(cost_match.group(1)) if cost_match else None,
        observed_at=fallback_time or datetime.now(UTC),
        job_id=job_id,
        wave_id=wave_id,
        owner_id=owner_id,
        agent=_text(agent, MAX_AGENT_CHARS),
        model=_text(model_match.group(1), MAX_MODEL_CHARS) if model_match else None,
    )


def parse_line(
    line: str,
    *,
    source: str,
    line_key: str,
    fallback_time: datetime | None = None,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
) -> tuple[str, TokenRecord | None]:
    """Возвращает `(статус, запись)`: `malformed`, `skip` или `usage`."""
    stripped = line.strip()
    if not stripped:
        return "skip", None
    if stripped.startswith(("{", "[")):
        try:
            payload = json.loads(stripped)
        except ValueError:
            return "malformed", None
        if isinstance(payload, list):
            records = [
                record
                for index, item in enumerate(payload)
                if isinstance(item, Mapping)
                and (record := record_from_object(
                    item,
                    source=source,
                    fallback_key=f"{line_key}#{index}",
                    fallback_time=fallback_time,
                    job_id=job_id,
                    wave_id=wave_id,
                    owner_id=owner_id,
                    agent=agent,
                ))
            ]
            if not records:
                return "skip", None
            if len(records) == 1:
                return "usage", records[0]
            # список в строке: склеиваем в один факт, ключ строки уникален
            first = records[0]
            return "usage", TokenRecord(
                source=first.source,
                event_key=_event_key(None, line_key),
                tokens_in=sum(item.tokens_in for item in records),
                tokens_out=sum(item.tokens_out for item in records),
                cache_read=sum(item.cache_read for item in records),
                cost_usd=sum((item.cost_usd or Decimal(0)) for item in records)
                if all(item.cost_usd is not None for item in records)
                else None,
                observed_at=first.observed_at,
                job_id=job_id,
                wave_id=wave_id,
                owner_id=owner_id,
                agent=agent,
                model=first.model,
            )
        if not isinstance(payload, Mapping):
            return "skip", None
        record = record_from_object(
            payload,
            source=source,
            fallback_key=line_key,
            fallback_time=fallback_time,
            job_id=job_id,
            wave_id=wave_id,
            owner_id=owner_id,
            agent=agent,
        )
        return ("usage", record) if record is not None else ("skip", None)
    record = record_from_text(
        stripped,
        source=source,
        fallback_key=line_key,
        fallback_time=fallback_time,
        job_id=job_id,
        wave_id=wave_id,
        owner_id=owner_id,
        agent=agent,
    )
    return ("usage", record) if record is not None else ("skip", None)


def parse_log_file(
    path: str | os.PathLike[str],
    *,
    source: str,
    job_id: uuid.UUID | None = None,
    wave_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    agent: str | None = None,
    max_bytes: int | None = None,
) -> ParseResult:
    """Читает лог построчно; дубли по `event_key` схлопываются, битые JSON считаются."""
    accumulator = _Accumulator()
    seen: set[str] = set()
    now = datetime.now(UTC)
    bytes_read = 0
    try:
        handle = open(path, "rb")
    except OSError as exc:
        raise SwarmError(ErrorCode.not_found, "лог не найден") from exc
    with handle:
        for number, raw in enumerate(handle, 1):
            bytes_read += len(raw)
            if max_bytes is not None and bytes_read > max_bytes:
                accumulator.truncated = True
                break
            if len(raw) > MAX_LINE_BYTES:
                accumulator.malformed += 1
                continue
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                accumulator.malformed += 1
                continue
            status, record = parse_line(
                line,
                source=source,
                line_key=f"{path}:{number}",
                fallback_time=now,
                job_id=job_id,
                wave_id=wave_id,
                owner_id=owner_id,
                agent=agent,
            )
            if status == "malformed":
                accumulator.malformed += 1
            elif status == "skip" or record is None:
                accumulator.skipped += 1
            elif record.event_key in seen:
                accumulator.duplicates += 1
            else:
                seen.add(record.event_key)
                accumulator.records.append(record)
    accumulator.bytes_read = bytes_read
    return ParseResult(
        records=tuple(accumulator.records),
        malformed=accumulator.malformed,
        skipped=accumulator.skipped,
        duplicates=accumulator.duplicates,
        bytes_read=bytes_read,
        truncated=accumulator.truncated,
    )


# ----------------------------------------------------------------------------------------------------------------------
# Суммы и лимиты (чистые функции)
# ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class UsageTotals:
    calls: int
    tokens_in: int
    tokens_out: int
    cache_read: int
    known_cost_usd: Decimal
    unknown_calls: int

    @property
    def tokens_total(self) -> int:
        return self.tokens_in + self.tokens_out

    @property
    def cost_known(self) -> bool:
        return self.unknown_calls == 0

    @property
    def total_cost_usd(self) -> Decimal | None:
        return self.known_cost_usd if self.cost_known else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "tokens_total": self.tokens_total,
            "cache_read": self.cache_read,
            "known_cost_usd": str(self.known_cost_usd),
            "unknown_calls": self.unknown_calls,
            "cost_known": self.cost_known,
        }


def totals(records: Iterable[TokenRecord]) -> UsageTotals:
    calls = tokens_in = tokens_out = cache = unknown = 0
    cost = Decimal(0)
    for record in records:
        calls += 1
        tokens_in += record.tokens_in
        tokens_out += record.tokens_out
        cache += record.cache_read
        if record.cost_usd is None:
            unknown += 1
        else:
            cost += record.cost_usd
    return UsageTotals(calls, tokens_in, tokens_out, cache, cost.quantize(MONEY_QUANT, rounding=ROUND_CEILING), unknown)


@dataclass(frozen=True)
class BudgetStatus:
    limit_usd: Decimal | None
    spent_usd: Decimal
    additional_usd: Decimal
    known: bool = True
    unknown_calls: int = 0
    unlimited: bool = False

    @property
    def projected_usd(self) -> Decimal:
        return (self.spent_usd + self.additional_usd).quantize(MONEY_QUANT, rounding=ROUND_CEILING)

    @property
    def remaining_usd(self) -> Decimal:
        if self.limit_usd is None:
            return Decimal(0)
        return max(Decimal(0), self.limit_usd - self.projected_usd)

    @property
    def exceeded(self) -> bool:
        # Равенство лимиту — это нулевой остаток: задача уже не должна запускаться.
        return False if self.limit_usd is None else self.projected_usd >= self.limit_usd

    @property
    def over_by_usd(self) -> Decimal:
        if self.limit_usd is None:
            return Decimal(0)
        return max(Decimal(0), self.projected_usd - self.limit_usd)

    def as_dict(self) -> dict[str, Any]:
        return {
            "limit_usd": str(self.limit_usd) if self.limit_usd is not None else None,
            "spent_usd": str(self.spent_usd),
            "additional_usd": str(self.additional_usd),
            "projected_usd": str(self.projected_usd),
            "remaining_usd": str(self.remaining_usd),
            "exceeded": self.exceeded,
            "known": self.known,
            "unknown_calls": self.unknown_calls,
        }


def _money(value: Decimal | int | str, *, field_name: str = "limit_usd") -> Decimal:
    if isinstance(value, bool):
        raise _invalid(field_name)
    if isinstance(value, float):
        raise _invalid(field_name)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise _invalid(field_name) from exc
    if not number.is_finite() or number < 0:
        raise _invalid(field_name)
    return number.quantize(MONEY_QUANT, rounding=ROUND_CEILING)


def evaluate_budget(
    spent_usd: Decimal | int | str,
    limit_usd: Decimal | int | str | None,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
    unknown_calls: int = 0,
) -> BudgetStatus:
    """Сравнение с лимитом; `limit=None` — лимита нет (не ошибка)."""
    spent = _money(spent_usd, field_name="spent_usd")
    additional = _money(additional_usd, field_name="additional_usd")
    if isinstance(unknown_calls, bool) or unknown_calls < 0:
        raise _invalid("unknown_calls")
    limit = _money(limit_usd, field_name="limit_usd") if limit_usd is not None else None
    return BudgetStatus(
        limit_usd=limit,
        spent_usd=spent,
        additional_usd=additional,
        known=unknown_calls == 0,
        unknown_calls=unknown_calls,
        unlimited=limit is None,
    )


def assert_within_budget(
    spent_usd: Decimal | int | str,
    limit_usd: Decimal | int | str | None,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
    unknown_calls: int = 0,
    scope: str = "job",
) -> BudgetStatus:
    """Бросает `budget_unknown` при неизвестной цене и `budget_exceeded` при перерасходе."""
    status = evaluate_budget(spent_usd, limit_usd, additional_usd=additional_usd, unknown_calls=unknown_calls)
    if limit_usd is None:
        return status
    if unknown_calls:
        raise SwarmError(ErrorCode.budget_unknown, f"Лимит {scope}: стоимость части вызовов неизвестна.")
    if status.exceeded:
        raise SwarmError(ErrorCode.budget_exceeded, f"Лимит {scope} исчерпан.")
    return status


def daily_window_start(now: datetime, window_hours: int = DEFAULT_WINDOW_HOURS) -> datetime:
    if isinstance(window_hours, bool) or not 1 <= window_hours <= MAX_WINDOW_HOURS:
        raise _invalid("window_hours")
    return now - timedelta(hours=window_hours)


def _invalid(field_name: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field_name, code="invalid")])


# ----------------------------------------------------------------------------------------------------------------------
# Настройки и журнал (PostgreSQL)
# ----------------------------------------------------------------------------------------------------------------------


COST_ENFORCEMENT_FLAG = "cost_enforcement"


async def cost_limits_enabled(session: AsyncSession) -> bool:
    """Единый owner-флаг числовых лимитов расхода (не отключает учёт/сверку).

    При отсутствии таблицы/строки флаг включён: старое поведение сохраняется.
    Неизвестная цена и неурегулированные обязательства остаются блокерами —
    этот переключатель не превращает их в ноль.
    """
    try:
        # Savepoint: отсутствие таблицы не должно переводить внешнюю транзакцию
        # в InFailedSqlTransaction и ломать последующий резерв.
        async with session.begin_nested():
            value = await session.scalar(
                text("SELECT enabled FROM roy_feature_flags WHERE screen = :screen"),
                {"screen": COST_ENFORCEMENT_FLAG},
            )
    except SQLAlchemyError:
        return True
    return True if value is None else bool(value)


@dataclass(frozen=True)
class EconomySettings:
    owner_id: uuid.UUID
    daily_limit_usd: Decimal
    window_hours: int
    revision: int
    updated_at: datetime | None = None
    cost_limits_enabled: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "owner_id": str(self.owner_id),
            "daily_limit_usd": str(self.daily_limit_usd),
            "window_hours": self.window_hours,
            "revision": self.revision,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "cost_limits_enabled": self.cost_limits_enabled,
        }


def _settings_row(row: Any, *, cost_limits_enabled: bool = True) -> EconomySettings:
    return EconomySettings(
        owner_id=row.owner_id,
        daily_limit_usd=_money(row.daily_limit_usd),
        window_hours=int(row.window_hours),
        revision=int(row.revision),
        updated_at=row.updated_at,
        cost_limits_enabled=cost_limits_enabled,
    )


async def _has_roy_settings_table(session: AsyncSession) -> bool:
    return bool(await session.scalar(text("SELECT to_regclass('public.roy_settings') IS NOT NULL")))


async def _shared_settings_row(session: AsyncSession) -> Any | None:
    return (
        await session.execute(
            text(
                "SELECT budget_limit_usd, budget_window_hours, revision, updated_at "
                "FROM roy_settings WHERE singleton_id = 1"
            )
        )
    ).one_or_none()


async def _shared_settings_row_for_update(session: AsyncSession) -> Any | None:
    return (
        await session.execute(
            text(
                "SELECT budget_limit_usd, budget_window_hours, revision, updated_at "
                "FROM roy_settings WHERE singleton_id = 1 FOR UPDATE"
            )
        )
    ).one_or_none()


async def get_settings(session: AsyncSession, owner_id: uuid.UUID) -> EconomySettings:
    """Read the shared Roy settings; use per-owner settings only before that table exists."""
    enabled = await cost_limits_enabled(session)
    if await _has_roy_settings_table(session):
        row = await _shared_settings_row(session)
        if row is None:
            return EconomySettings(
                owner_id,
                DEFAULT_DAILY_LIMIT_USD,
                DEFAULT_WINDOW_HOURS,
                0,
                cost_limits_enabled=enabled,
            )
        window = int(row.budget_window_hours)
        if not 1 <= window <= MAX_WINDOW_HOURS:
            window = DEFAULT_WINDOW_HOURS
        return EconomySettings(
            owner_id=owner_id,
            daily_limit_usd=_money(row.budget_limit_usd),
            window_hours=window,
            revision=int(row.revision),
            updated_at=row.updated_at,
            cost_limits_enabled=enabled,
        )

    row = (
        await session.execute(
            text(
                "SELECT owner_id, daily_limit_usd, window_hours, revision, updated_at "
                "FROM roy_economy_settings WHERE owner_id = :owner_id"
            ),
            {"owner_id": owner_id},
        )
    ).one_or_none()
    if row is not None:
        return _settings_row(row, cost_limits_enabled=enabled)
    return EconomySettings(
        owner_id,
        DEFAULT_DAILY_LIMIT_USD,
        DEFAULT_WINDOW_HOURS,
        0,
        cost_limits_enabled=enabled,
    )


async def set_settings(
    session: AsyncSession,
    owner_id: uuid.UUID,
    *,
    daily_limit_usd: Decimal | int | str,
    window_hours: int = DEFAULT_WINDOW_HOURS,
    expected_revision: int | None = None,
) -> EconomySettings:
    """Меняет дневной лимит. `expected_revision` — оптимистичная блокировка."""
    limit = _money(daily_limit_usd)
    if limit <= 0:
        raise _invalid("daily_limit_usd")
    if isinstance(window_hours, bool) or not 1 <= window_hours <= MAX_WINDOW_HOURS:
        raise _invalid("window_hours")
    if expected_revision is not None and (
        isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0
    ):
        raise _invalid("expected_revision")

    enabled = await cost_limits_enabled(session)
    if await _has_roy_settings_table(session):
        row = await _shared_settings_row_for_update(session)
        if row is None:
            if expected_revision not in (None, 0):
                raise SwarmError(ErrorCode.stale_revision, current_revision="0")
            inserted = (
                await session.execute(
                    text(
                        "INSERT INTO roy_settings "
                        "(singleton_id, budget_limit_usd, budget_window_hours, revision) "
                        "VALUES (1, :limit, :window, 1) "
                        "ON CONFLICT (singleton_id) DO UPDATE SET "
                        "budget_limit_usd = EXCLUDED.budget_limit_usd, "
                        "budget_window_hours = EXCLUDED.budget_window_hours, "
                        "revision = roy_settings.revision + 1, updated_at = clock_timestamp() "
                        "WHERE :expected_revision IS NULL OR roy_settings.revision = :expected_revision "
                        "RETURNING budget_limit_usd, budget_window_hours, revision, updated_at"
                    ),
                    {"limit": limit, "window": window_hours, "expected_revision": expected_revision},
                )
            ).one_or_none()
            if inserted is None:
                current_revision = await session.scalar(
                    text("SELECT revision FROM roy_settings WHERE singleton_id = 1")
                )
                raise SwarmError(ErrorCode.stale_revision, current_revision=str(current_revision))
            return EconomySettings(
                owner_id, _money(inserted.budget_limit_usd), int(inserted.budget_window_hours),
                int(inserted.revision), inserted.updated_at, enabled,
            )

        current_revision = int(row.revision)
        if expected_revision is not None and current_revision != expected_revision:
            raise SwarmError(ErrorCode.stale_revision, current_revision=str(current_revision))
        updated = (
            await session.execute(
                text(
                    "UPDATE roy_settings SET budget_limit_usd = :limit, budget_window_hours = :window, "
                    "revision = revision + 1, updated_at = clock_timestamp() "
                    "WHERE singleton_id = 1 "
                    "RETURNING budget_limit_usd, budget_window_hours, revision, updated_at"
                ),
                {"limit": limit, "window": window_hours},
            )
        ).one()
        return EconomySettings(
            owner_id, _money(updated.budget_limit_usd), int(updated.budget_window_hours),
            int(updated.revision), updated.updated_at, enabled,
        )

    row = (
        await session.execute(
            text(
                "SELECT owner_id, daily_limit_usd, window_hours, revision, updated_at "
                "FROM roy_economy_settings WHERE owner_id = :owner_id FOR UPDATE"
            ),
            {"owner_id": owner_id},
        )
    ).one_or_none()
    if row is None:
        if expected_revision not in (None, 0):
            raise SwarmError(ErrorCode.stale_revision, current_revision="0")
        inserted = (
            await session.execute(
                text(
                    "INSERT INTO roy_economy_settings (owner_id, daily_limit_usd, window_hours, revision) "
                    "VALUES (:owner_id, :limit, :window, 1) "
                    "RETURNING owner_id, daily_limit_usd, window_hours, revision, updated_at"
                ),
                {"owner_id": owner_id, "limit": limit, "window": window_hours},
            )
        ).one()
        return _settings_row(inserted, cost_limits_enabled=enabled)

    current = _settings_row(row, cost_limits_enabled=enabled)
    if expected_revision is not None and current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=str(current.revision))
    updated = (
        await session.execute(
            text(
                "UPDATE roy_economy_settings "
                "SET daily_limit_usd = :limit, window_hours = :window, revision = revision + 1, "
                "updated_at = clock_timestamp() "
                "WHERE owner_id = :owner_id "
                "RETURNING owner_id, daily_limit_usd, window_hours, revision, updated_at"
            ),
            {"owner_id": owner_id, "limit": limit, "window": window_hours},
        )
    ).one()
    return _settings_row(updated, cost_limits_enabled=enabled)


async def record_usage(session: AsyncSession, records: Iterable[TokenRecord]) -> int:
    """Пишет факты в `roy_usage_ledger`; дубли `(source, event_key)` игнорируются."""
    inserted = 0
    for record in records:
        result = await session.execute(
            text(
                "INSERT INTO roy_usage_ledger "
                "(ledger_id, owner_id, job_id, wave_id, source, event_key, model, agent, "
                " tokens_in, tokens_out, cache_read, cost_usd, observed_at, reasoning) "
                "VALUES (:ledger_id, :owner_id, :job_id, :wave_id, :source, :event_key, :model, :agent, "
                " :tokens_in, :tokens_out, :cache_read, :cost_usd, :observed_at, :reasoning) "
                "ON CONFLICT (source, event_key) DO NOTHING"
            ),
            {
                "ledger_id": uuid.uuid4(),
                "owner_id": record.owner_id,
                "job_id": record.job_id,
                "wave_id": record.wave_id,
                "source": record.source,
                "event_key": record.event_key,
                "model": record.model,
                "agent": record.agent,
                "tokens_in": record.tokens_in,
                "tokens_out": record.tokens_out,
                "cache_read": record.cache_read,
                "cost_usd": record.cost_usd,
                "observed_at": record.observed_at,
                "reasoning": record.reasoning,
            },
        )
        inserted += result.rowcount or 0
    return inserted


async def _totals_where(session: AsyncSession, where: str, params: Mapping[str, Any]) -> UsageTotals:
    row = (
        await session.execute(
            text(
                "SELECT count(*) AS calls, "
                "coalesce(sum(tokens_in), 0) AS tokens_in, "
                "coalesce(sum(tokens_out), 0) AS tokens_out, "
                "coalesce(sum(cache_read), 0) AS cache_read, "
                "coalesce(sum(cost_usd), 0) AS known_cost_usd, "
                "count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_calls "
                f"FROM roy_usage_ledger WHERE {where}"
            ),
            params,
        )
    ).one()
    return UsageTotals(
        calls=int(row.calls),
        tokens_in=int(row.tokens_in),
        tokens_out=int(row.tokens_out),
        cache_read=int(row.cache_read),
        known_cost_usd=_money(row.known_cost_usd),
        unknown_calls=int(row.unknown_calls),
    )


async def job_usage(session: AsyncSession, job_id: uuid.UUID) -> UsageTotals:
    return await _totals_where(session, "job_id = :job_id", {"job_id": job_id})


async def daily_usage(
    session: AsyncSession,
    owner_id: uuid.UUID | None,
    *,
    now: datetime | None = None,
    window_hours: int = DEFAULT_WINDOW_HOURS,
) -> UsageTotals:
    moment = now or datetime.now(UTC)
    start = daily_window_start(moment, window_hours)
    if owner_id is None:
        return await _totals_where(session, "observed_at >= :start", {"start": start})
    return await _totals_where(
        session,
        "owner_id = :owner_id AND observed_at >= :start",
        {"owner_id": owner_id, "start": start},
    )


async def get_job_limit(session: AsyncSession, job_id: uuid.UUID) -> Decimal | None:
    """Лимит из `roy_job_specs` (1:1 к `tasks`). Нет строки/лимита — без лимита."""
    try:
        value = await session.scalar(
            text("SELECT budget_limit FROM roy_job_specs WHERE task_id = :job_id"), {"job_id": job_id}
        )
    except SQLAlchemyError as exc:  # таблицы ещё нет — это не повод подменять лимит нулём
        raise SwarmError(ErrorCode.dependency_unavailable, "Таблица лимитов задач недоступна.") from exc
    return _money(value) if value is not None else None


async def enforce_job_budget(
    session: AsyncSession,
    job_id: uuid.UUID,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
) -> BudgetStatus:
    limit = None if not await cost_limits_enabled(session) else await get_job_limit(session, job_id)
    spent = await job_usage(session, job_id)
    return assert_within_budget(
        spent.known_cost_usd,
        limit,
        additional_usd=additional_usd,
        unknown_calls=spent.unknown_calls,
        scope="задачи",
    )


async def enforce_start_budget(
    session: AsyncSession,
    job_id: uuid.UUID,
    owner_id: uuid.UUID,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Проверка перед запуском задачи: сначала лимит задачи, затем дневной лимит."""
    job = await enforce_job_budget(session, job_id, additional_usd=additional_usd)
    daily = await enforce_daily_budget(session, owner_id, additional_usd=additional_usd, now=now)
    return {"job": job.as_dict(), "daily": daily.as_dict()}


async def enforce_daily_budget(
    session: AsyncSession,
    owner_id: uuid.UUID,
    *,
    additional_usd: Decimal | int | str = Decimal(0),
    now: datetime | None = None,
) -> BudgetStatus:
    settings = await get_settings(session, owner_id)
    spent = await daily_usage(session, owner_id, now=now, window_hours=settings.window_hours)
    if not settings.cost_limits_enabled:
        return evaluate_budget(
            spent.known_cost_usd, None, additional_usd=additional_usd, unknown_calls=spent.unknown_calls
        )
    return assert_within_budget(
        spent.known_cost_usd,
        settings.daily_limit_usd,
        additional_usd=additional_usd,
        unknown_calls=spent.unknown_calls,
        scope="дневной",
    )


# ----------------------------------------------------------------------------------------------------------------------
# Отчёты по волне
# ----------------------------------------------------------------------------------------------------------------------


def report_by(records: Iterable[TokenRecord], attribute: str) -> list[dict[str, Any]]:
    """Группировка разобранных фактов по `agent`/`model`/`source`/`job_id`."""
    if attribute not in {"agent", "model", "source", "job_id"}:
        raise _invalid("attribute")
    groups: dict[str, list[TokenRecord]] = {}
    for record in records:
        key = getattr(record, attribute)
        label = str(key) if key is not None else "—"
        groups.setdefault(label, []).append(record)
    result = []
    for label, items in groups.items():
        summary = totals(items)
        result.append({"label": label, **summary.as_dict()})
    return sorted(result, key=lambda item: item["tokens_total"], reverse=True)


def wave_report_from_records(records: Iterable[TokenRecord]) -> dict[str, Any]:
    materialized = list(records)
    summary = totals(materialized)
    return {
        "totals": summary.as_dict(),
        "by_agent": report_by(materialized, "agent"),
        "by_model": report_by(materialized, "model"),
        "by_source": report_by(materialized, "source"),
        "by_job": report_by(materialized, "job_id"),
    }


async def wave_report(session: AsyncSession, wave_id: uuid.UUID) -> dict[str, Any]:
    """Отчёт по волне из `roy_usage_ledger` (без учёта unknown как нуля)."""
    summary = await _totals_where(session, "wave_id = :wave_id", {"wave_id": wave_id})

    async def grouped(column: str) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                text(
                    f"SELECT {column} AS label, count(*) AS calls, "
                    "coalesce(sum(tokens_in), 0) AS tokens_in, coalesce(sum(tokens_out), 0) AS tokens_out, "
                    "coalesce(sum(cache_read), 0) AS cache_read, coalesce(sum(cost_usd), 0) AS known_cost_usd, "
                    "count(*) FILTER (WHERE cost_usd IS NULL) AS unknown_calls "
                    f"FROM roy_usage_ledger WHERE wave_id = :wave_id GROUP BY {column}"
                ),
                {"wave_id": wave_id},
            )
        ).all()
        return sorted(
            (
                {
                    "label": str(row.label) if row.label is not None else "—",
                    "calls": int(row.calls),
                    "tokens_in": int(row.tokens_in),
                    "tokens_out": int(row.tokens_out),
                    "tokens_total": int(row.tokens_in) + int(row.tokens_out),
                    "cache_read": int(row.cache_read),
                    "known_cost_usd": str(_money(row.known_cost_usd)),
                    "unknown_calls": int(row.unknown_calls),
                }
                for row in rows
            ),
            key=lambda item: item["tokens_total"],
            reverse=True,
        )

    return {
        "wave_id": str(wave_id),
        "totals": summary.as_dict(),
        "by_job": await grouped("job_id"),
        "by_agent": await grouped("agent"),
        "by_model": await grouped("model"),
        "by_source": await grouped("source"),
    }