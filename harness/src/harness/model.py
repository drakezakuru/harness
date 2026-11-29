"""Клиент модели (OpenAI-совместимый /chat/completions) и стоимость вызова."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

from harness.config import ModelConfig, read_secret_file


class ModelError(RuntimeError):
    pass


class ModelDeadline(ModelError):
    """The request did not complete within the job's remaining window."""


class ModelUnavailable(ModelError):
    def __init__(self, *, usage_uncertain: bool) -> None:
        super().__init__("модель временно недоступна")
        self.usage_uncertain = usage_uncertain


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
    """OpenAI-compatible HTTP transport."""

    def __init__(self, cfg: ModelConfig) -> None:
        self._cfg = cfg
        self._key = ""
        if cfg.key_file:
            secrets = read_secret_file(cfg.key_file)
            self._key = secrets.get("HARNESS_API_KEY") or next(iter(secrets.values()), "")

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
        req = self._request("/chat/completions", {"model": self._cfg.model, "messages": messages})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.load(resp)
            usage = data.get("usage") or {}
            if not isinstance(usage, dict):
                raise TypeError("invalid usage")
            tin, tout = usage.get("prompt_tokens"), usage.get("completion_tokens")
            known_in = type(tin) is int and tin >= 0
            known_out = type(tout) is int and tout >= 0
            return ModelReply(
                data["choices"][0]["message"]["content"] or "",
                tin if known_in else 0, tout if known_out else 0, usage_known=known_in and known_out,
            )
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in {429, 500, 502, 503, 504}:
                raise ModelUnavailable(usage_uncertain=exc.code != 429) from None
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
            with urllib.request.urlopen(self._request("/models"), timeout=min(self._cfg.timeout, 10)):
                return True
        except urllib.error.HTTPError as exc:
            exc.close()
            # 5xx и 429 — сервер ответил, но не может обслужить запрос: модель недоступна.
            # Остальные HTTP-ошибки означают, что конечная точка жива (например, 401/404).
            return exc.code < 500 and exc.code != 429
        except (urllib.error.URLError, OSError):
            return False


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
    ) -> None:
        self._routes = ((HttpModel(primary), primary), (HttpModel(fallback), fallback))
        self._active = 0
        self._wait_window_s = max(0.0, float(wait_window_s))
        self._retry_delay_s = max(0.0, float(retry_delay_s))
        self._sleep_fn = sleep
        self._clock_fn = clock

    def _now(self) -> float:
        return self._clock_fn() if self._clock_fn is not None else time.monotonic()

    def _pause(self, dt: float) -> None:
        if self._sleep_fn is not None:
            self._sleep_fn(dt)
        else:
            time.sleep(dt)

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
        while True:
            if cancelled is not None and cancelled():
                return False
            if self.check():
                return True
            now = self._now()
            if now >= end_at:
                return False
            self._pause(min(self._retry_delay_s, end_at - now))

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self.complete_step(messages, remaining=None, require_known_usage=False)

    def complete_step(self, messages: list[dict[str, str]], *, remaining: float | None,
                      require_known_usage: bool, cancelled: Callable[[], bool] | None = None) -> ModelReply:
        deadline = None if remaining is None else self._now() + remaining
        wait_end = self._now() + self._wait_window_s
        if deadline is not None:
            wait_end = min(wait_end, deadline)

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
                if (exc.usage_uncertain and require_known_usage) or (cancelled is not None and cancelled()):
                    raise
                usage_uncertain = exc.usage_uncertain
                alt = 1 - active
                try:
                    reply = request(self._routes[alt][0])
                    active = alt
                    self._active = active
                    break
                except ModelUnavailable as exc2:
                    if (exc2.usage_uncertain and require_known_usage) or (cancelled is not None and cancelled()):
                        raise
                    now = self._now()
                    if now >= wait_end:
                        raise
                    self._pause(min(self._retry_delay_s, wait_end - now))
        return replace(reply, usage_known=reply.usage_known and not usage_uncertain,
                       model_cost_usd=cost_usd(self._routes[active][1], reply), used_fallback=active == 1)
