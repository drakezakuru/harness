"""verify-first: фиксированный пайплайн кодовой задачи и машинный гейт (L8-VERIFY-FIRST).

Правило пакета: кодовую задачу ведёт не «лид, раздавший куски», а пайплайн с жёстко
зафиксированным в коде порядком шагов:

    localize → test-design → code → run-tests → fix → (run-tests …)

Порядок и число шагов заданы константой ``PIPELINE``; LLM не выбирает следующий шаг —
он вызывается драйвером ``PipelineRunner`` в этом порядке. Единственный источник
«готово» — результаты проверок (тесты/линт/типы), разобранные ``machine_gate``.
Человеческое «лид посмотрел» в гейт не принимается: оно фиксируется как проигнорированное
и никогда не делает решение положительным (B40).

Минимальный протокол: каждый шаг даёт одну запись ``StageRecord``
(шаг, раунд, ok, деталь, проверки), весь прогон — ``PipelineRun.to_dict()``.
Параллельные единицы допустимы только при явной независимости (разные репозитории
или непересекающиеся файлы и фикстуры) и только со своей проверкой на единицу.

Точки подключения: ``services/qa_runner.py`` (разбор вывода команд проверок →
``checks_from_named``) и ``services/verify_first_pilot.py`` (пилот 5 задач).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

MAX_FIX_ROUNDS_DEFAULT = 2


class Stage(StrEnum):
    LOCALIZE = "localize"
    TEST_DESIGN = "test_design"
    CODE = "code"
    RUN_TESTS = "run_tests"
    FIX = "fix"


PIPELINE: tuple[Stage, ...] = (
    Stage.LOCALIZE,
    Stage.TEST_DESIGN,
    Stage.CODE,
    Stage.RUN_TESTS,
    Stage.FIX,
)


class CheckKind(StrEnum):
    TESTS = "tests"
    LINT = "lint"
    TYPES = "types"


REQUIRED_CHECKS: tuple[CheckKind, ...] = (CheckKind.TESTS, CheckKind.LINT, CheckKind.TYPES)

_CHECK_ALIASES: dict[str, CheckKind] = {
    "test": CheckKind.TESTS,
    "tests": CheckKind.TESTS,
    "pytest": CheckKind.TESTS,
    "lint": CheckKind.LINT,
    "ruff": CheckKind.LINT,
    "type": CheckKind.TYPES,
    "types": CheckKind.TYPES,
    "mypy": CheckKind.TYPES,
    "pyright": CheckKind.TYPES,
    "tsc": CheckKind.TYPES,
}


class VerifyFirstError(RuntimeError):
    """Базовый честный отказ verify-first (не заглушка)."""


class PipelineProtocolError(VerifyFirstError):
    """Шаг вернул чужой шаг или пропустил обязательный: протокол нарушен."""


class IndependenceError(VerifyFirstError):
    """Единицы не независимы или не имеют своей проверки — параллелизм запрещён."""


@dataclass(frozen=True)
class CheckOutcome:
    """Результат одной проверки. ``ok`` — из реального вывода, а не из слова «готово»."""

    kind: CheckKind
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind.value, "ok": self.ok, "detail": self.detail}


@dataclass(frozen=True)
class GateDecision:
    """Решение машинного гейта: готово только при зелёных тестах/линте/типах."""

    ready: bool
    satisfied: tuple[CheckKind, ...]
    missing: tuple[CheckKind, ...]
    failed: tuple[CheckKind, ...]
    ignored_approvals: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "satisfied": [kind.value for kind in self.satisfied],
            "missing": [kind.value for kind in self.missing],
            "failed": [kind.value for kind in self.failed],
            "ignored_approvals": list(self.ignored_approvals),
            "reasons": list(self.reasons),
        }


def machine_gate(
    checks: Mapping[CheckKind | str, CheckOutcome | bool],
    *,
    human_approval: str | None = None,
) -> GateDecision:
    """Гейт готовности: тесты + линт + типы обязаны быть зелёными.

    ``human_approval`` принимается только для фиксации: любое «лид посмотрел» /
    «одобрил» попадает в ``ignored_approvals`` и не влияет на ``ready``. Неизвестный
    ключ проверки не молча отбрасывается, а помечает гейт как неготовый.
    """
    normalized: dict[CheckKind, CheckOutcome] = {}
    rejected: list[str] = []
    for key, value in checks.items():
        kind = _coerce_kind(key)
        if kind is None:
            rejected.append(str(key))
            continue
        if isinstance(value, CheckOutcome):
            if value.kind != kind:
                rejected.append(f"{key}: неверный вид проверки {value.kind.value}")
                continue
            normalized[kind] = value
        else:
            normalized[kind] = CheckOutcome(kind, bool(value), "приведено из bool")

    satisfied = tuple(k for k in REQUIRED_CHECKS if k in normalized and normalized[k].ok)
    missing = tuple(k for k in REQUIRED_CHECKS if k not in normalized)
    failed = tuple(k for k in REQUIRED_CHECKS if k in normalized and not normalized[k].ok)
    ignored = (human_approval,) if human_approval else ()
    reasons: list[str] = []
    if missing:
        reasons.append("нет результатов проверок: " + ", ".join(k.value for k in missing))
    if failed:
        reasons.append("проверки красные: " + ", ".join(k.value for k in failed))
    if rejected:
        reasons.append("неизвестные проверки: " + ", ".join(rejected))
    if ignored:
        reasons.append("одобрение человека не является проверкой и проигнорировано")
    return GateDecision(
        ready=not (missing or failed or rejected),
        satisfied=satisfied,
        missing=missing,
        failed=failed,
        ignored_approvals=ignored,
        reasons=tuple(reasons),
    )


def checks_from_named(
    runs: Mapping[str, bool],
    *,
    detail: Mapping[str, str] | None = None,
) -> dict[CheckKind, CheckOutcome]:
    """Именованные результаты прогонов (например, ``RunResult.green`` qa-runner) → проверки гейта.

    Имена приводятся через ``_CHECK_ALIASES``. Неизвестное имя не превращается в зелёную
    проверку: оно остаётся вне словаря, и ``machine_gate`` честно видит её отсутствие.
    """
    notes = detail or {}
    result: dict[CheckKind, CheckOutcome] = {}
    for name, ok in runs.items():
        kind = _coerce_kind(name)
        if kind is None:
            continue
        result[kind] = CheckOutcome(kind, bool(ok), notes.get(name, ""))
    return result


def _coerce_kind(value: CheckKind | str) -> CheckKind | None:
    if isinstance(value, CheckKind):
        return value
    text = str(value).strip().lower()
    if text in _CHECK_ALIASES:
        return _CHECK_ALIASES[text]
    for kind in CheckKind:
        if text == kind.value:
            return kind
    return None


@dataclass(frozen=True)
class StageResult:
    """Ответ обработчика шага. ``stage`` обязана совпадать с шагом, который вызвал драйвер."""

    stage: Stage
    ok: bool
    detail: str = ""
    checks: tuple[CheckOutcome, ...] = ()


@dataclass(frozen=True)
class StageRecord:
    """Минимальная запись протокола: один шаг одного раунда."""

    stage: Stage
    round: int
    ok: bool
    detail: str = ""
    checks: tuple[CheckOutcome, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "round": self.round,
            "ok": self.ok,
            "detail": self.detail,
            "checks": [check.to_dict() for check in self.checks],
        }


@dataclass
class PipelineContext:
    """Общий контекст прогона: данные задачи и накопленный протокол."""

    task_id: str
    data: dict[str, Any] = field(default_factory=dict)
    records: list[StageRecord] = field(default_factory=list)


@dataclass(frozen=True)
class PipelineRun:
    task_id: str
    records: tuple[StageRecord, ...]
    decision: GateDecision
    fix_rounds: int

    @property
    def ready(self) -> bool:
        return self.decision.ready

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "records": [record.to_dict() for record in self.records],
            "decision": self.decision.to_dict(),
            "fix_rounds": self.fix_rounds,
            "ready": self.ready,
        }


StageHandler = Callable[[PipelineContext], StageResult]


class PipelineRunner:
    """Драйвер фиксированного пайплайна. Шаги не выбираются вызывающим и не выбираются LLM."""

    def __init__(
        self,
        handlers: Mapping[Stage, StageHandler],
        *,
        max_fix_rounds: int = MAX_FIX_ROUNDS_DEFAULT,
        gate: Callable[[Mapping[CheckKind | str, CheckOutcome | bool]], GateDecision] | None = None,
    ) -> None:
        if max_fix_rounds < 1:
            raise ValueError("max_fix_rounds: >= 1")
        missing = [stage.value for stage in PIPELINE if stage not in handlers]
        if missing:
            raise ValueError("нет обработчиков шагов: " + ", ".join(missing))
        self._handlers = dict(handlers)
        self._max_fix_rounds = max_fix_rounds
        self._gate = gate or (lambda checks: machine_gate(checks))

    def run(
        self,
        task_id: str,
        *,
        initial: Mapping[str, Any] | None = None,
        human_approval: str | None = None,
    ) -> PipelineRun:
        ctx = PipelineContext(task_id, dict(initial or {}))
        for stage in (Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE):
            result = self._call(stage, ctx)
            self._record(ctx, result, round=1)
            if not result.ok:
                return self._finish(ctx, 0, human_approval)

        latest = self._call(Stage.RUN_TESTS, ctx)
        self._record(ctx, latest, round=1)
        checks = self._collect(ctx)
        decision = self._gate(checks)
        fix_rounds = 0

        while not decision.ready and fix_rounds < self._max_fix_rounds:
            fix = self._call(Stage.FIX, ctx)
            self._record(ctx, fix, round=fix_rounds + 1)
            rerun = self._call(Stage.RUN_TESTS, ctx)
            self._record(ctx, rerun, round=fix_rounds + 2)
            checks = self._collect(ctx)
            decision = self._gate(checks)
            fix_rounds += 1

        return self._finish(ctx, fix_rounds, human_approval, decision=decision)

    def _call(self, stage: Stage, ctx: PipelineContext) -> StageResult:
        result = self._handlers[stage](ctx)
        if result.stage is not stage:
            raise PipelineProtocolError(
                f"шаг {stage.value} вернул {result.stage.value}: порядок шагов не выбирается обработчиком"
            )
        return result

    @staticmethod
    def _record(ctx: PipelineContext, result: StageResult, *, round: int) -> None:
        ctx.records.append(StageRecord(result.stage, round, result.ok, result.detail, result.checks))

    @staticmethod
    def _collect(ctx: PipelineContext) -> dict[CheckKind, CheckOutcome]:
        latest: dict[CheckKind, CheckOutcome] = {}
        for record in ctx.records:
            for check in record.checks:
                latest[check.kind] = check
        return latest

    def _finish(
        self,
        ctx: PipelineContext,
        fix_rounds: int,
        human_approval: str | None,
        *,
        decision: GateDecision | None = None,
    ) -> PipelineRun:
        verdict = decision or machine_gate(self._collect(ctx), human_approval=human_approval)
        if human_approval and decision is not None:
            verdict = GateDecision(
                ready=verdict.ready,
                satisfied=verdict.satisfied,
                missing=verdict.missing,
                failed=verdict.failed,
                ignored_approvals=(*verdict.ignored_approvals, human_approval),
                reasons=(*verdict.reasons, "одобрение человека не является проверкой и проигнорировано"),
            )
        return PipelineRun(ctx.task_id, tuple(ctx.records), verdict, fix_rounds)


@dataclass(frozen=True)
class Unit:
    """Единица параллельной работы: репозиторий, файлы, фикстуры и своя проверка."""

    name: str
    repo: str
    files: tuple[str, ...]
    check: str | None = None
    fixtures: tuple[str, ...] = ()


def parallel_units(units: Sequence[Unit]) -> tuple[Unit, ...]:
    """Разрешить параллелизм только для независимых единиц со своей проверкой каждой."""
    result = tuple(units)
    if len(result) < 2:
        return result
    for unit in result:
        if not unit.check or not unit.check.strip():
            raise IndependenceError(f"единица {unit.name}: нет своей проверки")
    for index, left in enumerate(result):
        for right in result[index + 1:]:
            same_repo = left.repo == right.repo
            shared_files = set(left.files) & set(right.files)
            shared_fixtures = set(left.fixtures) & set(right.fixtures)
            if same_repo and (shared_files or shared_fixtures):
                overlap = sorted(shared_files | shared_fixtures)
                raise IndependenceError(
                    f"единицы {left.name} и {right.name} зависимы: общие {', '.join(overlap)}"
                )
    return result


__all__ = [
    "CheckKind",
    "CheckOutcome",
    "GateDecision",
    "IndependenceError",
    "MAX_FIX_ROUNDS_DEFAULT",
    "PIPELINE",
    "PipelineContext",
    "PipelineProtocolError",
    "PipelineRun",
    "PipelineRunner",
    "Stage",
    "StageHandler",
    "StageRecord",
    "StageResult",
    "Unit",
    "VerifyFirstError",
    "checks_from_named",
    "machine_gate",
    "parallel_units",
]
