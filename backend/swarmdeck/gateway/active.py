"""Реестр активных вызовов шлюза: нужен, чтобы СТОП мог закрыть потоки и назвать незавершённое."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field


@dataclass
class ActiveCall:
    operation_id: uuid.UUID
    attempt_id: uuid.UUID
    call_id: uuid.UUID = field(default_factory=uuid.uuid4)  # два запроса с одним ключом делят попытку, но не вызов
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str | None = None

    def close(self, reason: str) -> None:
        """Просит вызов остановиться; причина — первая из названных (СТОП не затирается уходом клиента)."""
        if self.reason is None:
            self.reason = reason
        self.cancel.set()


class ActiveCalls:
    """Живые вызовы и финализаторы. Вызов остаётся здесь, пока его расчёт не завершён, — это и есть «в полёте»."""

    def __init__(self) -> None:
        self._calls: dict[uuid.UUID, ActiveCall] = {}
        self._unsettled: dict[uuid.UUID, uuid.UUID] = {}  # attempt_id → operation_id: расчёт не удался
        self._finalizers: set[asyncio.Task[object]] = set()
        self._changed = asyncio.Event()

    def add(self, call: ActiveCall) -> None:
        self._calls[call.call_id] = call

    def discard(self, call: ActiveCall) -> None:
        self._calls.pop(call.call_id, None)
        self._changed.set()

    def mark_unsettled(self, call: ActiveCall) -> None:
        """Расчёт не удался: операция остаётся в базе dispatched (резерв удержан) до сверки, СТОП о ней знает."""
        self._unsettled[call.attempt_id] = call.operation_id

    def forget_unsettled(self, attempt_id: uuid.UUID) -> None:
        self._unsettled.pop(attempt_id, None)

    def unsettled(self) -> dict[uuid.UUID, uuid.UUID]:
        """attempt_id → operation_id нерассчитанных вызовов (копия: вызывающий может менять реестр, перебирая её)."""
        return dict(self._unsettled)

    @property
    def active(self) -> list[ActiveCall]:
        return list(self._calls.values())

    def pending_refs(self) -> list[uuid.UUID]:
        return sorted({c.operation_id for c in self._calls.values()} | set(self._unsettled.values()))

    def track(self, task: asyncio.Task[object]) -> None:
        self._finalizers.add(task)
        task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task[object]) -> None:
        self._finalizers.discard(task)
        self._changed.set()

    def close_all(self, reason: str = "stop") -> list[uuid.UUID]:
        """Просит все вызовы остановиться; возвращает их operation_id."""
        refs = []
        for call in self.active:
            call.close(reason)
            refs.append(call.operation_id)
        return refs

    async def wait_idle(self, grace_seconds: float = 10.0) -> None:
        """Ждёт, пока в реестре не останется ни вызовов, ни расчётов (учёт остановленных вызовов не должен теряться).

        Расчёт запускает сам вызов уже после сигнала, поэтому снимка задач на момент сигнала недостаточно.
        """
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(grace_seconds):
                while self._calls or self._finalizers:
                    self._changed.clear()
                    await self._changed.wait()
