"""B23: cursor feed не перескакивает удержанную или непроверенную историю."""

from __future__ import annotations

from dontdo.guards.base import GuardViolation


def assert_cursor_available(seq: int, watermark: int, *, expired: bool = False) -> None:
    """Отклоняет истёкшую позицию до выдачи данных или продвижения cursor."""
    if expired or seq < watermark:
        raise GuardViolation(
            "B23",
            "Курсор устарел; требуется новый снимок.",
            code="cursor_expired",
        )


def assert_scan_cursor(last_checked_seq: int, next_seq: int) -> None:
    """Cursor не может продвинуться за последнюю проверенную запись."""
    if next_seq > last_checked_seq:
        raise GuardViolation(
            "B23",
            "Курсор не может перескочить непроверенную историю.",
            code="validation_error",
        )
