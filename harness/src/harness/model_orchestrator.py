"""Оценка сложности для выбора модели подзадачи, typed cooldowns и бесшовный failover (`H08-S09-05`)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from .model import Model, ModelError, ModelReply, ModelUnavailable, StreamStartBuffer


class Complexity(str, Enum):
    """Оценка сложности подзадачи, которую выдаёт оркестратор (или эвристика)."""

    TRIVIAL = "trivial"
    MODERATE = "moderate"
    COMPLEX = "complex"


_TRIAL_HINTS = (
    "typo", "format", "rename", "boilerplate", "docstring", "comment", "copy",
    "опечатк", "формат", "переимен", "шаблон", "коммент", "тривиальн", "копиров",
)
_COMPLEX_HINTS = (
    "architecture", "algorithm", "redesign", "re-architect", "distributed", "concurrency",
    "архитектур", "алгоритм", "перепроектирова", "распределён", "многопоточ", "ревью",
    "review", "сложн", "критич", "безопасност",
)


def estimate_complexity(
    description: str,
    *,
    declared: Complexity | None = None,
    estimated_tokens: int = 0,
) -> Complexity:
    """Эвристика сложности. Явно объявленная оркестратором сложность имеет приоритет; иначе —
    ключевые слова и размер подзадачи. Архитектура/алгоритм/ревью → сильная, бойлерплейт → слабая."""
    if declared is not None:
        if not isinstance(declared, Complexity):
            raise ValueError("invalid complexity")
        return declared
    text = (description or "").lower()
    if any(hint in text for hint in _COMPLEX_HINTS):
        return Complexity.COMPLEX
    if any(hint in text for hint in _TRIAL_HINTS):
        return Complexity.TRIVIAL
    if estimated_tokens >= 2000:
        return Complexity.COMPLEX
    if 0 < estimated_tokens <= 200:
        return Complexity.TRIVIAL
    return Complexity.MODERATE


# H08-S09-05: typed provider cooldowns + buffered-start failover orchestration.
AUTH_COOLDOWN_S: float = 6 * 3600.0  # 21600s (6 hours) per provider
RATE_LIMIT_COOLDOWN_S: float = 60.0  # 60s default rate-limit cooldown


class CooldownKind(str, Enum):
    AUTH = "auth"
    DAILY_CAP = "daily_cap"
    RATE_LIMIT = "rate_limit"


def seconds_until_next_utc_midnight(now_epoch_s: float) -> float:
    """Return positive seconds from `now_epoch_s` until the next `00:00:00 UTC`."""
    now_dt = datetime.fromtimestamp(float(now_epoch_s), tz=timezone.utc)
    next_midnight = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1.0, (next_midnight - now_dt).total_seconds())


@dataclass(frozen=True)
class CooldownEntry:
    provider: str
    kind: CooldownKind
    started_at: float
    until: float
    reason: str = ""

    def remaining_s(self, now: float) -> float:
        return max(0.0, self.until - now)

    def active(self, now: float) -> bool:
        return now < self.until


class ProviderCooldownTracker:
    """Per-provider typed cooldowns (`auth` 6h, `daily_cap` next 00:00 UTC, `rate_limit` 60s).

    Accepts an injectable epoch-seconds `clock` for deterministic tests.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._cooldowns: dict[str, CooldownEntry] = {}

    def _now(self) -> float:
        return float(self._clock())

    def record(
        self,
        provider: str,
        kind: CooldownKind | str,
        *,
        reason: str = "",
        retry_after_s: float | None = None,
    ) -> CooldownEntry:
        ck = kind if isinstance(kind, CooldownKind) else CooldownKind(kind)
        now = self._now()
        if ck is CooldownKind.AUTH:
            duration = AUTH_COOLDOWN_S
        elif ck is CooldownKind.DAILY_CAP:
            duration = seconds_until_next_utc_midnight(now)
        elif ck is CooldownKind.RATE_LIMIT:
            duration = RATE_LIMIT_COOLDOWN_S if retry_after_s is None else max(0.0, float(retry_after_s))
        else:
            raise ValueError(f"unknown cooldown kind: {kind!r}")
        entry = CooldownEntry(
            provider=provider,
            kind=ck,
            started_at=now,
            until=now + duration,
            reason=reason,
        )
        with self._lock:
            existing = self._cooldowns.get(provider)
            if existing is not None and existing.active(now) and existing.until > entry.until:
                return existing
            self._cooldowns[provider] = entry
        return entry

    def get(self, provider: str) -> CooldownEntry | None:
        now = self._now()
        with self._lock:
            entry = self._cooldowns.get(provider)
            if entry is None:
                return None
            if not entry.active(now):
                self._cooldowns.pop(provider, None)
                return None
            return entry

    def is_cooling_down(self, provider: str) -> bool:
        return self.get(provider) is not None

    def remaining_s(self, provider: str) -> float:
        entry = self.get(provider)
        return 0.0 if entry is None else entry.remaining_s(self._now())

    def clear(self, provider: str | None = None) -> None:
        with self._lock:
            if provider is None:
                self._cooldowns.clear()
            else:
                self._cooldowns.pop(provider, None)

    def active_cooldowns(self) -> dict[str, CooldownEntry]:
        now = self._now()
        with self._lock:
            expired = [p for p, entry in self._cooldowns.items() if not entry.active(now)]
            for p in expired:
                self._cooldowns.pop(p, None)
            return dict(self._cooldowns)

    @staticmethod
    def classify_failure(exc: BaseException) -> CooldownKind | None:
        if not isinstance(exc, ModelUnavailable):
            return None
        if exc.kind == "access_denied" or exc.status in (401, 403):
            return CooldownKind.AUTH
        if exc.kind == "quota_exhausted":
            return CooldownKind.DAILY_CAP
        if exc.kind in {"rate_limited", "http_429"} or exc.status == 429:
            return CooldownKind.RATE_LIMIT
        return None


@dataclass(frozen=True)
class FailoverCandidate:
    provider_id: str
    model: Model
    model_name: str = ""


class FailoverOrchestrator:
    """Multi-provider/key failover with typed cooldowns and buffered `start` event (`H08-S09-05`).

    When only a single candidate is configured (no failover), a failure such as HTTP 502
    propagates immediately with zero implicit retries (preserving B29).
    """

    def __init__(
        self,
        candidates: Sequence[FailoverCandidate],
        *,
        cooldowns: ProviderCooldownTracker | None = None,
        on_stream_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        if not candidates:
            raise ValueError("at least one provider candidate is required")
        self._candidates = tuple(candidates)
        self.cooldowns = cooldowns or ProviderCooldownTracker()
        self._on_stream_event = on_stream_event

    def complete(self, messages: list[dict[str, str]]) -> tuple[FailoverCandidate, ModelReply]:
        buf = StreamStartBuffer(self._on_stream_event) if self._on_stream_event is not None else None
        last_exc: ModelError | None = None
        attempted = 0
        for candidate in self._candidates:
            if self.cooldowns.is_cooling_down(candidate.provider_id):
                continue
            attempted += 1
            if buf is not None:
                buf.buffer_start({
                    "event": "start",
                    "provider": candidate.provider_id,
                    "model": candidate.model_name,
                })
            try:
                reply = candidate.model.complete(messages)
            except ModelUnavailable as exc:
                if buf is not None and not buf.started:
                    buf.discard()
                ck = self.cooldowns.classify_failure(exc)
                if ck is not None:
                    self.cooldowns.record(
                        candidate.provider_id,
                        ck,
                        reason=str(exc),
                        retry_after_s=exc.retry_after_s if ck is CooldownKind.RATE_LIMIT else None,
                    )
                last_exc = exc
                # S135-16 / B29: never failover after partial stream output or when no failover candidates remain.
                if exc.kind == "stream_partial" or len(self._candidates) == 1:
                    raise
                continue
            except ModelError as exc:
                if buf is not None and not buf.started:
                    buf.discard()
                last_exc = exc
                if len(self._candidates) == 1:
                    raise
                continue
            if buf is not None and not buf.started and reply.text:
                buf.emit_chunk({
                    "event": "chunk",
                    "delta": reply.text,
                    "provider": candidate.provider_id,
                    "model": candidate.model_name,
                })
                buf.emit_end({
                    "event": "end",
                    "provider": candidate.provider_id,
                    "model": candidate.model_name,
                    "finish_reason": reply.finish_reason,
                })
            return candidate, reply
        if last_exc is not None:
            raise last_exc
        raise ModelError("all provider candidates are cooling down")
