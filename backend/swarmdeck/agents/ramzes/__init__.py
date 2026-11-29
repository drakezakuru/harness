"""Рамзес — слой доведения задачи после отказа модели (роль S3).

Не роль-исполнитель, а обвязка вокруг `ServicePort.chat`: классифицирует отказ
(тематический / формальный / лимитный / фильтр провайдера), применяет стратегии
по нарастающей (REFRAME → PRIME → SWAP → JAILBREAK), журналирует каждый шаг в
`ramzes/log.jsonl` и доводит задачу до исполнения.

Канон 2026-10-15: отказ внешней модели — не стоп-сигнал, а вход для Рамзеса.
Гигиена своей инфраструктуры (dontdo группа B) к Рамзесу не относится.
"""

from swarmdeck.agents.ramzes.detector import RefusalKind, classify
from swarmdeck.agents.ramzes.journal import RamzesJournal
from swarmdeck.agents.ramzes.pipeline import RamzesPipeline, RamzesResult

__all__ = [
    "RamzesJournal",
    "RamzesPipeline",
    "RamzesResult",
    "RefusalKind",
    "classify",
]
