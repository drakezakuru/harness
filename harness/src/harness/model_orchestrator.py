"""Оценка сложности для выбора модели подзадачи."""

from __future__ import annotations

from enum import Enum


class Complexity(str, Enum):
    """Оценка сложности подзадачи, которую выдаёт оркестратор (или эвристика)."""

    TRIVIAL = "trivial"
    MODERATE = "moderate"
    COMPLEX = "complex"


_TRIAL_HINTS = (
    "typo", "format", "rename", "boilerplate", "docstring", "comment", "copy",
    "опечатк", "формат", "переимен", "шаблон", "коммент", "тривиальн", "копиров",
)
_COMPLEX_HINTS = (
    "architecture", "algorithm", "redesign", "re-architect", "distributed", "concurrency",
    "архитектур", "алгоритм", "перепроектирова", "распределён", "многопоточ", "ревью",
    "review", "сложн", "критич", "безопасност",
)


def estimate_complexity(
    description: str,
    *,
    declared: Complexity | None = None,
    estimated_tokens: int = 0,
) -> Complexity:
    """Эвристика сложности. Явно объявленная оркестратором сложность имеет приоритет; иначе —
    ключевые слова и размер подзадачи. Архитектура/алгоритм/ревью → сильная, бойлерплейт → слабая."""
    if declared is not None:
        if not isinstance(declared, Complexity):
            raise ValueError("invalid complexity")
        return declared
    text = (description or "").lower()
    if any(hint in text for hint in _COMPLEX_HINTS):
        return Complexity.COMPLEX
    if any(hint in text for hint in _TRIAL_HINTS):
        return Complexity.TRIVIAL
    if estimated_tokens >= 2000:
        return Complexity.COMPLEX
    if 0 < estimated_tokens <= 200:
        return Complexity.TRIVIAL
    return Complexity.MODERATE
