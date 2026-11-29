"""Модель с серверным учётом: харнесс не считает деньги, он только передаёт сообщения в шлюз бэкенда.

Резервирование, отправка и сверка расхода (reserve -> dispatch -> usage/reconcile) выполняются на сервере внутри
переданного `chat`. Здесь ведутся лишь счётчики для отчёта; авторитетной суммы в USD в харнессе нет.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass

from harness.model import ModelDeadline, ModelError, ModelReply


@dataclass(frozen=True)
class ServerChatReply:
    text: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class ServerModelRefused(RuntimeError):
    """Сервер отказал ДО отправки запроса (бюджет, неизвестная цена, пауза). `reason` — короткий код."""

    def __init__(self, reason: str = "refused") -> None:
        self.reason = reason
        super().__init__(reason)


def _token(value: object) -> int | None:
    """Известное неотрицательное целое (не bool) либо None: мусор считается неизвестным расходом."""
    if type(value) is int and value >= 0:
        return value
    return None


class ServerModel:
    """Реализует `harness.model.Model`. `accounted_by_server` читает цикл: локальный Budget деньги не считает."""

    accounted_by_server = True

    def __init__(self, chat: Callable[[list[dict[str, str]]], ServerChatReply], *,
                 bounded_chat: Callable[[list[dict[str, str]], float], ServerChatReply] | None = None) -> None:
        self._chat = chat
        self._bounded_chat = bounded_chat
        self._lock = threading.Lock()
        self._calls = self._refused = self._failed = self._unknown = 0
        self._tin = self._tout = 0

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return self._complete(lambda: self._chat(messages))

    def complete_with_timeout(self, messages: list[dict[str, str]], remaining: float) -> ModelReply:
        bounded_chat = self._bounded_chat
        if bounded_chat is None:
            return self.complete(messages)
        return self._complete(lambda: bounded_chat(messages, remaining))

    def _complete(self, call: Callable[[], ServerChatReply]) -> ModelReply:
        try:
            reply = call()
        except ModelDeadline:
            with self._lock:
                self._unknown += 1
            raise
        except ServerModelRefused:
            with self._lock:
                self._refused += 1
            # reason не попадает в сообщение: оно уходит в transcript/отчёт.
            raise ModelError("server refused the model call") from None
        except Exception as exc:  # noqa: BLE001 — любое падение шлюза; текст исключения может нести payload
            with self._lock:
                self._failed += 1
            raise ModelError(f"server model call failed: {type(exc).__name__}") from None
        if not isinstance(reply, ServerChatReply) or not isinstance(reply.text, str):
            with self._lock:
                self._failed += 1
            raise ModelError("server model call failed: InvalidReply")
        tin, tout = _token(reply.input_tokens), _token(reply.output_tokens)
        known = tin is not None and tout is not None
        with self._lock:
            self._calls += 1
            self._tin += tin or 0
            self._tout += tout or 0
            if not known:
                self._unknown += 1
        return ModelReply(reply.text, tin or 0, tout or 0, usage_known=known)

    def check(self) -> bool:
        return True

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    @property
    def refused(self) -> int:
        with self._lock:
            return self._refused

    @property
    def failed(self) -> int:
        with self._lock:
            return self._failed

    @property
    def tokens_in_total(self) -> int:
        with self._lock:
            return self._tin

    @property
    def tokens_out_total(self) -> int:
        with self._lock:
            return self._tout

    @property
    def unknown_usage_calls(self) -> int:
        with self._lock:
            return self._unknown
