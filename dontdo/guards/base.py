from __future__ import annotations


class GuardViolation(Exception):
    """Нарушена граница из ЗАПРЕТЫ.md.

    `rule` — номер пункта («B29»), `code` — код ошибки Wire v0.2 (`budget_unknown`, …),
    `message` — по-русски и без значений (без секретов и пользовательского ввода).
    """

    def __init__(self, rule: str, message: str, *, code: str = "forbidden") -> None:
        super().__init__(f"{rule}: {message}")
        self.rule = rule
        self.message = message
        self.code = code
