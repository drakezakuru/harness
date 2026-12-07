"""Авто-оркестрация по моделям: сильная модель-оркестратор декомпозирует задачу и раздаёт
подзадачи более слабым/дешёвым моделям по сложности, контролирует качество и эскалирует.

Три независимых механизма (тесты покрывают каждый отдельно):

* ``route`` — детерминированная маршрутизация «сложность → tier», budget-aware (при нехватке
  бюджета или недоступности модели сползаем на более дешёвый tier);
* ``ModelOrchestrator.run`` — выполнение с контролем качества: результат слабой модели, не
  прошедший ``QualityGate``, эскалируется сильной; отказ модели (``ModelError``) — fallback
  на другую модель с пометкой в отчёте;
* ``model_per_step`` / ``suggest_workers`` — интеграция с conductor (модель на шаг) и auto-scaling.

Расход считается тем же ``cost_usd``, что и в остальном харнесе; ``Budget`` общий с лимитами.
Никаких секретов и сетевых вызовов внутри модуля нет — модели внедряются через ``Model``.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol

from sqwidix.config import ModelConfig
from sqwidix.limits import Budget
from sqwidix.model import Model, ModelError, ModelReply, cost_usd


class Tier(str, Enum):
    """Tier-реестр: слабая/средняя/сильная модель."""

    WEAK = "weak"
    MEDIUM = "medium"
    STRONG = "strong"


class Complexity(str, Enum):
    """Оценка сложности подзадачи, которую выдаёт оркестратор (или эвристика)."""

    TRIVIAL = "trivial"
    MODERATE = "moderate"
    COMPLEX = "complex"


_TIER_RANK: dict[Tier, int] = {Tier.WEAK: 0, Tier.MEDIUM: 1, Tier.STRONG: 2}
_TIER_BY_RANK = {rank: tier for tier, rank in _TIER_RANK.items()}
_COMPLEXITY_TIER: dict[Complexity, Tier] = {
    Complexity.TRIVIAL: Tier.WEAK,
    Complexity.MODERATE: Tier.MEDIUM,
    Complexity.COMPLEX: Tier.STRONG,
}
_TRIAL_HINTS = (
    "typo", "format", "rename", "boilerplate", "docstring", "comment", "copy",
    "опечатк", "формат", "переимен", "шаблон", "коммент", "тривиальн", "копиров",
)
_COMPLEX_HINTS = (
    "architecture", "algorithm", "redesign", "re-architect", "distributed", "concurrency",
    "архитектур", "алгоритм", "перепроектирова", "распределён", "многопоточ", "ревью",
    "review", "сложн", "критич", "безопасност",
)


@dataclass(frozen=True)
class ModelSpec:
    """Описание модели в tier-реестре: идентификатор, tier, цена за 1M токенов, качество 0..1."""

    ref: str
    tier: Tier
    input_usd_per_mtok: float = 0.0
    output_usd_per_mtok: float = 0.0
    quality: float = 0.5

    def __post_init__(self) -> None:
        if not isinstance(self.ref, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/++-]{0,127}", self.ref):
            raise ValueError("invalid model ref")
        if not isinstance(self.tier, Tier):
            raise ValueError("invalid tier")  # noqa: TRY004 — единый ValueError для конфигурации реестра
        for value in (self.input_usd_per_mtok, self.output_usd_per_mtok):
            if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
                raise ValueError("invalid model price")
        if isinstance(self.quality, bool) or not isinstance(self.quality, int | float) or not 0.0 <= self.quality <= 1.0:
            raise ValueError("invalid model quality")

    def estimate_cost(self, input_tokens: int = 0, output_tokens: int = 0) -> float:
        """Оценка стоимости по тем же правилам, что и ``harness.model.cost_usd``."""
        cfg = ModelConfig(
            model=self.ref,
            input_usd_per_mtok=self.input_usd_per_mtok,
            output_usd_per_mtok=self.output_usd_per_mtok,
        )
        return cost_usd(cfg, ModelReply("", input_tokens, output_tokens))


class TierRegistry:
    """Реестр моделей с tier-ами. Регистрация идемпотентна: повтор того же описания — no-op,
    конфликтующее описание того же ref — ошибка (не тихая подмена)."""

    def __init__(self) -> None:
        self._models: dict[str, ModelSpec] = {}
        self._available: dict[str, bool] = {}

    def register(self, spec: ModelSpec, *, available: bool = True) -> None:
        existing = self._models.get(spec.ref)
        if existing is not None:
            if existing != spec:
                raise ValueError(f"model {spec.ref}: conflicting re-registration")
            self._available[spec.ref] = self._available[spec.ref] and available
            return
        self._models[spec.ref] = spec
        self._available[spec.ref] = bool(available)

    def mark_unavailable(self, ref: str) -> None:
        """Отказ модели делает её недоступной для всех последующих маршрутизаций."""
        if ref in self._available:
            self._available[ref] = False

    def is_available(self, ref: str) -> bool:
        return self._available.get(ref, False)

    def get(self, ref: str) -> ModelSpec | None:
        return self._models.get(ref)

    def models_for(self, tier: Tier) -> list[ModelSpec]:
        """Доступные модели tier-а: дешевле → выше качество → ref (детерминированный порядок)."""
        models = [
            spec for ref, spec in self._models.items()
            if spec.tier == tier and self._available.get(ref, False)
        ]
        return sorted(
            models,
            key=lambda spec: (
                spec.input_usd_per_mtok + spec.output_usd_per_mtok,
                -spec.quality,
                spec.ref,
            ),
        )

    def pick(
        self,
        tier: Tier,
        *,
        remaining_usd: float | None = None,
        exclude: frozenset[str] | set[str] = frozenset(),
        max_estimated_tokens: int = 0,
    ) -> ModelSpec | None:
        """Взять лучшую доступную модель tier-а, укладывающуюся в остаток бюджета (если задан)."""
        for spec in self.models_for(tier):
            if spec.ref in exclude:
                continue
            if remaining_usd is not None and spec.estimate_cost(max_estimated_tokens, max_estimated_tokens) > remaining_usd:
                continue
            return spec
        return None


@dataclass(frozen=True)
class Subtask:
    id: str
    description: str
    complexity: Complexity
    estimated_tokens: int = 0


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


_DECOMPOSE_SYSTEM = (
    "Ты сильная модель-оркестратор. Разбей задачу на подзадачи. Ответь только JSON-массивом "
    "объектов: {\"id\": \"s1\", \"description\": \"...\", \"complexity\": \"trivial|moderate|complex\", "
    "\"estimated_tokens\": 0}."
)


def _extract_json_array(text: str) -> list[object] | None:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    start, end = cleaned.find("["), cleaned.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(cleaned[start:end + 1])
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, list) else None


def parse_subtasks(text: str, goal: str) -> list[Subtask]:
    """Разбор ответа оркестратора. Некорректный/пустой ответ → одна подзадача с эвристической
    сложностью: безопасный дефолт — не потерять задачу и не недооценить сложность."""
    items = _extract_json_array(text)
    if items is None:
        return [Subtask("s1", goal, estimate_complexity(goal))]
    result: list[Subtask] = []
    for index, obj in enumerate(items, 1):
        if not isinstance(obj, dict):
            continue
        description = obj.get("description") or obj.get("goal") or obj.get("title")
        if not isinstance(description, str) or not description.strip():
            continue
        declared: Complexity | None = None
        raw_complexity = obj.get("complexity")
        if isinstance(raw_complexity, str):
            try:
                declared = Complexity(raw_complexity.strip().lower())
            except ValueError:
                declared = None
        tokens = obj.get("estimated_tokens", 0)
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            tokens = 0
        sid = obj.get("id")
        if not isinstance(sid, str) or not sid:
            sid = f"s{index}"
        result.append(
            Subtask(sid, description.strip(), estimate_complexity(description, declared=declared, estimated_tokens=tokens), tokens)
        )
    return result or [Subtask("s1", goal, estimate_complexity(goal))]


def decompose(goal: str, orchestrator: Model) -> list[Subtask]:
    """Сильная модель-оркестратор декомпозирует задачу. Отказ/мусорный ответ — безопасный дефолт
    ``parse_subtasks`` (одна подзадача, сложность по эвристике), а не падение всего роя."""
    messages = [
        {"role": "system", "content": _DECOMPOSE_SYSTEM},
        {"role": "user", "content": str(goal)},
    ]
    try:
        reply: ModelReply = orchestrator.complete(messages)
    except ModelError:
        return [Subtask("s1", str(goal), estimate_complexity(str(goal)))]
    return parse_subtasks(reply.text, str(goal))


def subtask_messages(subtask: Subtask) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": "Ты исполнитель подзадачи. Верни готовый результат без пояснений."},
        {
            "role": "user",
            "content": f"Подзадача {subtask.id} (сложность {subtask.complexity.value}): {subtask.description}",
        },
    ]


def _lower_or_equal(tier: Tier) -> list[Tier]:
    rank = _TIER_RANK[tier]
    return [_TIER_BY_RANK[r] for r in range(rank, -1, -1)]


def _higher(tier: Tier) -> Tier | None:
    rank = _TIER_RANK[tier] + 1
    return _TIER_BY_RANK.get(rank)


@dataclass(frozen=True)
class Assignment:
    subtask_id: str
    model_ref: str
    tier: Tier
    estimated_cost_usd: float


def route(
    subtask: Subtask,
    registry: TierRegistry,
    *,
    remaining_usd: float | None = None,
    exclude: frozenset[str] | set[str] = frozenset(),
    allow_escalation: bool = False,
) -> ModelSpec | None:
    """«Сложность → tier»: тривиальная правка → слабая дешёвая, архитектура/ревью → сильная.
    При нехватке бюджета/недоступности — сползание на более дешёвый tier (или, для fallback,
    ``allow_escalation=True`` — на более сильный, если дешевле ничего не осталось)."""
    target = _COMPLEXITY_TIER[subtask.complexity]
    order = _lower_or_equal(target)
    if allow_escalation:
        order = [*order, *[_TIER_BY_RANK[r] for r in range(_TIER_RANK[target] + 1, len(_TIER_RANK))]]
    for tier in order:
        spec = registry.pick(
            tier,
            remaining_usd=remaining_usd,
            exclude=exclude,
            max_estimated_tokens=subtask.estimated_tokens,
        )
        if spec is not None:
            return spec
    return None


@dataclass(frozen=True)
class QualityResult:
    accepted: bool
    score: float
    reason: str


class QualityGate(Protocol):
    def evaluate(self, subtask: Subtask, text: str) -> QualityResult: ...


class HeuristicQualityGate:
    """Базовый контроль качества: пустой результат и маркеры «не сделано» не принимаются."""

    def __init__(self, forbidden: tuple[str, ...] = ("todo", "placeholder", "не могу", "i can't", "error:")) -> None:
        self._forbidden = tuple(mark.lower() for mark in forbidden)

    def evaluate(self, subtask: Subtask, text: str) -> QualityResult:
        value = (text or "").strip()
        if not value:
            return QualityResult(False, 0.0, "пустой результат")
        lowered = value.lower()
        for mark in self._forbidden:
            if mark in lowered:
                return QualityResult(False, 0.2, f"маркер незавершённости: {mark}")
        return QualityResult(True, 1.0, "ok")


class ModelResolver(Protocol):
    def resolve(self, ref: str) -> Model: ...


class DictResolver:
    """Сопоставление ref → модель (инъекция зависимостей для тестов и рантайма)."""

    def __init__(self, models: dict[str, Model]) -> None:
        self._models = dict(models)

    def resolve(self, ref: str) -> Model:
        try:
            return self._models[ref]
        except KeyError as exc:
            raise ModelError(f"нет модели {ref}") from exc


@dataclass
class OrchestrationReport:
    assignments: list[Assignment] = field(default_factory=list)
    results: dict[str, str] = field(default_factory=dict)
    escalations: list[tuple[str, str, str]] = field(default_factory=list)  # (subtask, было, стало)
    fallbacks: list[tuple[str, str]] = field(default_factory=list)  # (subtask, отказавшая модель)
    quality_rejects: list[str] = field(default_factory=list)
    total_cost_usd: float = 0.0
    stopped_reason: str | None = None  # budget | no_model


class ConcurrencyLimiter:
    """Auto-scaling граница: не больше ``limit`` одновременных вызовов моделей."""

    def __init__(self, limit: int = 1) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 64:
            raise ValueError("concurrency limit must be 1..64")
        self._limit = limit
        self._semaphore = threading.BoundedSemaphore(limit)
        self._lock = threading.Lock()
        self._in_use = 0

    @contextmanager
    def slot(self) -> Iterator[None]:
        with self._semaphore:
            with self._lock:
                self._in_use += 1
            try:
                yield
            finally:
                with self._lock:
                    self._in_use -= 1

    @property
    def in_use(self) -> int:
        with self._lock:
            return self._in_use


def suggest_workers(pending: int, *, min_workers: int = 1, max_workers: int = 8) -> int:
    """Сколько воркеров поднять под ожидающие подзадачи (auto-scaling), с жёсткими границами."""
    if any(isinstance(x, bool) or not isinstance(x, int) for x in (pending, min_workers, max_workers)):
        raise ValueError("workers arguments must be integers")
    if min_workers < 0 or max_workers < min_workers:
        raise ValueError("invalid worker bounds")
    return min(max_workers, max(min_workers, pending))


class ModelOrchestrator:
    """Сильная модель декомпозирует задачу, слабые исполняют по сложности, качество контролируется,
    неуспех эскалируется сильной или откатывается на другую модель (fallback)."""

    def __init__(
        self,
        registry: TierRegistry,
        orchestrator_model: Model,
        resolver: ModelResolver,
        *,
        quality_gate: QualityGate | None = None,
        budget: Budget | None = None,
        max_cost_usd: float | None = None,
        max_escalations: int = 1,
        concurrency: int = 1,
    ) -> None:
        if isinstance(max_escalations, bool) or not isinstance(max_escalations, int) or max_escalations < 0:
            raise ValueError("max_escalations must be a non-negative integer")
        if max_cost_usd is not None and (
            isinstance(max_cost_usd, bool) or not isinstance(max_cost_usd, int | float) or max_cost_usd <= 0
        ):
            raise ValueError("max_cost_usd must be positive")
        self._registry = registry
        self._orchestrator = orchestrator_model
        self._resolver = resolver
        self._gate = quality_gate or HeuristicQualityGate()
        self._budget = budget or Budget()
        self._max_cost_usd = max_cost_usd
        self._max_escalations = max_escalations
        self._limiter = ConcurrencyLimiter(concurrency)

    def _remaining(self) -> float | None:
        if self._max_cost_usd is None:
            return None
        return max(0.0, self._max_cost_usd - self._budget.usd)

    def plan(self, goal: str) -> list[Assignment]:
        """Декомпозиция + маршрутизация без выполнения: «модель на шаг» для conductor."""
        assignments: list[Assignment] = []
        for subtask in decompose(goal, self._orchestrator):
            spec = route(subtask, self._registry, remaining_usd=self._remaining())
            if spec is None:
                continue
            assignments.append(
                Assignment(subtask.id, spec.ref, spec.tier, spec.estimate_cost(subtask.estimated_tokens, subtask.estimated_tokens))
            )
        return assignments

    def run(self, goal: str) -> OrchestrationReport:
        report = OrchestrationReport()
        for subtask in decompose(goal, self._orchestrator):
            self._run_subtask(subtask, report)
            if report.stopped_reason is not None:
                break
        report.total_cost_usd = self._budget.usd
        return report

    def _run_subtask(self, subtask: Subtask, report: OrchestrationReport) -> OrchestrationReport:
        spec = route(subtask, self._registry, remaining_usd=self._remaining())
        if spec is None:
            report.stopped_reason = "budget" if self._remaining() is not None else "no_model"
            return report
        failed: set[str] = set()
        escalations = 0
        messages = subtask_messages(subtask)
        while True:
            if self._max_cost_usd is not None and self._remaining() is not None and self._remaining() <= 0:
                report.stopped_reason = "budget"
                return report
            try:
                model = self._resolver.resolve(spec.ref)
                with self._limiter.slot():
                    reply = model.complete(messages)
            except ModelError:
                self._registry.mark_unavailable(spec.ref)
                failed.add(spec.ref)
                report.fallbacks.append((subtask.id, spec.ref))
                next_spec = route(
                    subtask, self._registry, remaining_usd=self._remaining(),
                    exclude=frozenset(failed), allow_escalation=True,
                )
                if next_spec is None:
                    report.stopped_reason = "no_model"
                    return report
                spec = next_spec
                continue
            cost = spec.estimate_cost(reply.input_tokens, reply.output_tokens)
            if self._max_cost_usd is not None and self._budget.usd + cost > self._max_cost_usd:
                report.stopped_reason = "budget"
                return report
            self._budget.add_usd(cost)
            quality = self._gate.evaluate(subtask, reply.text)
            report.assignments.append(
                Assignment(subtask.id, spec.ref, spec.tier, cost)
            )
            if not quality.accepted:
                report.quality_rejects.append(subtask.id)
                stronger_ref = _higher(spec.tier)
                stronger = (
                    self._registry.pick(stronger_ref, remaining_usd=self._remaining(), exclude=frozenset(failed))
                    if stronger_ref is not None else None
                )
                if stronger is not None and escalations < self._max_escalations:
                    report.escalations.append((subtask.id, spec.ref, stronger.ref))
                    escalations += 1
                    spec = stronger
                    continue
            report.results[subtask.id] = reply.text
            return report


def model_per_step(
    steps: list[Subtask],
    registry: TierRegistry,
    *,
    remaining_usd: float | None = None,
) -> dict[str, str]:
    """Интеграция с conductor: ``model per step`` — ref модели для каждого шага плана."""
    mapping: dict[str, str] = {}
    for step in steps:
        spec = route(step, registry, remaining_usd=remaining_usd)
        if spec is not None:
            mapping[step.id] = spec.ref
    return mapping
