"""Транспорт детей как контракт ядра (S136-02).

`ChildTransport` — единственное, что ядру нужно знать о серверных детях: идемпотентный
`spawn`, `wait` и `collect`. Сама стратегия (`ServerChildren`) живёт в продуктовой
плоскости `harness.server_children` и передаётся циклу фабрикой (`Deps.children_factory`),
поэтому `harness.loop` не импортирует `server_*`.

Модуль намеренно не содержит серверной реализации и не импортирует продуктовые
плоскости: только стандартная библиотека и типы, чтобы ядро оставалось importable
без sidecar/distributed/desktop/TUI/skills.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class SpawnReceipt:
    child_id: str
    key: str
    role: str
    goal: str
    existing: bool  # True: по этому ключу ребёнок уже был создан; цель/роль — те, что записаны на сервере
    capability_handle: str | None = None  # только в памяти транспорта, не в журнале/чекпоинте


@dataclass(frozen=True)
class ChildOutcome:
    child_id: str
    key: str
    role: str
    terminal: bool
    outcome: str | None  # completed | partial | failed | cancelled; None пока не терминален
    summary: str = ""
    limitations: tuple[str, ...] = ()
    result_id: str | None = None
    attempt_no: int | None = None
    status: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    unknown_usage: bool = False
    usd: float | None = None
    elapsed_s: float = 0.0
    model_profile: str | None = None


@dataclass(frozen=True)
class WaitResult:
    suspended: bool  # True: сервер перевёл родителя в ожидание и отозвал этот запуск — рантайм обязан остановиться
    outcomes: tuple[ChildOutcome, ...] = ()


class ChildTransport(Protocol):
    """Синхронный потокобезопасный мост к серверу (реализует бэкенд)."""

    def spawn(self, key: str, role: str, goal: str) -> SpawnReceipt:
        """Идемпотентно по `key`: тот же ключ — тот же `child_id`, квитанция главнее новой цели (existing=True)."""
        ...

    def wait(self, child_ids: Sequence[str], *, handles: Mapping[str, str] | None = None) -> WaitResult: ...

    def collect(self, child_ids: Sequence[str], *, handles: Mapping[str, str] | None = None) -> tuple[ChildOutcome, ...]:
        """Текущее состояние детей (терминальное или нет); побочных эффектов на стороне харнесса не требуется."""
        ...


class WaitSuspended(Exception):
    """Сервер приостановил родителя в ожидании детей: этот запуск отозван, цикл должен остановиться."""


def consumption_id(outcome: ChildOutcome) -> str:
    """Идентификатор потребления результата: `child_id:result_id`; без result_id — по номеру попытки."""
    tail = outcome.result_id if outcome.result_id else f"a{outcome.attempt_no or 0}"
    return f"{outcome.child_id}:{tail}"
