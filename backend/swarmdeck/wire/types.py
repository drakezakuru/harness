"""C0 Wire v0.2: примитивные типы и преобразования между DB и wire."""

from __future__ import annotations

import base64
import re
import uuid
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal, InvalidOperation, localcontext
from typing import Annotated

from pydantic import AfterValidator, Field, StrictInt, StrictStr

INT64_MAX = 9_223_372_036_854_775_807
COUNT_MAX = 9_007_199_254_740_991
MONEY_BOUND = Decimal(10) ** 12
_SCALE = Decimal(1).scaleb(-12)

_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NUM_RE = re.compile(r"0|[1-9][0-9]*")
_MONEY_RE = re.compile(r"(0|[1-9][0-9]*)(\.[0-9]{1,12})?")
_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_CURSOR_RE = re.compile(r"[A-Za-z0-9_-]+")


def _check_id(v: str) -> str:
    if _ID_RE.fullmatch(v) is None:
        raise ValueError("id")
    return v


def _check_num(v: str) -> str:
    if _NUM_RE.fullmatch(v) is None or int(v) > INT64_MAX:
        raise ValueError("revision")
    return v


def _check_money(v: str) -> str:
    if _MONEY_RE.fullmatch(v) is None or Decimal(v) >= MONEY_BOUND:
        raise ValueError("money")
    return v


def _check_time(v: str) -> str:
    if _TIME_RE.fullmatch(v) is None:
        raise ValueError("time")
    try:
        datetime.strptime(v, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as exc:
        raise ValueError("time") from exc
    return v


def _check_digest(v: str) -> str:
    if _DIGEST_RE.fullmatch(v) is None:
        raise ValueError("digest")
    return v


def _check_cursor(v: str) -> str:
    if not v or len(v) > 2048 or _CURSOR_RE.fullmatch(v) is None:
        raise ValueError("cursor")
    return v


ID = Annotated[StrictStr, AfterValidator(_check_id)]
Revision = Annotated[StrictStr, AfterValidator(_check_num)]
Epoch = Revision
Sequence = Revision
Count = Annotated[StrictInt, Field(ge=0, le=COUNT_MAX)]
Money = Annotated[StrictStr, AfterValidator(_check_money)]
DecimalQuantity = Money
Time = Annotated[StrictStr, AfterValidator(_check_time)]
Digest = Annotated[StrictStr, AfterValidator(_check_digest)]
Cursor = Annotated[StrictStr, AfterValidator(_check_cursor)]


def text_max(max_bytes: int):
    """`Text` с лимитом в UTF-8 байтах (лимит у каждого поля свой)."""

    def check(v: str) -> str:
        if len(v.encode("utf-8")) > max_bytes:
            raise ValueError("text_too_long")
        if "\x00" in v:  # PostgreSQL не хранит NUL: без проверки это был бы сбой базы (503), а не ошибка ввода
            raise ValueError("text_nul")
        return v

    return Annotated[StrictStr, AfterValidator(check)]


def new_id() -> str:
    return str(uuid.uuid4())


def rev_to_int(v: str) -> int:
    return int(_check_num(v))


def int_to_rev(n: int) -> str:
    if isinstance(n, bool) or n < 0 or n > INT64_MAX:
        raise ValueError("revision")
    return str(n)


def money_to_decimal(v: str) -> Decimal:
    return Decimal(_check_money(v))


def decimal_to_money(d: Decimal, *, round_up: bool = False) -> str:
    """Decimal → Money. Без `round_up` потеря точности — ошибка, с ним округляем вверх (резерв)."""
    if not isinstance(d, Decimal) or not d.is_finite() or d < 0:
        raise ValueError("money")
    with localcontext() as ctx:
        ctx.prec = 60
        q = d.quantize(_SCALE, rounding=ROUND_CEILING)
        if q != d and not round_up:
            raise ValueError("money_precision")
    if q >= MONEY_BOUND:
        raise ValueError("money")
    s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def format_time(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_time(v: str) -> datetime:
    return datetime.strptime(_check_time(v), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def encode_cursor(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def decode_cursor(v: str) -> bytes:
    _check_cursor(v)
    try:
        return base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
    except ValueError as exc:
        raise ValueError("cursor") from exc


__all__ = [
    "COUNT_MAX", "INT64_MAX", "MONEY_BOUND", "ID", "Count", "Cursor", "DecimalQuantity",
    "Digest", "Epoch", "InvalidOperation", "Money", "Revision", "Sequence", "Time",
    "decimal_to_money", "decode_cursor", "encode_cursor", "format_time", "int_to_rev",
    "money_to_decimal", "new_id", "parse_time", "rev_to_int", "text_max", "utc_now",
]
