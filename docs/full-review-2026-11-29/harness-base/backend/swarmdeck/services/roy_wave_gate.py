"""Волновой гейт и правило «файл за одним агентом» (P12/P25).

Модуль намеренно не знает ни БД, ни формата артефактов очереди: это чистые функции,
которые используют и `roy_master` (гейт регистрации/старта волны и предполётная проверка
заявок), и `integrator_queue` (deferred второй заявки на тот же файл).

Правила:
- следующая волна не регистрируется и не стартует, пока все предыдущие не `integrated`;
- один файл принадлежит одному агенту: первая заявка держит зону, вторая получает
  `deferred` с причиной; в волне пересечение запрещено — часть работы выносится в подмодуль.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from swarmdeck.wire.errors import ErrorCode, SwarmError

INTEGRATED = "integrated"
FAILED = "failed"

PENDING = "pending"
DEFERRED = "deferred"

SUBMODULE_HINT = "вынесите пересечение в подмодуль, файл должен остаться за одним агентом"


@dataclass(frozen=True)
class ClaimDecision:
    """Решение по заявке агента: pending — зона свободна, deferred — файл уже за чужим агентом."""

    agent: str
    files: tuple[str, ...]
    status: str
    reason: str | None = None
    blocker: str | None = None
    shared: tuple[str, ...] = ()


def _as_files(value: Sequence[str] | Any) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise SwarmError(ErrorCode.validation_error, "заявка агента: список файлов должен быть списком")
    files: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise SwarmError(ErrorCode.validation_error, "заявка агента: путь файла должен быть строкой")
        if item not in files:
            files.append(item)
    return tuple(files)


def first_claim_conflict(
    files: Sequence[str], claims: Sequence[tuple[str, Sequence[str]]]
) -> tuple[str, tuple[str, ...]] | None:
    """Первая по порядку заявка, пересекающаяся с `files`: (метка владельца, общие пути)."""
    wanted = set(files)
    for label, other in claims:
        shared = tuple(sorted(wanted & set(other)))
        if shared:
            return label, shared
    return None


def plan_file_claims(
    claims: Sequence[tuple[str, Sequence[str]]],
) -> tuple[ClaimDecision, ...]:
    """Разложить заявки в порядке поступления: первая на файл — pending, следующие — deferred.

    Возвращает решение на каждую заявку, включая причину deferred и владельца зоны.
    """
    owners: dict[str, str] = {}
    decisions: list[ClaimDecision] = []
    for agent, raw_files in claims:
        files = _as_files(raw_files)
        shared: list[str] = []
        blockers: list[str] = []
        for path in files:
            owner = owners.get(path)
            if owner is not None:
                if path not in shared:
                    shared.append(path)
                if owner not in blockers:
                    blockers.append(owner)
        if shared:
            blocker = blockers[0]
            listed = ", ".join(f"«{path}»" for path in shared)
            reason = (
                f"конфликт зон с более ранней заявкой {blocker}: {listed}; "
                f"файл за одним агентом — {SUBMODULE_HINT}"
            )
            decisions.append(
                ClaimDecision(
                    agent=agent,
                    files=files,
                    status=DEFERRED,
                    reason=reason,
                    blocker=blocker,
                    shared=tuple(shared),
                )
            )
            continue
        for path in files:
            owners[path] = agent
        decisions.append(ClaimDecision(agent=agent, files=files, status=PENDING))
    return tuple(decisions)


def assert_claims_unique(claims: Sequence[tuple[str, Sequence[str]]]) -> None:
    """Строгий предполётный гейт: пересечение файлов в одной волне запрещено."""
    decisions = plan_file_claims(claims)
    conflicts = [decision for decision in decisions if decision.status == DEFERRED]
    if not conflicts:
        return
    first = conflicts[0]
    listed = ", ".join(f"«{path}»" for path in first.shared)
    raise SwarmError(
        ErrorCode.state_conflict,
        f"конфликт зон: {listed} заявлены и {first.blocker}, и {first.agent}; "
        f"файл за одним агентом — {SUBMODULE_HINT}",
    )


def previous_not_integrated(waves: Sequence[Any], seq: int) -> tuple[Any | None, str | None]:
    """Первая предыдущая волна, которая ещё не integrated: (волна, причина) или (None, None)."""
    for other in waves:
        if other.seq >= seq:
            continue
        if other.status == INTEGRATED:
            continue
        if other.status == FAILED:
            return other, (
                f"волна «{other.name}» в состоянии failed (красный прогон): волна {seq} не ставится, "
                "пока предыдущая не integrated"
            )
        return other, (
            f"волна «{other.name}» ещё не integrated ({other.status}): волна {seq} не ставится, "
            "пока предыдущая не integrated"
        )
    return None, None


def assert_previous_integrated(waves: Sequence[Any], seq: int) -> None:
    """Гейт «следующая волна только после интеграции предыдущей» с понятной ошибкой."""
    _wave, reason = previous_not_integrated(waves, seq)
    if reason is not None:
        raise SwarmError(ErrorCode.state_conflict, reason)


__all__ = [
    "DEFERRED",
    "FAILED",
    "INTEGRATED",
    "PENDING",
    "SUBMODULE_HINT",
    "ClaimDecision",
    "assert_claims_unique",
    "assert_previous_integrated",
    "first_claim_conflict",
    "plan_file_claims",
    "previous_not_integrated",
]