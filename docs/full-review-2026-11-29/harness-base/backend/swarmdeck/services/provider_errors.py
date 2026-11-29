"""L8-QUOTA-CLASS: классы отказов провайдера отдельно от сетевых ошибок.

Квота (`quota_exhausted`) и авторизация (`auth_invalid`) — не «сеть моргнула»:
их нельзя ретраить вслепую и нельзя крутить ключ внутри того же провайдера.
Квота ждёт `reset_at` (из заголовков/тела ответа) или уходит на другой провайдер;
без reset-времени — экспоненциальный бэкофф с потолком. `rate_limited` — короткий
лимит запросов, он допускает ограниченный повтор после ожидания.

Синтетические сообщения (tool-attachments, служебные) не являются пользовательскими
запросами и не учитываются при оценке расхода запросной квоты.

Модуль ничего не пишет и не логирует: только разбор статуса/заголовков/тела и счёт.
Тело ошибки наружу не эхоится — класс и время, без значений ключей и адресов.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any

# Потолки ожидания: короткий лимит запросов — не дольше часа (как в шлюзе),
# квота может сбрасываться раз в сутки — держим реальный reset, но не дольше суток.
RATE_LIMIT_MAX_MS = 3_600_000
QUOTA_MAX_MS = 86_400_000
MIN_WAIT_MS = 1_000

# Экспоненциальный бэкофф, когда провайдер не назвал reset-время.
BACKOFF_BASE_MS = 1_000
BACKOFF_CAP_MS = 600_000


class ProviderErrorClass(StrEnum):
    quota_exhausted = "quota_exhausted"  # средства/квота ключа исчерпаны: ждать reset или другой провайдер
    auth_invalid = "auth_invalid"  # ключ не принят: не крутить ключи того же провайдера
    rate_limited = "rate_limited"  # короткий лимит частоты: повтор допустим после ожидания
    request_invalid = "request_invalid"  # отказ по существу запроса: другой источник не исправит
    network = "network"  # 5xx/таймаут/обрыв: временный сбой, повтор допустим
    provider_unavailable = "provider_unavailable"  # прочий отказ источника (политика/гео): источник жив


@dataclass(frozen=True)
class ProviderError:
    error_class: ProviderErrorClass
    retry_after_ms: int | None  # сколько ждать до следующей попытки; None — провайдер не назвал время
    reset_at: datetime | None  # момент сброса квоты/лимита, если разобран
    reason: str  # машинный признак разбора, без эха тела


_QUOTA_BODY_PATTERNS = (
    re.compile(r"\binsufficient[_ -]?quota\b", re.IGNORECASE),
    re.compile(r"\bquota[_ -]?(?:exceeded|exhausted|expired|reached)\b", re.IGNORECASE),
    re.compile(r"\bexceeded your (?:current )?quota\b", re.IGNORECASE),
    re.compile(r"\b(?:insufficient|out of|no more) credits?\b", re.IGNORECASE),
    re.compile(r"\bcredit balance\b[^\n]{0,60}\b(?:too low|insufficient|exhausted|empty)\b", re.IGNORECASE),
    re.compile(r"\b(?:billing|payment) (?:hard limit|required|details)\b", re.IGNORECASE),
    re.compile(r"\bresource[_ -]?exhausted\b", re.IGNORECASE),
    re.compile(r"\bfree (?:tier|trial) (?:limit|quota|expired)\b", re.IGNORECASE),
)

_AUTH_BODY_PATTERNS = (
    re.compile(r"\binvalid[_ -]?api[_ -]?key\b", re.IGNORECASE),
    re.compile(r"\bincorrect api key\b", re.IGNORECASE),
    re.compile(r"\bapi key (?:expired|revoked|disabled|not valid)\b", re.IGNORECASE),
    re.compile(r"\binvalid[_ -]?(?:token|x-api-key)\b", re.IGNORECASE),
    re.compile(r"\bauthentication[_ -]?(?:error|failed|failure)\b", re.IGNORECASE),
    re.compile(r"\bunauthorized\b", re.IGNORECASE),
    re.compile(r"\bno auth credentials\b", re.IGNORECASE),
    re.compile(r"\binvalid (?:access )?token\b", re.IGNORECASE),
)

# «try again in 20s», «please try again in 1m30s», «try again in 2 minutes»
_RETRY_IN_TEXT = re.compile(
    r"\btry again in\s+(\d+(?:\.\d+)?\s*(?:ms|milliseconds?|s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?)"
    r"(?:\s*\d+(?:\.\d+)?\s*(?:ms|milliseconds?|s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?))*)",
    re.IGNORECASE,
)
# «reset at 2026-11-20T12:00:00Z», «resets at ...», «quota will reset on ...»
_RESET_AT_TEXT = re.compile(
    r"\breset(?:s|ting)? (?:at|on|:)\s*(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)",
    re.IGNORECASE,
)
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?)", re.IGNORECASE)
_UNIT_MS = {
    "ms": 1.0, "millisecond": 1.0, "milliseconds": 1.0,
    "s": 1000.0, "sec": 1000.0, "secs": 1000.0, "second": 1000.0, "seconds": 1000.0,
    "m": 60_000.0, "min": 60_000.0, "mins": 60_000.0, "minute": 60_000.0, "minutes": 60_000.0,
    "h": 3_600_000.0, "hr": 3_600_000.0, "hrs": 3_600_000.0, "hour": 3_600_000.0, "hours": 3_600_000.0,
}


def _duration_to_ms(text: str) -> int | None:
    """`6s`, `120ms`, `1m30s`, `2 minutes` → миллисекунды; мусор → None."""
    parts = _DURATION_PART.findall(text)
    if not parts:
        return None
    total = 0.0
    for value, unit in parts:
        total += float(value) * _UNIT_MS[unit.lower()]
    return int(total)


def _headers_map(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    items = headers.items() if hasattr(headers, "items") else headers
    return {str(k).lower(): str(v) for k, v in items}


def _http_date_ms(value: str, now: datetime) -> int | None:
    try:
        return int((parsedate_to_datetime(value) - now).total_seconds() * 1000)
    except (TypeError, ValueError, IndexError):
        return None


def parse_reset_ms(headers: Any = None, body: str | bytes | None = None, *, now: datetime | None = None) -> int | None:
    """Reset-время из заголовков/тела → миллисекунды ожидания от `now`; не названо → None.

    Заголовки: `Retry-After` (секунды или HTTP-дата), `x-ratelimit-reset` (epoch-секунды
    или длительность), `x-ratelimit-reset-requests`/`x-ratelimit-reset-tokens` (длительности
    вида `6s`/`1m30s`), `anthropic-ratelimit-*-reset` (ISO-время). Тело: «try again in …»,
    «reset at …». Прошедший момент — минимальное ожидание, не отрицательное.
    """
    now = now or datetime.now(UTC)
    hdr = _headers_map(headers)
    candidates: list[int] = []

    retry_after = hdr.get("retry-after")
    if retry_after:
        value = retry_after.strip()
        try:
            candidates.append(int(float(value) * 1000))
        except ValueError:
            from_date = _http_date_ms(value, now)
            if from_date is not None:
                candidates.append(from_date)

    for name in ("x-ratelimit-reset", "x-ratelimit-reset-requests", "x-ratelimit-reset-tokens"):
        value = hdr.get(name)
        if not value:
            continue
        value = value.strip()
        duration = _duration_to_ms(value)
        if duration is not None:
            candidates.append(duration)
            continue
        try:
            number = float(value)
        except ValueError:
            continue
        # epoch-секунды (абсолютный момент) против относительных секунд: эпоха заведомо больше века в секундах
        candidates.append(int(number * 1000 - now.timestamp() * 1000) if number > 100_000_000 else int(number * 1000))

    for name, value in hdr.items():
        if name.startswith("anthropic-ratelimit-") and name.endswith("-reset") and value:
            try:
                moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                continue
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=UTC)
            candidates.append(int((moment - now).total_seconds() * 1000))

    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
    if text:
        match = _RETRY_IN_TEXT.search(text)
        if match:
            duration = _duration_to_ms(match.group(1))
            if duration is not None:
                candidates.append(duration)
        match = _RESET_AT_TEXT.search(text)
        if match:
            try:
                moment = datetime.fromisoformat(match.group(1).replace("Z", "+00:00"))
            except ValueError:
                moment = None
            if moment is not None:
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=UTC)
                candidates.append(int((moment - now).total_seconds() * 1000))

    positive = [ms for ms in candidates if ms > 0]
    if positive:
        return max(MIN_WAIT_MS, min(positive))
    return MIN_WAIT_MS if candidates else None


def exponential_backoff_ms(attempt: int, *, base_ms: int = BACKOFF_BASE_MS, cap_ms: int = BACKOFF_CAP_MS) -> int:
    """Экспоненциальный бэкофф с потолком для случая «reset не назван»: base * 2^attempt, не выше cap."""
    if attempt < 0:
        raise ValueError("attempt")
    return min(cap_ms, base_ms * (2 ** min(attempt, 30)))


def _body_text(body: str | bytes | None) -> str:
    if isinstance(body, bytes):
        return body[:65_536].decode("utf-8", "replace")
    return (body or "")[:65_536]


def classify_provider_error(
    status: int, headers: Any = None, body: str | bytes | None = None, *, now: datetime | None = None
) -> ProviderError:
    """HTTP-ответ провайдера → класс отказа и время ожидания.

    Квота распознаётся по 402 и по маркерам тела при 429 (`insufficient_quota`, кредиты,
    billing): это не короткий лимит частоты, ретраить до reset нельзя. Авторизация — 401
    и 403 с маркерами ключа; 403 без них (политика/гео) ключ мёртвым не объявляет.
    """
    now = now or datetime.now(UTC)
    text = _body_text(body)
    quota_hit = any(p.search(text) for p in _QUOTA_BODY_PATTERNS)
    auth_hit = any(p.search(text) for p in _AUTH_BODY_PATTERNS)
    reset_ms = parse_reset_ms(headers, text, now=now)

    if status == 402 or (status == 429 and quota_hit):
        wait = None if reset_ms is None else max(MIN_WAIT_MS, min(reset_ms, QUOTA_MAX_MS))
        return ProviderError(
            ProviderErrorClass.quota_exhausted, wait,
            None if wait is None else now + timedelta(milliseconds=wait), "quota_markers" if quota_hit else "http_402",
        )
    if status == 429:
        wait = None if reset_ms is None else max(MIN_WAIT_MS, min(reset_ms, RATE_LIMIT_MAX_MS))
        return ProviderError(
            ProviderErrorClass.rate_limited, wait,
            None if wait is None else now + timedelta(milliseconds=wait), "http_429",
        )
    if status == 401 or (status == 403 and auth_hit):
        return ProviderError(ProviderErrorClass.auth_invalid, None, None, "http_401" if status == 401 else "auth_markers")
    if status in (400, 404, 413, 422):
        return ProviderError(ProviderErrorClass.request_invalid, None, None, f"http_{status}")
    if status == 403:
        return ProviderError(ProviderErrorClass.provider_unavailable, None, None, "http_403")
    if status == 408 or status >= 500:
        return ProviderError(ProviderErrorClass.network, None, None, f"http_{status}")
    return ProviderError(ProviderErrorClass.provider_unavailable, None, None, f"http_{status}")


# ---- синтетические сообщения ------------------------------------------------------------------------

SYNTHETIC_NAMES = frozenset({"tool_attachment", "tool-attachment", "service", "system_notice"})
_ATTACHMENT_PREFIXES = ("<tool-attachment>", "[tool-attachment]")


def is_synthetic_message(message: Mapping[str, Any]) -> bool:
    """Служебное сообщение, а не пользовательский запрос: роль tool/system, явный флаг
    `synthetic`, служебное имя или тело tool-attachment."""
    if not isinstance(message, Mapping):
        return False
    if message.get("role") in ("tool", "system"):
        return True
    if message.get("synthetic") is True:
        return True
    name = message.get("name")
    if isinstance(name, str) and name.strip().lower() in SYNTHETIC_NAMES:
        return True
    content = message.get("content")
    if isinstance(content, str) and content.lstrip().lower().startswith(_ATTACHMENT_PREFIXES):
        return True
    return False


def count_user_requests(messages: Iterable[Mapping[str, Any]] | None) -> int:
    """Пользовательские запросы для оценки расхода квоты: только настоящие user-ходы.
    Tool-attachments и служебные сообщения запросами не считаются."""
    return sum(
        1
        for m in messages or ()
        if isinstance(m, Mapping) and m.get("role") == "user" and not is_synthetic_message(m)
    )


# ---- хвост лога агента --------------------------------------------------------------------------------

_QUOTA_LOG_PATTERNS = _QUOTA_BODY_PATTERNS + (
    re.compile(r"\b402\b[^\n]{0,80}\b(?:payment|quota|credit|billing)\b", re.IGNORECASE),
    re.compile(r"\b(?:payment|quota|credit|billing)\b[^\n]{0,80}\b402\b", re.IGNORECASE),
)
_AUTH_LOG_PATTERNS = _AUTH_BODY_PATTERNS + (
    re.compile(r"\b401\b[^\n]{0,80}\b(?:unauthorized|auth|api key|token|key)\b", re.IGNORECASE),
    re.compile(r"\b(?:unauthorized|auth|api key|token|key)\b[^\n]{0,80}\b401\b", re.IGNORECASE),
)


def classify_provider_log(log_tail: str | None) -> ProviderErrorClass | None:
    """Квота/авторизация в хвосте лога агента → класс; прочее (включая 429/rate limit)
    сюда не входит: короткий лимит частоты не требует смены провайдера."""
    if not log_tail:
        return None
    if any(p.search(log_tail) for p in _QUOTA_LOG_PATTERNS):
        return ProviderErrorClass.quota_exhausted
    if any(p.search(log_tail) for p in _AUTH_LOG_PATTERNS):
        return ProviderErrorClass.auth_invalid
    return None
