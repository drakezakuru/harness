"""B16: «остановлено» — только после подтверждений всех обязательных участников.

Чистое решение по состоянию барьера СТОП. Неподтверждённый участник, незаконфигурированный участник и
пустой реестр никогда не дают зелёного статуса: итог `degraded` с честным списком.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from dontdo.guards.base import GuardViolation

REQUESTED = "requested"
IN_PROGRESS = "in_progress"
STOPPED = "stopped"
DEGRADED = "degraded"


def barrier_state(
    required: Collection[str], acks: Mapping[str, str], *, past_deadline: bool
) -> str:
    """requested / in_progress / stopped / degraded по подтверждениям на ЭТУ эпоху остановки."""
    if not required:
        return DEGRADED  # пустой реестр участников — не повод считать всё остановленным
    relevant = {p: acks[p] for p in required if p in acks}
    if len(relevant) == len(set(required)):
        return STOPPED if all(state == "stopped" for state in relevant.values()) else DEGRADED
    if past_deadline:
        return DEGRADED
    return IN_PROGRESS if relevant else REQUESTED


def pending_participants(required: Collection[str], acks: Mapping[str, str]) -> list[str]:
    return sorted(p for p in set(required) if p not in acks)


def require_resumable(state: str) -> None:
    """Снять СТОП можно только с подтверждённого `stopped`; degraded — сначала сверка."""
    if state != STOPPED:
        raise GuardViolation(
            "B16",
            "остановка не подтверждена всеми участниками: сначала сверка",
            code="state_conflict",
        )
