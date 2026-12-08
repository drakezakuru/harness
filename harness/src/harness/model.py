"""Клиент модели (OpenAI-совместимый /chat/completions) и стоимость вызова."""

from __future__ import annotations

import json
import logging
import random
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Protocol

from harness.config import MODEL_KEY, ModelConfig, read_secret_file

LOGGER = logging.getLogger(__name__)


class ModelError(RuntimeError):
    pass


class ModelDeadline(ModelError):
    """The request did not complete within the job's remaining window."""


class ModelUnavailable(ModelError):
    def __init__(self, *, usage_uncertain: bool, status: int | None = None, reason: str = "") -> None:
        parts = []
        if status is not None:
            parts.append(f"HTTP {status}")
        if reason:
            parts.append(reason)
        detail = "; ".join(parts)
        msg = f"модель временно недоступна ({detail})" if detail else "модель временно недоступна"
        super().__init__(msg)
        self.usage_uncertain = usage_uncertain
        self.status = status


@dataclass(frozen=True)
class ModelReply:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    # False: сервер не сообщил расход; нули в токенах означают «неизвестно», а не «бесплатно».
    usage_known: bool = True
    model_cost_usd: float | None = None
    used_fallback: bool = False


class Model(Protocol):
    def complete(self, messages: list[dict[str, str]]) -> ModelReply: ...

    def check(self) -> bool:
        """Доступна ли модель (запуск без неё — код 2)."""
        ...


def cost_usd(cfg: ModelConfig, reply: ModelReply) -> float:
    if reply.model_cost_usd is not None:
        return reply.model_cost_usd
    return (reply.input_tokens * cfg.input_usd_per_mtok + reply.output_tokens * cfg.output_usd_per_mtok) / 1_000_000


class HttpModel:
    """OpenAI-compatible HTTP transport, with optional bounded wait window."""

    def __init__(
        self,
        cfg: ModelConfig,
        *,
        wait_window_s: float = 0.0,
        retry_delay_s: float = 1.0,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        on_wait: Callable[[int, float, str], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self.check_error: str | None = None
        self._key = ""
        if cfg.key_file:
            self._key = read_secret_file(cfg.key_file, required_key=MODEL_KEY)[MODEL_KEY]
        self._wait_window_s = max(0.0, float(wait_window_s))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._sleep_fn = sleep
        self._clock_fn = clock
        self._on_wait = on_wait

    def _now(self) -> float:
        return self._clock_fn() if self._clock_fn is not None else time.monotonic()

    def _pause(self, dt: float) -> None:
        if self._sleep_fn is not None:
            self._sleep_fn(dt)
        else:
            time.sleep(dt)

    @staticmethod
    def _open(req: urllib.request.Request, timeout: float):
        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
                return None

        # Keep the existing transport seam for unit tests, never follow redirects in production.
        urlopen = urllib.request.urlopen
        if getattr(urlopen, "__module__", "") != "urllib.request":
            return urlopen(req, timeout=timeout)
        return urllib.request.build_opener(_NoRedirect).open(req, timeout=timeout)

    def _request(self, path: str, body: dict | None = None) -> urllib.request.Request:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        data = None if body is None else json.dumps(body).encode()
        return urllib.request.Request(self._cfg.base_url.rstrip("/") + path, data=data, headers=headers)

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self._complete(messages, self._cfg.timeout, budget_limited=False)

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        return self._complete(messages, min(self._cfg.timeout, remaining),
                              budget_limited=remaining <= self._cfg.timeout)

    def _complete(self, messages: list[dict[str, str]], timeout: float, *, budget_limited: bool) -> ModelReply:
        req = self._request("/chat/completions", {"model": self._cfg.model, "messages": messages, "max_tokens": 8192})
        try:
            with self._open(req, timeout) as resp:
                data = json.load(resp)
            usage = data.get("usage") or {}
            if not isinstance(usage, dict):
                raise TypeError("invalid usage")
            tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
            known_in = type(tin) is int and tin >= 0
            known_out = type(tout) is int and tout >= 0
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content.strip():
                reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                if isinstance(reasoning, str) and reasoning.strip():
                    m_json = re.search(r"(\{\s*\"action\"\s*:.*\})\s*$", reasoning.strip(), re.DOTALL)
                    if m_json:
                        content = m_json.group(1)
            return ModelReply(
                content,
                tin if known_in else 0, tout if known_out else 0, usage_known=known_in and known_out,
            )
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in {429, 500, 502, 503, 504}:
                raise ModelUnavailable(usage_uncertain=exc.code != 429, status=exc.code) from None
            raise ModelError(f"модель не ответила: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if isinstance(reason, TimeoutError):
                if budget_limited:
                    raise ModelDeadline("HTTP model request timed out") from None
                raise ModelUnavailable(usage_uncertain=True) from None
            if isinstance(reason, ConnectionRefusedError):
                raise ModelUnavailable(usage_uncertain=False) from None
            if isinstance(reason, (ConnectionResetError, BrokenPipeError)):
                raise ModelUnavailable(usage_uncertain=True) from None
            raise ModelError(f"модель не ответила: {type(exc).__name__}") from exc

    def check(self) -> bool:
        try:
            with self._open(self._request("/models"), min(self._cfg.timeout, 10)):
                self.check_error = None
                return True
        except urllib.error.HTTPError as exc:
            exc.close()
            self.check_error = {
                401: "HTTP 401: проверьте ключ модели",
                404: "HTTP 404: проверьте base_url и маршрут /models",
            }.get(exc.code, f"HTTP {exc.code}: маршрут /models недоступен")
        except (urllib.error.URLError, OSError) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            self.check_error = ("соединение отклонено: запустите сервер модели и проверьте base_url"
                                if isinstance(reason, ConnectionRefusedError)
                                else f"ошибка соединения: {type(reason).__name__}")
        LOGGER.debug("Model check: %s", self.check_error)
        return False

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
            if self.check():
                return True
            now = self._now()
            if now >= end_at:
                return False
            attempt += 1
            delay = min(self._retry_delay_s, end_at - now)
            if self._on_wait is not None:
                self._on_wait(attempt, delay, "startup_wait")
            self._pause(delay)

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
                if exc.usage_uncertain and require_known_usage:
                    raise ModelUnavailable(
                        usage_uncertain=True,
                        status=exc.status,
                        reason="usage_uncertain — повтор запрещён при строгом бюджете",
                    ) from None
                if cancelled is not None and cancelled():
                    raise
                now = self._now()
                if now >= wait_end:
                    raise
                attempt += 1
                delay = min(self._retry_delay_s, wait_end - now)
                if self._on_wait is not None:
                    self._on_wait(attempt, delay, "model_unavailable")
                self._pause(delay)
        return replace(reply, model_cost_usd=cost_usd(self._cfg, reply))


class FallbackModel:
    """One retry on an explicitly configured second local CLI route, plus bounded wait window."""

    def __init__(
        self,
        primary: ModelConfig,
        fallback: ModelConfig,
        *,
        wait_window_s: float = 0.0,
        retry_delay_s: float = 1.0,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        on_wait: Callable[[int, float, str], None] | None = None,
    ) -> None:
        self._routes = ((HttpModel(primary), primary), (HttpModel(fallback), fallback))
        self._active = 0
        self._wait_window_s = max(0.0, float(wait_window_s))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._sleep_fn = sleep
        self._clock_fn = clock
        self._on_wait = on_wait

    def _now(self) -> float:
        return self._clock_fn() if self._clock_fn is not None else time.monotonic()

    def _pause(self, dt: float) -> None:
        if self._sleep_fn is not None:
            self._sleep_fn(dt)
        else:
            time.sleep(dt)

    @property
    def check_error(self) -> str | None:
        errors = [route.check_error for route, _ in self._routes if route.check_error]
        return "; ".join(errors) or None

    def check(self) -> bool:
        return any(route.check() for route, _ in self._routes)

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
            if self.check():
                return True
            now = self._now()
            if now >= end_at:
                return False
            attempt += 1
            delay = min(self._retry_delay_s, end_at - now)
            if self._on_wait is not None:
                self._on_wait(attempt, delay, "startup_wait")
            self._pause(delay)

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self.complete_step(messages, remaining=None, require_known_usage=False)

    def complete_step(self, messages: list[dict[str, str]], *, remaining: float | None,
                      require_known_usage: bool, cancelled: Callable[[], bool] | None = None) -> ModelReply:
        deadline = None if remaining is None else self._now() + remaining
        wait_end = self._now() + self._wait_window_s
        if deadline is not None:
            wait_end = min(wait_end, deadline)
        attempt = 0

        def request(model: HttpModel) -> ModelReply:
            if deadline is None:
                return model.complete(messages)
            left = deadline - self._now()
            if left <= 0:
                raise ModelDeadline("нет времени на запрос к модели")
            return model.complete_with_timeout(messages, left)

        while True:
            active = self._active
            usage_uncertain = False
            try:
                reply = request(self._routes[active][0])
                break
            except ModelUnavailable as exc:
                if exc.usage_uncertain and require_known_usage:
                    raise ModelUnavailable(
                        usage_uncertain=True,
                        status=exc.status,
                        reason="usage_uncertain — повтор запрещён при строгом бюджете",
                    ) from None
                if cancelled is not None and cancelled():
                    raise
                usage_uncertain = exc.usage_uncertain
                alt = 1 - active
                try:
                    reply = request(self._routes[alt][0])
                    active = alt
                    self._active = active
                    break
                except ModelUnavailable as exc2:
                    if exc2.usage_uncertain and require_known_usage:
                        raise ModelUnavailable(
                            usage_uncertain=True,
                            status=exc2.status,
                            reason="usage_uncertain — повтор запрещён при строгом бюджете",
                        ) from None
                    if cancelled is not None and cancelled():
                        raise
                    now = self._now()
                    if now >= wait_end:
                        raise
                    attempt += 1
                    delay = min(self._retry_delay_s, wait_end - now)
                    if self._on_wait is not None:
                        self._on_wait(attempt, delay, "model_unavailable")
                    self._pause(delay)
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
        circuit_open = self.circuit_breaker.is_open
        if not circuit_open:
            for attempt in range(self.max_retries + 1):
                try:
                    reply = request(self.primary)
                except ModelUnavailable as exc:
                    last_exc = exc
                    usage_uncertain |= exc.usage_uncertain
                    self.circuit_breaker.record_failure()
                    if usage_uncertain and self._require_known_usage:
                        raise ModelUnavailable(
                            usage_uncertain=True,
                            status=exc.status,
                            reason="usage_uncertain — повтор запрещён при строгом бюджете",
                        ) from None
                    if attempt == self.max_retries or self.circuit_breaker.is_open:
                        break
                    delay = self._rand() * (self.base_delay_s * (2 ** attempt))
                    rem = left()
                    if rem is not None and delay >= rem:
                        raise ModelDeadline("not enough time for provider retry") from None
                    self._emit({"event": "provider.retry", "attempt": attempt + 1, "max_attempts": self.max_retries,
                                "delay_ms": int(round(delay * 1000)), "reason": "unavailable",
                                "provider": self.primary_cfg.base_url, "model": self.primary_cfg.model})
                    if delay > 0:
                        self._sleep(delay)
                else:
                    self.circuit_breaker.record_success()
                    return settle(reply, self.primary_cfg, self.primary_cfg.model, fallback=False)

        for route in self.fallbacks:
            if not route.owner_approved:
                continue
            try:
                reply = request(route.model)
            except ModelUnavailable as exc:
                usage_uncertain |= exc.usage_uncertain
                last_exc = exc
                if usage_uncertain and self._require_known_usage:
                    raise ModelUnavailable(
                        usage_uncertain=True,
                        status=exc.status,
                        reason="usage_uncertain — повтор запрещён при строгом бюджете",
                    ) from None
                continue
            self._emit({"event": "provider.fallback", "from_model": self.primary_cfg.model, "to_model": route.name,
                        "reason": "circuit_open" if circuit_open else "primary_unavailable", "owner_approved": True})
            return settle(reply, route.config, route.name, fallback=True)
        if self.circuit_breaker.is_open:
            raise ModelError("provider_circuit_open") from last_exc
        raise ModelError(f"model_error: {last_exc or 'no usable provider'}") from last_exc
