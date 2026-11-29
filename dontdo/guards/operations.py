"""B29/B30: внешние действия — без слепого повтора, без «неуспеха» по таймауту, без платной отправки без резерва.

Guards не знают о БД: вызывающий передаёт состояние операции строками.
"""

from __future__ import annotations

from dontdo.guards.base import GuardViolation

_UNRESOLVED = frozenset({"dispatched", "unknown"})


def forbid_blind_retry(*, safety: str, state: str, provider_window_ok: bool = False) -> None:
    """B30: действие с неизвестным исходом не повторяется без сверки.

    Только чтение повторяется свободно; удалённая идемпотентность — лишь в доказанном окне провайдера.
    """
    if state not in _UNRESOLVED or safety == "read_only":
        return
    if safety == "nonrepeatable" or not provider_window_ok:
        raise GuardViolation(
            "B30",
            "исход неизвестен: сначала сверка у сервиса, затем вопрос владельцу",
            code="operation_unknown",
        )


def require_failure_evidence(evidence_id: object | None) -> None:
    """B30: `failed` требует доказательства неуспеха (отказ сервиса / доказанная неотправка)."""
    if evidence_id is None:
        raise GuardViolation(
            "B30", "неуспех внешнего действия нужно доказать, таймаут не доказательство",
            code="validation_error",
        )


def require_reconcile_evidence(evidence_id: object | None) -> None:
    """B30: unknown → succeeded/failed только по проверяемому доказательству."""
    if evidence_id is None:
        raise GuardViolation(
            "B30", "сверка неизвестного исхода требует доказательства", code="validation_error"
        )


def forbid_paid_dispatch_without_reservation(*, paid: bool, reservation_id: object | None) -> None:
    """B29: платный вызов без резерва бюджета запрещён."""
    if paid and reservation_id is None:
        raise GuardViolation(
            "B29", "платное действие без резерва бюджета запрещено", code="budget_unknown"
        )


def require_unsent_proof(
    *,
    operation_state: str | None,
    evidence_id: object | None,
    attempt_state: str,
    attempt_sent: str,
) -> None:
    """B29: резерв освобождается только после ДОКАЗАННОЙ неотправки.

    Доказательство — операция закрыта как failed с evidence, а попытка final с sent=no. Таймер,
    слова клиента и отмена с неясным исходом доказательством не являются.
    """
    proven = (
        operation_state == "failed"
        and evidence_id is not None
        and attempt_state == "final"
        and attempt_sent == "no"
    )
    if not proven:
        raise GuardViolation(
            "B29", "неотправка не доказана: резерв остаётся до сверки", code="state_conflict"
        )
