"""Клиент модели (OpenAI-совместимый /chat/completions) и стоимость вызова."""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

from .config import MODEL_KEY, ModelConfig, read_secret_file, resolve_secret_ref
from .images import wire_messages

LOGGER = logging.getLogger(__name__)


class ModelError(RuntimeError):
    pass


def _exception_status_text(value: object) -> str | None:
    if value is None:
        return None
    return f"HTTP {value}" if type(value) is int and 100 <= value <= 599 else "HTTP invalid"


def _exception_retry_after_text(value: object) -> str | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        return "Retry-After invalid"
    if type(value) is int and value.bit_length() > 1024:
        return "Retry-After out_of_range"
    try:
        # Only exact numeric builtins reach formatting; adversarial __format__ or
        # giant-int coercion cannot escape as an untyped diagnostic failure.
        return f"Retry-After {value:g}s"
    except (OverflowError, TypeError, ValueError):
        return "Retry-After out_of_range"


class ModelDeadline(ModelError):
    """The request did not complete within the job's remaining window."""


class ModelUnavailable(ModelError):
    def __init__(
        self, *, usage_uncertain: bool, status: int | None = None, reason: str = "",
        kind: str = "model_unavailable", retry_after_s: float | None = None, model: str | None = None,
    ) -> None:
        parts = [kind if type(kind) is str else "unknown"]
        status_text = _exception_status_text(status)
        if status_text is not None:
            parts.append(status_text)
        retry_after_text = _exception_retry_after_text(retry_after_s)
        if retry_after_text is not None:
            parts.append(retry_after_text)
        if type(model) is str and model:
            parts.append(f"Model ID {model}")
        reason_text = reason if type(reason) is str else ""
        if reason_text:
            parts.append(reason_text)
        uncertain_for_text = usage_uncertain if type(usage_uncertain) is bool else True
        if uncertain_for_text and "usage_uncertain" not in reason_text:
            parts.append("usage_uncertain")
        super().__init__(", ".join(parts))
        self.usage_uncertain = usage_uncertain
        self.status = status
        self.kind = kind
        self.retry_after_s = retry_after_s
        self.reason = reason
        self.model = model

    @property
    def fallback_allowed(self) -> bool:
        # S135-16: a stream that already delivered content must not be replayed on
        # another route either — that would duplicate a half-consumed answer.
        return self.kind not in {"access_denied", "not_found", "http_error", "stream_partial"}

    @property
    def retryable(self) -> bool:
        return self.fallback_allowed and self.kind != "quota_exhausted"

    def strict_budget_error(self) -> ModelUnavailable:
        return ModelUnavailable(usage_uncertain=True, status=self.status, kind=self.kind,
                                retry_after_s=self.retry_after_s, model=self.model,
                                reason="usage_uncertain — повтор запрещён при строгом бюджете")

    def with_usage_uncertainty(self, uncertain: bool) -> ModelUnavailable:
        if uncertain and not self.usage_uncertain:
            return ModelUnavailable(usage_uncertain=True, status=self.status, kind=self.kind,
                                    retry_after_s=self.retry_after_s, reason=self.reason, model=self.model)
        return self


class ProviderCallLimit(ModelUnavailable):
    """A precise pre-transport denial; never retryable or fallback-eligible."""

    def __init__(self, receipt: dict[str, Any]) -> None:
        self.code = "provider_call_limit"
        self.receipt = dict(receipt)
        role = receipt["role"]
        super().__init__(usage_uncertain=False, kind=self.code,
                         reason=f"{role} allocation {receipt['reserved_attempts']}/{receipt['limit']}")

    @property
    def fallback_allowed(self) -> bool:
        return False

    @property
    def retryable(self) -> bool:
        return False

    def with_usage_uncertainty(self, uncertain: bool) -> ModelUnavailable:
        # Earlier route failures may have uncertain usage. This denial itself is
        # transport-certain and must retain its concrete type through fallback.
        return self

    def strict_budget_error(self) -> ModelUnavailable:
        return self


@dataclass(frozen=True)
class ProviderCallEntitlement:
    """Immutable trusted allocation for one builder or one fresh reviewer."""

    role: str
    limit: int

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.role) is None:
            raise ValueError("provider_call_role:invalid")
        if type(self.limit) is not int or not 1 <= self.limit <= 1000:
            raise ValueError("provider_call_limit:invalid")

    def create(self, *, receipt_path: str | Path | None = None) -> ProviderCallBudget:
        return ProviderCallBudget(self, receipt_path=receipt_path)


class ProviderCallBudget:
    """Process-local atomic reservations shared by all routes in exactly one role.

    The lock covers integer transitions and serialized private receipt
    publication, never provider transport I/O. A successful reservation is
    intentionally never refunded. This object is not serializable: copying it
    to another process could create an unauthorized refill, so trusted
    factories create a fresh child-local object from the immutable entitlement
    instead. It provides no distributed/machine quota.
    """

    def __init__(self, entitlement: ProviderCallEntitlement, *, receipt_path: str | Path | None = None) -> None:
        if type(entitlement) is not ProviderCallEntitlement:
            raise TypeError("provider_call_entitlement:invalid")
        self.entitlement = entitlement
        self._lock = threading.Lock()
        self._reserved = 0
        self._started = 0
        self._completed = 0
        self._blocked = 0
        if receipt_path is None:
            self._receipt_path = None
        else:
            path = Path(receipt_path)
            if not path.is_absolute():
                raise ValueError("provider_call_receipt_path:absolute_required")
            self._receipt_path = path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._lock:
                self._write(self._snapshot_locked())

    def __getstate__(self):
        raise TypeError("provider_call_budget:not_serializable")

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "format": "nextgen.provider-call-allocation.v1",
            "scope": "process-local",
            "role": self.entitlement.role,
            "limit": self.entitlement.limit,
            "reserved_attempts": self._reserved,
            "transport_started": self._started,
            "transport_completed": self._completed,
            "transport_incomplete": self._started - self._completed,
            "blocked_attempts": self._blocked,
            "exhaustion_count": self._blocked,
            "remaining_allocation": self.entitlement.limit - self._reserved,
        }

    def receipt(self) -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _write(self, snapshot: dict[str, Any]) -> None:
        """Publish one canonical snapshot; the caller must hold ``self._lock``."""
        if self._receipt_path is None:
            return
        from .atomic_write import atomic_write_text
        atomic_write_text(self._receipt_path, json.dumps(snapshot, ensure_ascii=True,
                         sort_keys=True, separators=(",", ":")), mode=0o600)

    def _deny(self) -> None:
        with self._lock:
            self._blocked += 1
            snapshot = self._snapshot_locked()
            self._write(snapshot)
        raise ProviderCallLimit(snapshot)

    def ensure_available(self) -> None:
        with self._lock:
            denied = self._reserved >= self.entitlement.limit
        if denied:
            self._deny()

    def reserve(self) -> int:
        """Reserve without refund and return this request's stable ordinal."""
        with self._lock:
            if self._reserved >= self.entitlement.limit:
                denied = True
                snapshot = None
            else:
                self._reserved += 1
                denied = False
                snapshot = self._snapshot_locked()
                self._write(snapshot)
        if denied:
            self._deny()
        assert snapshot is not None
        return snapshot["reserved_attempts"]

    def transport_started(self) -> None:
        with self._lock:
            self._started += 1
            snapshot = self._snapshot_locked()
            self._write(snapshot)

    def transport_completed(self) -> None:
        with self._lock:
            self._completed += 1
            snapshot = self._snapshot_locked()
            self._write(snapshot)


class _ProviderCallResponse:
    """Transparent response wrapper; only a clean full context exit is complete."""

    def __init__(self, response: Any, budget: ProviderCallBudget) -> None:
        self._response = response
        self._active = response
        self._budget = budget

    def __enter__(self) -> _ProviderCallResponse:
        try:
            self._active = self._response.__enter__()
        except BaseException:
            self._response.close()
            raise
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        result = self._response.__exit__(exc_type, exc_value, traceback)
        if exc_type is None:
            self._budget.transport_completed()
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._active, name)

    def __iter__(self):
        return iter(self._active)


def validate_provider_call_receipt(value: Any, *, expected_role: str | None = None) -> dict[str, Any]:
    """Strictly validate a bounded, redacted receipt without provider payload data."""
    keys = {"format", "scope", "role", "limit", "reserved_attempts", "transport_started",
            "transport_completed", "transport_incomplete", "blocked_attempts", "exhaustion_count",
            "remaining_allocation"}
    if not isinstance(value, dict) or set(value) != keys \
            or value.get("format") != "nextgen.provider-call-allocation.v1" or value.get("scope") != "process-local":
        raise ValueError("provider_call_receipt:schema")
    role = value.get("role")
    if not isinstance(role, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", role) is None \
            or expected_role is not None and role != expected_role:
        raise ValueError("provider_call_receipt:role")
    for name in keys - {"format", "scope", "role"}:
        if type(value.get(name)) is not int or value[name] < 0:
            raise ValueError("provider_call_receipt:counter")
    if not 1 <= value["limit"] <= 1000 \
            or value["transport_completed"] > value["transport_started"] \
            or value["transport_started"] > value["reserved_attempts"] \
            or value["reserved_attempts"] > value["limit"] \
            or value["transport_incomplete"] != value["transport_started"] - value["transport_completed"] \
            or value["blocked_attempts"] != value["exhaustion_count"] \
            or value["remaining_allocation"] != value["limit"] - value["reserved_attempts"]:
        raise ValueError("provider_call_receipt:inconsistent")
    return dict(value)


# Mirrors nextgen_transport_failure.MAX_RETRY_AFTER_SECONDS (7 days) so an
# absurd millisecond header can never create an unbounded delay or overflow.
_MAX_RETRY_AFTER_MS = 7 * 24 * 60 * 60 * 1000


def _retry_after(value: str | None) -> float | None:
    if not isinstance(value, str) or not value or len(value) > 80:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
        if when.utcoffset() is not None:
            return max(0.0, when.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _retry_after_ms(value: str | None) -> float | None:
    """Bounded ASCII decimal milliseconds converted to seconds; invalid is None.

    Only local parsing is used. Whitespace and leading zeroes are tolerated,
    arbitrary digits are rejected by string bounds before any integer
    conversion, and the result shares the 7-day observation bound.
    """
    if not isinstance(value, str) or not value or len(value) > 80:
        return None
    text = value.strip()
    if not text or not text.isascii() or not text.isdecimal():
        return None
    digits = text.lstrip("0") or "0"
    limit = str(_MAX_RETRY_AFTER_MS)
    if len(digits) > len(limit) or len(digits) == len(limit) and digits > limit:
        return None
    return int(digits) / 1000.0


def _header_value(headers: Any, name: str) -> str | None:
    """Pure case-insensitive lookup over header mapping items.

    HTTPMessage and ordinary dictionaries both expose ``items()``; compare
    exact string keys case-insensitively instead of assuming normalized names
    or string-only mappings, and return only string values.
    """
    if not headers:
        return None
    items = getattr(headers, "items", None)
    if callable(items):
        target = name.lower()
        for key, value in items():
            if type(key) is str and isinstance(value, str) and key.lower() == target:
                return value
        return None
    get = getattr(headers, "get", None)
    if callable(get):
        value = get(name)
        if isinstance(value, str):
            return value
    return None


def _retry_after_from_headers(headers: Any) -> float | None:
    """Keep valid standard Retry-After precedence, else bounded Retry-After-Ms."""
    if not headers:
        return None
    standard = _retry_after(_header_value(headers, "Retry-After"))
    if standard is not None:
        return standard
    return _retry_after_ms(_header_value(headers, "Retry-After-Ms"))


def _provider_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for field, code in (("error", "code"), ("base_resp", "status_code")):
        node = payload.get(field)
        if isinstance(node, dict) and type(node.get(code)) in (str, int):
            return str(node[code])
    return ""


def _provider_failure(error: urllib.error.HTTPError, model: str) -> ModelUnavailable:
    status = error.code
    retry_after = _retry_after_from_headers(error.headers)
    code = ""
    try:
        if status == 429 and error.fp is not None:
            code = _provider_code(json.loads(error.read(16384)))
    except (HTTPException, OSError, ValueError, TypeError):
        pass
    finally:
        error.close()
    if status in (401, 403):
        kind = "access_denied"
    elif status == 404:
        kind = "not_found"
    elif status == 429:
        if code in {"2056", "insufficient_quota"}:
            kind = "quota_exhausted"
        elif code == "rate_limit_exceeded" or retry_after is not None:
            kind = "rate_limited"
        else:
            kind = "http_429"
    elif 500 <= status <= 599:
        kind = "server_error"
    else:
        kind = "http_error"
    return ModelUnavailable(usage_uncertain=status >= 500, status=status, kind=kind,
                            retry_after_s=retry_after, model=model if kind == "quota_exhausted" else None)


def _retry_delay(failure: ModelUnavailable, delay: float, remaining: float) -> float | None:
    if not failure.retryable or remaining <= 0:
        return None
    if failure.retry_after_s is not None:
        delay = failure.retry_after_s
    return delay if delay < remaining else None


def _backoff_delay(failure: ModelUnavailable, attempt: int, base: float, remaining: float,
                   jitter: Callable[[float, float], float]) -> float | None:
    """S138-07: exponential backoff with jitter, bounded by the remaining window.

    Retry-After from the provider wins over the computed backoff. A non-retryable
    failure or an exhausted window returns None (the caller re-raises).
    """
    if not failure.retryable or remaining <= 0:
        return None
    if failure.retry_after_s is not None:
        delay = failure.retry_after_s
    else:
        delay = min(base * (2 ** max(attempt - 1, 0)), 60.0) * jitter(0.8, 1.2)
    return delay if delay < remaining else None


def _pause(delay: float, sleep: Callable[[float], None], clock: Callable[[], float],
           cancelled: Callable[[], bool] | None) -> bool:
    if cancelled is None:
        sleep(delay)
        return True
    end = clock() + delay
    while not cancelled():
        remaining = end - clock()
        if remaining <= 0:
            return True
        sleep(min(remaining, 0.1))
    return False


@dataclass(frozen=True)
class ModelCatalog:
    reachable: bool
    state: str
    detail: str
    retry_after_s: float | None = None

    @property
    def retryable(self) -> bool:
        return self.state not in {"access_denied", "not_found", "quota_exhausted", "http_error"}


@dataclass(frozen=True)
class GenerationProbe:
    ok: bool
    detail: str
    # Sanitized transport diagnostics; never opaque exception/model text.
    code: str = ""
    http_status: int | None = None
    retry_after_s: float | None = None
    usage_uncertain: bool | None = None


@dataclass(frozen=True)
class ModelReply:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    # False: сервер не сообщил расход; нули в токенах означают «неизвестно», а не «бесплатно».
    usage_known: bool = True
    model_cost_usd: float | None = None
    used_fallback: bool = False
    # Provider finish reason ("stop", "length", ...) for protocol diagnostics.
    finish_reason: str | None = None
    # S132-03: provider response id (when the provider returns one) for K2 journal rows.
    response_id: str | None = None
    # S135-16: a streamed reply is retried only while no content part has arrived.
    # After the first part a retry would replay a half-consumed answer, so the
    # stream is not re-requested; the cycle sees a non-retryable failure instead.
    streamed: bool = False
    content_parts: int = 0
    # S134-11: distinguish "reasoning ate the output limit" from a truly empty cut.
    had_reasoning: bool = False


class Model(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> ModelReply: ...

    def check(self) -> bool:
        """Доступна ли модель (запуск без неё — код 2)."""
        ...


def cost_usd(cfg: ModelConfig, reply: ModelReply) -> float:
    if reply.model_cost_usd is not None:
        return reply.model_cost_usd
    return (reply.input_tokens * cfg.input_usd_per_mtok + reply.output_tokens * cfg.output_usd_per_mtok) / 1_000_000


# H08-S08-12: host-only custom gateway headers; never passed to agent child process env.
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,127}\Z")
GATEWAY_HEADER_ENV_PREFIXES: tuple[str, ...] = (
    "SQWIDIX_GATEWAY_HEADER_",
    "SQWIDIX_PROVIDER_HEADER_",
    "OPENAI_CUSTOM_HEADERS",
)
GATEWAY_HEADER_ENV_KEYS: frozenset[str] = frozenset({
    "SQWIDIX_GATEWAY_HEADERS",
    "SQWIDIX_PROVIDER_HEADERS",
    "OPENAI_EXTRA_HEADERS",
})


def validate_gateway_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    """Validate and copy custom gateway HTTP headers for host-only transport injection."""
    if not headers:
        return {}
    if not isinstance(headers, Mapping):
        raise ValueError("gateway_headers must be a mapping of header name to string value")
    cleaned: dict[str, str] = {}
    for raw_name, raw_val in headers.items():
        if not isinstance(raw_name, str) or not isinstance(raw_val, str):
            raise ValueError("gateway header names and values must be strings")
        name = raw_name.strip()
        if not name or not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid gateway header name: {raw_name!r}")
        if any(ch in raw_val for ch in ("\r", "\n", "\x00")):
            raise ValueError(f"invalid control character in gateway header {name!r}")
        cleaned[name] = raw_val
    return cleaned


def build_host_transport_headers(
    base_headers: Mapping[str, str] | None = None,
    gateway_headers: Mapping[str, str] | None = None,
    *,
    api_key: str = "",
) -> dict[str, str]:
    """Assemble outbound HTTP transport headers strictly inside the host layer."""
    out: dict[str, str] = {"Content-Type": "application/json"}
    if base_headers:
        out.update(base_headers)
    if gateway_headers:
        out.update(validate_gateway_headers(gateway_headers))
    if api_key and not any(k.lower() == "authorization" for k in out):
        out["Authorization"] = f"Bearer {api_key}"
    return out


def strip_gateway_headers_from_env(
    env: Mapping[str, str],
    *,
    extra_header_names: Iterable[str] = (),
) -> dict[str, str]:
    """Strip any custom gateway header variables before spawning an agent child process (`H08-S08-12`)."""
    blocked_exact = {k.upper() for k in GATEWAY_HEADER_ENV_KEYS}
    blocked_prefixes = tuple(p.upper() for p in GATEWAY_HEADER_ENV_PREFIXES)
    for name in extra_header_names:
        if not isinstance(name, str) or not name.strip():
            continue
        norm = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
        if norm:
            blocked_exact.add(norm)
            blocked_exact.add(f"SQWIDIX_GATEWAY_HEADER_{norm}")
            blocked_exact.add(f"HTTP_{norm}")
    cleaned: dict[str, str] = {}
    for key, val in env.items():
        upper = key.upper()
        if upper in blocked_exact or any(upper.startswith(prefix) for prefix in blocked_prefixes):
            continue
        cleaned[key] = val
    return cleaned


class StreamStartBuffer:
    """Buffer a streaming `start` event until the first real response chunk arrives (`H08-S09-05`).

    If a provider fails before emitting its first real chunk, `discard()` drops the
    buffered `start` so failover to another provider/key emits a single seamless `start`.
    """

    def __init__(self, sink: Callable[[dict[str, Any]], None]) -> None:
        self._sink = sink
        self._pending_start: dict[str, Any] | None = None
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    @property
    def has_buffered_start(self) -> bool:
        return self._pending_start is not None

    def buffer_start(self, event: dict[str, Any]) -> None:
        if not self._started:
            self._pending_start = dict(event)

    def emit_chunk(self, event: dict[str, Any]) -> None:
        if not self._started:
            if self._pending_start is not None:
                start_ev = self._pending_start
                self._pending_start = None
                self._started = True
                self._sink(start_ev)
            else:
                self._started = True
        self._sink(event)

    def emit_end(self, event: dict[str, Any]) -> None:
        if self._started:
            self._sink(event)
        else:
            self._pending_start = None

    def discard(self) -> None:
        self._pending_start = None


class HttpModel:
    """OpenAI-compatible HTTP transport, with optional bounded wait window."""

    def __init__(
        self,
        cfg: ModelConfig,
        *,
        wait_window_s: float = 0.0,
        retry_delay_s: float = 1.0,
        retry_max: int = 5,
        retry_base_s: float = 1.0,
        jitter: Callable[[float, float], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        on_wait: Callable[[int, float, str], None] | None = None,
        gateway_headers: Mapping[str, str] | None = None,
        on_stream_event: Callable[[dict[str, Any]], None] | None = None,
        provider_call_budget: ProviderCallBudget | None = None,
    ) -> None:
        self._cfg = cfg
        self.check_error: str | None = None
        self.catalog: ModelCatalog | None = None
        self._key = ""
        if cfg.key_file:
            self._key = resolve_secret_ref(cfg.key_file, required_key=MODEL_KEY)
        self._gateway_headers = validate_gateway_headers(gateway_headers)
        self._on_stream_event = on_stream_event
        self._wait_window_s = max(0.0, float(wait_window_s))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._retry_max = max(0, int(retry_max))
        self._retry_base_s = max(0.0, float(retry_base_s))
        self._jitter = jitter if jitter is not None else random.uniform
        self._sleep_fn = sleep
        self._clock_fn = clock
        self._on_wait = on_wait
        if provider_call_budget is not None and type(provider_call_budget) is not ProviderCallBudget:
            raise TypeError("provider_call_budget:invalid")
        self._provider_call_budget = provider_call_budget

    def _now(self) -> float:
        return self._clock_fn() if self._clock_fn is not None else time.monotonic()

    def _open(self, req: urllib.request.Request, timeout: float | None):
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
                return None

        budget = self._provider_call_budget
        if budget is not None:
            req._nextgen_provider_call_ordinal = budget.reserve()
            # This is a conservative start/unknown record immediately before the
            # actual opener invocation. It is never relabelled as a completion.
            budget.transport_started()
        # Keep the existing transport seam for unit tests, never follow redirects in production.
        urlopen = urllib.request.urlopen
        if getattr(urlopen, "__module__", "") != "urllib.request":
            response = urlopen(req, timeout=timeout)
        else:
            response = urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)
        return _ProviderCallResponse(response, budget) if budget is not None else response

    def _transport_unavailable(
        self, failure: ModelUnavailable, req: urllib.request.Request, response_observed: bool,
    ) -> ModelUnavailable:
        budget = self._provider_call_budget
        if budget is None or budget._receipt_path is None or isinstance(failure, ProviderCallLimit):
            return failure
        # Imported only at the allocated failure boundary, avoiding a module
        # cycle and preserving legacy construction/no-receipt behavior.
        from .nextgen_transport_failure import TransportFailureObservationError, record_transport_failure
        try:
            record_transport_failure(
                budget=budget,
                failure=failure,
                attempt_ordinal=getattr(req, "_nextgen_provider_call_ordinal", None),
                response_observed=response_observed,
            )
        except TransportFailureObservationError as observation:
            raise observation from failure
        return failure

    def _request(self, path: str, body: dict | None = None) -> urllib.request.Request:
        headers = build_host_transport_headers(gateway_headers=self._gateway_headers, api_key=self._key)
        data = None if body is None else json.dumps(body).encode()
        return urllib.request.Request(self._cfg.base_url.rstrip("/") + path, data=data, headers=headers)

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self._complete(messages, self._cfg.timeout, budget_limited=False)

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        limit = remaining if self._cfg.timeout is None else min(self._cfg.timeout, remaining)
        return self._complete(messages, limit,
                              budget_limited=self._cfg.timeout is None or remaining <= self._cfg.timeout)

    def _read_sse(self, resp: Any, *, stream_buffer: StreamStartBuffer | None = None) -> ModelReply:
        """Assemble a streamed reply from SSE `data:` chunks.

        Only `delta.content` counts as the final text — reasoning deltas are
        never executed, exactly like reasoning_content in a plain response.
        Usage comes from the closing chunk (requested via stream_options).

        A stream is only a reply when it completed: either the `[DONE]` marker
        arrived or a choice carried `finish_reason`. A connection that dies
        mid-stream is a truncated answer, and its partial text is deliberately
        discarded here so it can never reach `parse_action` — a half-written
        JSON object may still be valid JSON even though the model was cut off.
        """
        buf = stream_buffer
        if buf is None and self._on_stream_event is not None:
            buf = StreamStartBuffer(self._on_stream_event)
        if buf is not None:
            buf.buffer_start({"event": "start", "provider": self._cfg.base_url, "model": self._cfg.model})
        text_parts: list[str] = []
        usage: dict[str, Any] = {}
        finish: str | None = None
        response_id: str | None = None
        content_parts = 0
        reasoning_chars = 0
        done = False

        def malformed_shape(line_no: int) -> ModelUnavailable:
            # Shape failures are terminal partial streams too: sanitized line
            # reason only, no payload, no reassembled reply, and a buffered
            # start event is discarded exactly like a JSON decode failure.
            if buf is not None:
                buf.discard()
            return ModelUnavailable(
                usage_uncertain=True, kind="stream_partial",
                reason=f"malformed_sse:shape:line={line_no}",
            )

        for line_number, raw in enumerate(resp, start=1):
            line = raw.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                done = True
                break
            if not payload:
                continue
            try:
                chunk = json.loads(payload)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                # A completed SSE marker cannot make an earlier malformed data
                # frame disappear. Keep this in the existing terminal stream
                # taxonomy: no raw payload, retry, fallback, or assembled reply.
                error_kind = "json_decode" if isinstance(exc, json.JSONDecodeError) else "utf8_decode"
                if buf is not None:
                    buf.discard()
                raise ModelUnavailable(
                    usage_uncertain=True, kind="stream_partial",
                    reason=f"malformed_sse:{error_kind}:line={line_number}",
                ) from None
            if not isinstance(chunk, dict):
                raise malformed_shape(line_number) from None
            raw_choices = chunk.get("choices")
            if raw_choices is not None and not isinstance(raw_choices, list):
                raise malformed_shape(line_number) from None
            if raw_choices:
                for entry in raw_choices:
                    if not isinstance(entry, dict):
                        raise malformed_shape(line_number) from None
                    entry_delta = entry.get("delta")
                    if entry_delta is not None and not isinstance(entry_delta, dict):
                        raise malformed_shape(line_number) from None
            if response_id is None and isinstance(chunk.get("id"), str) and chunk["id"]:
                response_id = chunk["id"]
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            choice = (raw_choices or [{}])[0]
            delta = choice.get("delta") or {}
            piece = delta.get("content")
            if isinstance(piece, str):
                text_parts.append(piece)
                if piece:
                    content_parts += 1
                    if buf is not None:
                        buf.emit_chunk({
                            "event": "chunk",
                            "delta": piece,
                            "provider": self._cfg.base_url,
                            "model": self._cfg.model,
                        })
            reasoning = delta.get("reasoning_content")
            if reasoning is None:
                reasoning = delta.get("reasoning")
            if isinstance(reasoning, str):
                reasoning_chars += len(reasoning)
            reason = choice.get("finish_reason")
            if isinstance(reason, str):
                finish = reason
        if not done and finish is None:
            if buf is not None and not buf.started:
                buf.discard()
            if content_parts:
                # S135-16: the first content part already arrived; replaying the
                # request would duplicate visible output, so this is terminal.
                raise ModelUnavailable(usage_uncertain=True, kind="stream_partial",
                                       reason="поток оборван после первого пришедшего part; повтор запрещён")
            raise ModelUnavailable(usage_uncertain=True, kind="stream_truncated",
                                   reason="поток оборван до первого part")
        if buf is not None:
            buf.emit_end({"event": "end", "provider": self._cfg.base_url, "model": self._cfg.model,
                          "finish_reason": finish})
        tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
        known_in = type(tin) is int and tin >= 0
        known_out = type(tout) is int and tout >= 0
        return ModelReply("".join(text_parts), tin if known_in else 0, tout if known_out else 0,
                          usage_known=known_in and known_out, finish_reason=finish, response_id=response_id,
                          streamed=True, content_parts=content_parts, had_reasoning=reasoning_chars > 0)

    def _complete(self, messages: list[dict[str, str]], timeout: float | None, *, budget_limited: bool,
                  probe: bool = False) -> ModelReply:
        # S139-04: маршрут без явного `vision` не получает image-части — они превращаются
        # в текстовую пометку на границе провайдера (fallback/mini не ловят HTTP 400).
        wire = wire_messages(messages, vision=bool(self._cfg.vision))
        body: dict = {"model": self._cfg.model, "messages": wire}
        if self._cfg.stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        req = self._request("/chat/completions", body)
        response_observed = False
        try:
            with self._open(req, timeout) as resp:
                response_observed = True
                headers = getattr(resp, "headers", None)
                ctype = (headers.get("Content-Type") or "") if headers else ""
                if "text/event-stream" in ctype.lower():
                    return self._read_sse(resp)
                data = json.load(resp)
                if _provider_code(data) in {"2056", "insufficient_quota"}:
                    headers = getattr(resp, "headers", None)
                    raise ModelUnavailable(usage_uncertain=False, status=getattr(resp, "status", 200),
                                           kind="quota_exhausted", model=self._cfg.model,
                                           retry_after_s=_retry_after_from_headers(headers))
            if not isinstance(data, dict):
                raise TypeError("invalid response")
            usage = data.get("usage") or {}
            if not isinstance(usage, dict):
                raise TypeError("invalid usage")
            tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
            known_in = type(tin) is int and tin >= 0
            known_out = type(tout) is int and tout >= 0
            choice = data["choices"][0]
            msg = choice["message"]
            if not isinstance(msg, dict):
                raise TypeError("invalid message")
            content = msg.get("content") or ""
            if not isinstance(content, str):
                raise TypeError("invalid final content")
            finish_reason = choice.get("finish_reason")
            if not isinstance(finish_reason, str):
                finish_reason = None
            response_id = data.get("id") if isinstance(data.get("id"), str) and data.get("id") else None
            reasoning = msg.get("reasoning_content")
            if reasoning is None:
                reasoning = msg.get("reasoning")
            if self._on_stream_event is not None and content:
                buf = StreamStartBuffer(self._on_stream_event)
                buf.buffer_start({"event": "start", "provider": self._cfg.base_url, "model": self._cfg.model})
                buf.emit_chunk({"event": "chunk", "delta": content, "provider": self._cfg.base_url,
                                "model": self._cfg.model})
                buf.emit_end({"event": "end", "provider": self._cfg.base_url, "model": self._cfg.model,
                              "finish_reason": finish_reason})
            return ModelReply(
                content,
                tin if known_in else 0, tout if known_out else 0, usage_known=known_in and known_out,
                finish_reason=finish_reason, response_id=response_id,
                had_reasoning=isinstance(reasoning, str) and bool(reasoning),
            )
        except urllib.error.HTTPError as exc:
            failure = _provider_failure(exc, self._cfg.model)
            # A typed HTTPError proves a response arrived, not that a model
            # answer was parsed, verified, healthy, or safe to retry.
            raise self._transport_unavailable(failure, req, True) from None
        except ModelUnavailable as exc:
            raise self._transport_unavailable(exc, req, response_observed) from None
        except (HTTPException, urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, TimeoutError):
                if budget_limited:
                    raise ModelDeadline("HTTP model request timed out") from None
                failure = ModelUnavailable(usage_uncertain=True, kind="timeout")
                raise self._transport_unavailable(failure, req, response_observed) from None
            if isinstance(reason, ConnectionRefusedError):
                failure = ModelUnavailable(usage_uncertain=False, kind="connection_refused")
                raise self._transport_unavailable(failure, req, response_observed) from None
            if isinstance(reason, (HTTPException, ConnectionResetError, BrokenPipeError)):
                failure = ModelUnavailable(usage_uncertain=True, kind="connection_lost")
                raise self._transport_unavailable(failure, req, response_observed) from None
            raise ModelError(f"модель не ответила: {type(exc).__name__}") from None

    def probe_generation(self) -> GenerationProbe:
        try:
            reply = self._complete([{"role": "user", "content": "Reply with OK."}],
                                   15 if self._cfg.timeout is None else min(self._cfg.timeout, 15),
                                   budget_limited=False)
        except ModelUnavailable as exc:
            # Preserve typed internal control flow in complete(), but never
            # forward opaque reason/kind/model text into public doctor output.
            from .nextgen_transport_failure import public_generation_probe
            return public_generation_probe(exc)
        except ModelError as exc:
            return GenerationProbe(False, str(exc))
        if not reply.text.strip():
            return GenerationProbe(False, "empty_final_content — модель не вернула финальный текст")
        usage = "токены учтены" if reply.usage_known else "usage_uncertain"
        return GenerationProbe(True, f"финальный текст получен ({usage})")

    def diagnose_catalog(self, *, timeout: float = 10) -> ModelCatalog:
        limit = timeout if self._cfg.timeout is None else min(self._cfg.timeout, timeout)
        try:
            with self._open(self._request("/models"), limit) as response:
                try:
                    catalog = json.load(response)
                except (ValueError, TypeError, AttributeError):
                    catalog = None
        except urllib.error.HTTPError as exc:
            failure = _provider_failure(exc, self._cfg.model)
            return ModelCatalog(False, failure.kind, f"{failure} (маршрут /models)", failure.retry_after_s)
        except (HTTPException, urllib.error.URLError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            state = "timeout" if isinstance(reason, TimeoutError) else "connection_error"
            return ModelCatalog(False, state, f"{state} (маршрут /models)")
        entries = catalog.get("data") if isinstance(catalog, dict) else None
        if not isinstance(entries, list) or any(not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
                                                for entry in entries):
            return ModelCatalog(True, "invalid_catalog", "маршрут /models вернул некорректный каталог")
        if not entries:
            return ModelCatalog(True, "empty_catalog", "маршрут /models вернул пустой каталог")
        if not any(entry["id"] == self._cfg.model for entry in entries):
            return ModelCatalog(True, "model_not_listed", "настроенный Model ID отсутствует в каталоге")
        return ModelCatalog(True, "model_listed", "настроенный Model ID найден в каталоге")

    def check(self, *, timeout: float = 10) -> bool:
        self.catalog = self.diagnose_catalog(timeout=timeout)
        self.check_error = None if self.catalog.reachable else self.catalog.detail
        if self.check_error:
            LOGGER.debug("Model check: %s", self.check_error)
        return self.catalog.reachable

    def wait_until_ready(
        self,
        *,
        wait_window_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Wait up to wait_window_s for the endpoint to become reachable."""
        window = self._wait_window_s if wait_window_s is None else max(0.0, float(wait_window_s))
        end_at = self._now() + window
        attempt = 0
        while True:
            if cancelled is not None and cancelled():
                return False
            left = end_at - self._now()
            if window > 0 and left <= 0:
                return False
            if (self.check(timeout=left) if window > 0 else self.check()):
                return True
            now = self._now()
            catalog = self.catalog
            if now >= end_at or (catalog and not catalog.retryable):
                return False
            attempt += 1
            delay = catalog.retry_after_s if catalog and catalog.retry_after_s is not None else self._retry_delay_s
            if delay >= end_at - now:
                return False
            if self._on_wait is not None:
                self._on_wait(attempt, delay, "startup_wait")
            if not _pause(delay, self._sleep_fn or time.sleep, self._now, cancelled):
                return False

    def complete_step(
        self,
        messages: list[dict[str, str]],
        *,
        remaining: float | None,
        require_known_usage: bool,
        cancelled: Callable[[], bool] | None = None,
    ) -> ModelReply:
        deadline = None if remaining is None else self._now() + remaining
        wait_end = self._now() + self._wait_window_s
        if deadline is not None:
            wait_end = min(wait_end, deadline)
        attempt = 0
        usage_uncertain = False

        def request() -> ModelReply:
            if deadline is None:
                return self.complete(messages)
            left = deadline - self._now()
            if left <= 0:
                raise ModelDeadline("нет времени на запрос к модели")
            return self.complete_with_timeout(messages, left)

        while True:
            try:
                reply = request()
                break
            except ModelUnavailable as exc:
                usage_uncertain |= exc.usage_uncertain
                if exc.usage_uncertain and require_known_usage:
                    raise exc.strict_budget_error() from None
                if cancelled is not None and cancelled():
                    raise exc.with_usage_uncertainty(usage_uncertain) from None
                if attempt >= self._retry_max:
                    raise exc.with_usage_uncertainty(usage_uncertain) from None
                delay = _backoff_delay(exc, attempt + 1, self._retry_base_s,
                                       wait_end - self._now(), self._jitter)
                if delay is None:
                    raise exc.with_usage_uncertainty(usage_uncertain) from None
                attempt += 1
                if self._on_wait is not None:
                    self._on_wait(attempt, delay, exc.kind)
                if not _pause(delay, self._sleep_fn or time.sleep, self._now, cancelled) or self._now() >= wait_end:
                    raise exc.with_usage_uncertainty(usage_uncertain) from None
        return replace(reply, usage_known=reply.usage_known and not usage_uncertain,
                       model_cost_usd=cost_usd(self._cfg, reply))


class FallbackModel:
    """One retry on an explicitly configured second local CLI route, plus bounded wait window."""

    def __init__(
        self,
        primary: ModelConfig,
        fallback: ModelConfig,
        *,
        wait_window_s: float = 0.0,
        retry_delay_s: float = 1.0,
        retry_max: int = 5,
        retry_base_s: float = 1.0,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        on_wait: Callable[[int, float, str], None] | None = None,
        primary_headers: Mapping[str, str] | None = None,
        fallback_headers: Mapping[str, str] | None = None,
        on_stream_event: Callable[[dict[str, Any]], None] | None = None,
        provider_call_budget: ProviderCallBudget | None = None,
    ) -> None:
        if provider_call_budget is not None and type(provider_call_budget) is not ProviderCallBudget:
            raise TypeError("provider_call_budget:invalid")
        self._provider_call_budget = provider_call_budget
        self._routes = (
            (HttpModel(primary, retry_max=retry_max, retry_base_s=retry_base_s, sleep=sleep, clock=clock,
                       on_wait=on_wait, gateway_headers=primary_headers, on_stream_event=on_stream_event,
                       provider_call_budget=provider_call_budget), primary),
            (HttpModel(fallback, retry_max=retry_max, retry_base_s=retry_base_s, sleep=sleep, clock=clock,
                       on_wait=on_wait, gateway_headers=fallback_headers, on_stream_event=on_stream_event,
                       provider_call_budget=provider_call_budget), fallback),
        )
        self._active = 0
        self._wait_window_s = max(0.0, float(wait_window_s))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._sleep_fn = sleep
        self._clock_fn = clock
        self._on_wait = on_wait

    def _now(self) -> float:
        return self._clock_fn() if self._clock_fn is not None else time.monotonic()

    @property
    def check_error(self) -> str | None:
        errors = [route.check_error for route, _ in self._routes if route.check_error]
        return "; ".join(errors) or None

    def check(self) -> bool:
        return any(route.check() for route, _ in self._routes)

    @property
    def catalog(self) -> ModelCatalog | None:
        return self._routes[0][0].catalog

    def diagnose_catalog(self) -> ModelCatalog:
        return self._routes[0][0].diagnose_catalog()

    def probe_generation(self) -> GenerationProbe:
        return self._routes[0][0].probe_generation()

    def wait_until_ready(
        self,
        *,
        wait_window_s: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Wait up to wait_window_s for either route to become reachable."""
        window = self._wait_window_s if wait_window_s is None else max(0.0, float(wait_window_s))
        end_at = self._now() + window
        attempt = 0
        while True:
            if cancelled is not None and cancelled():
                return False
            if window == 0:
                return self.check()
            possible = []
            for route, _ in self._routes:
                if (cancelled is not None and cancelled()) or self._now() >= end_at:
                    return False
                if route.catalog is not None and not route.catalog.retryable:
                    continue
                if route.check(timeout=min(10.0, max(0.001, end_at - self._now()))):
                    return True
                if route.catalog is None or route.catalog.retryable:
                    possible.append(route.catalog)
            if not possible:
                return False
            attempt += 1
            hints = [result.retry_after_s for result in possible if result is not None and result.retry_after_s is not None]
            delay = max(hints, default=self._retry_delay_s)
            if delay >= end_at - self._now():
                return False
            if self._on_wait is not None:
                self._on_wait(attempt, delay, "startup_wait")
            if not _pause(delay, self._sleep_fn or time.sleep, self._now, cancelled):
                return False

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self.complete_step(messages, remaining=None, require_known_usage=False)

    def complete_step(self, messages: list[dict[str, str]], *, remaining: float | None,
                      require_known_usage: bool, cancelled: Callable[[], bool] | None = None) -> ModelReply:
        deadline = None if remaining is None else self._now() + remaining
        wait_end = self._now() + self._wait_window_s
        if deadline is not None:
            wait_end = min(wait_end, deadline)
        attempt = 0
        usage_uncertain = False

        def request(model: HttpModel) -> ModelReply:
            if deadline is None:
                return model.complete(messages)
            left = deadline - self._now()
            if left <= 0:
                raise ModelDeadline("нет времени на запрос к модели")
            return model.complete_with_timeout(messages, left)

        while True:
            active = self._active
            try:
                reply = request(self._routes[active][0])
                break
            except ModelUnavailable as exc:
                if exc.usage_uncertain and require_known_usage:
                    raise exc.strict_budget_error() from None
                usage_uncertain |= exc.usage_uncertain
                if not exc.fallback_allowed or (cancelled is not None and cancelled()):
                    raise exc.with_usage_uncertainty(usage_uncertain) from None
                alt = 1 - active
                try:
                    reply = request(self._routes[alt][0])
                    active = alt
                    self._active = active
                    break
                except ModelUnavailable as exc2:
                    usage_uncertain |= exc2.usage_uncertain
                    if exc2.usage_uncertain and require_known_usage:
                        raise exc2.strict_budget_error() from None
                    if cancelled is not None and cancelled():
                        raise exc2.with_usage_uncertainty(usage_uncertain) from None
                    remaining_wait = wait_end - self._now()
                    primary_delay = _retry_delay(exc, self._retry_delay_s, remaining_wait)
                    fallback_delay = _retry_delay(exc2, self._retry_delay_s, remaining_wait)
                    if primary_delay is None or fallback_delay is None:
                        failure = exc if exc.kind == "quota_exhausted" else exc2
                        raise failure.with_usage_uncertainty(usage_uncertain) from None
                    attempt += 1
                    delay = max(primary_delay, fallback_delay)
                    if self._on_wait is not None:
                        self._on_wait(attempt, delay, exc2.kind)
                    if not _pause(delay, self._sleep_fn or time.sleep, self._now, cancelled) or self._now() >= wait_end:
                        raise exc2.with_usage_uncertainty(usage_uncertain) from None
        return replace(reply, usage_known=reply.usage_known and not usage_uncertain,
                       model_cost_usd=cost_usd(self._routes[active][1], reply), used_fallback=active == 1)


def is_usage_tracked(cfg: ModelConfig, reply: ModelReply) -> bool:
    """`0.0` price or `usage_known=False` means Not tracked, NEVER free (`LIF-08`)."""
    if not reply.usage_known:
        return False
    return bool(cfg.input_usd_per_mtok > 0.0 or cfg.output_usd_per_mtok > 0.0)


class CircuitBreaker:
    """Per-sidecar circuit breaker opening after consecutive provider failures."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._failures = 0
        self._opened_at: float | None = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if self._clock() - self._opened_at >= self.cooldown_s:
            # Cooldown expired -> allow half-open probe
            return False
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_at = self._clock()


@dataclass(frozen=True)
class FallbackRoute:
    model: Model
    config: ModelConfig
    name: str
    owner_approved: bool = True


class ResilientModel:
    """Provider wrapper with exponential backoff + full jitter, circuit breaker & non-sticky fallback (`LIF-08`)."""

    def __init__(
        self,
        primary: Model,
        primary_cfg: ModelConfig,
        *,
        fallbacks: Sequence[FallbackRoute] = (),
        max_retries: int = 3,
        base_delay_s: float = 0.25,
        sleep: Callable[[float], None] = time.sleep,
        rand: Callable[[], float] = random.random,
        circuit_breaker: CircuitBreaker | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cancelled: Callable[[], bool] | None = None,
        require_known_usage: bool = False,
        retry_window_s: float | None = None,
    ) -> None:
        self.primary = primary
        self.primary_cfg = primary_cfg
        self.fallbacks = list(fallbacks)
        self.max_retries = max(0, int(max_retries))
        self.base_delay_s = max(0.0, float(base_delay_s))
        self._sleep = sleep
        self._rand = rand
        self.circuit_breaker = circuit_breaker or CircuitBreaker()
        self._on_event = on_event
        self._clock = clock
        self._cancelled = cancelled
        self._require_known_usage = require_known_usage
        self._retry_window_s = retry_window_s if retry_window_s is not None else primary_cfg.timeout
        self.models_used: list[str] = []

    def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            self._on_event(event)

    def _note_model(self, model_name: str) -> None:
        if model_name and model_name not in self.models_used:
            self.models_used.append(model_name)

    def check(self) -> bool:
        return self.primary.check()

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self._complete(messages, deadline=None)

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        return self._complete(messages, deadline=self._clock() + remaining)

    def _complete(self, messages: list[dict[str, str]], *, deadline: float | None) -> ModelReply:
        def left() -> float | None:
            if self._cancelled is not None and self._cancelled():
                raise ModelError("model call cancelled")
            if deadline is None:
                return None
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise ModelDeadline("model deadline reached")
            return remaining

        def request(model: Model) -> ModelReply:
            rem = left()
            bounded = getattr(model, "complete_with_timeout", None)
            return bounded(messages, rem) if rem is not None and bounded is not None else model.complete(messages)

        usage_uncertain = False
        last_exc: ModelUnavailable | None = None

        def settle(reply: ModelReply, cfg: ModelConfig, name: str, *, fallback: bool) -> ModelReply:
            self._note_model(name)
            reply = replace(reply, usage_known=reply.usage_known and not usage_uncertain)
            tracked = is_usage_tracked(cfg, reply)
            computed_cost = cost_usd(cfg, reply) if tracked else None
            self._emit({"event": "usage", "tokens_in": reply.input_tokens, "tokens_out": reply.output_tokens,
                        "usd": computed_cost, "tracked": tracked})
            return replace(reply, model_cost_usd=computed_cost, used_fallback=fallback)

        left()
        wait_end = None if self._retry_window_s is None else self._clock() + self._retry_window_s
        circuit_open = self.circuit_breaker.is_open
        if not circuit_open:
            for attempt in range(self.max_retries + 1):
                try:
                    reply = request(self.primary)
                except ModelUnavailable as exc:
                    last_exc = exc
                    usage_uncertain |= exc.usage_uncertain
                    if not exc.fallback_allowed:
                        raise exc.with_usage_uncertainty(usage_uncertain) from None
                    if exc.kind != "quota_exhausted":
                        self.circuit_breaker.record_failure()
                    if usage_uncertain and self._require_known_usage:
                        raise exc.strict_budget_error() from None
                    if attempt == self.max_retries or self.circuit_breaker.is_open:
                        break
                    rem = left()
                    wait_remaining = None if wait_end is None else wait_end - self._clock()
                    if rem is not None:
                        wait_remaining = rem if wait_remaining is None else min(wait_remaining, rem)
                    delay_limit = float("inf") if wait_remaining is None else wait_remaining
                    delay = _retry_delay(exc, self._rand() * (self.base_delay_s * (2 ** attempt)), delay_limit)
                    if delay is None:
                        break
                    self._emit({"event": "provider.retry", "attempt": attempt + 1, "max_attempts": self.max_retries,
                                "delay_ms": int(round(delay * 1000)), "reason": exc.kind,
                                "provider": self.primary_cfg.base_url, "model": self.primary_cfg.model})
                    if delay > 0:
                        self._sleep(delay)
                    if wait_end is not None and self._clock() >= wait_end:
                        break
                else:
                    self.circuit_breaker.record_success()
                    return settle(reply, self.primary_cfg, self.primary_cfg.model, fallback=False)

        primary_failure = last_exc
        for route in self.fallbacks:
            if not route.owner_approved:
                continue
            try:
                reply = request(route.model)
            except ModelUnavailable as exc:
                usage_uncertain |= exc.usage_uncertain
                last_exc = exc
                if usage_uncertain and self._require_known_usage:
                    raise exc.strict_budget_error() from None
                continue
            self._emit({"event": "provider.fallback", "from_model": self.primary_cfg.model, "to_model": route.name,
                        "reason": ("circuit_open" if circuit_open else
                                   primary_failure.kind if primary_failure else "primary_unavailable"),
                        "owner_approved": True})
            return settle(reply, route.config, route.name, fallback=True)
        if primary_failure is not None and primary_failure.kind == "quota_exhausted":
            raise primary_failure.with_usage_uncertainty(usage_uncertain) from None
        if self.circuit_breaker.is_open:
            detail = f" ({last_exc})" if last_exc else ""
            raise ModelError(f"provider_circuit_open{detail}") from None
        if last_exc is not None:
            raise last_exc.with_usage_uncertainty(usage_uncertain) from None
        raise ModelError("no usable provider")
