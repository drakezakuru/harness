"""Guards: проверки, которые остальной код вызывает, а не дублирует у себя.

Guards не зависят от swarmdeck (зависимость идёт в обратную сторону): нарушение
сообщается `GuardViolation` с номером пункта реестра и кодом ошибки Wire v0.2.
"""

from dontdo.guards.base import GuardViolation

__all__ = ["GuardViolation"]
