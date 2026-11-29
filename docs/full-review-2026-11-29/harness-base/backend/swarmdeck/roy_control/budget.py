"""Бюджетные ворота очереди роя.

Логика цен и проверок живёт в `swarmdeck.services.roy_budget`; тонкий модуль
оставлен в `roy_control`, чтобы `queue.claim` не тянул финансовый сервис напрямую
и точка расширения оставалась одна.
"""

from __future__ import annotations

from swarmdeck.services.roy_budget import (  # noqa: F401 — публичные ворота модуля
    JobBudget,
    claim_reason,
    evaluate_job_budget,
    job_budget,
)
