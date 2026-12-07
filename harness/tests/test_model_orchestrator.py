"""H-MODEL-ORCH: маршрутизация по сложности, эскалация качества, бюджет, fallback."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import FakeModel

from sqwidix.model import ModelError, ModelReply
from sqwidix.model_orchestrator import (
    Assignment,
    Complexity,
    ConcurrencyLimiter,
    DictResolver,
    HeuristicQualityGate,
    ModelOrchestrator,
    ModelSpec,
    Subtask,
    Tier,
    TierRegistry,
    decompose,
    estimate_complexity,
    model_per_step,
    parse_subtasks,
    route,
    suggest_workers,
)


def registry() -> TierRegistry:
    reg = TierRegistry()
    reg.register(ModelSpec("weak/flash", Tier.WEAK, 0.1, 0.2, 0.4))
    reg.register(ModelSpec("medium/pro", Tier.MEDIUM, 1.0, 2.0, 0.7))
    reg.register(ModelSpec("strong/reasoning", Tier.STRONG, 10.0, 20.0, 0.95))
    return reg


def decomposition(description: str, complexity: str) -> str:
    return json.dumps([{"id": "s1", "description": description, "complexity": complexity}])


# --- tier-реестр -----------------------------------------------------------------------------------


def test_model_spec_estimate_cost_matches_cost_usd():
    spec = ModelSpec("m", Tier.WEAK, 2.0, 3.0, 0.5)
    assert spec.estimate_cost(1000, 2000) == pytest.approx((1000 * 2 + 2000 * 3) / 1_000_000)


def test_registry_is_idempotent_and_validated():
    reg = TierRegistry()
    spec = ModelSpec("weak/flash", Tier.WEAK, 0.1, 0.2, 0.4)
    reg.register(spec)
    reg.register(spec)
    assert reg.get("weak/flash") == spec
    assert [s.ref for s in reg.models_for(Tier.WEAK)] == ["weak/flash"]
    with pytest.raises(ValueError, match="conflicting"):
        reg.register(ModelSpec("weak/flash", Tier.WEAK, 9.0, 9.0, 0.9))
    with pytest.raises(ValueError, match="quality"):
        ModelSpec("bad", Tier.WEAK, quality=2.0)
    with pytest.raises(ValueError, match="price"):
        ModelSpec("bad", Tier.WEAK, input_usd_per_mtok=-1)


def test_unavailable_model_is_not_picked():
    reg = registry()
    reg.mark_unavailable("weak/flash")
    assert not reg.is_available("weak/flash")
    assert route(Subtask("s", "fix typo", Complexity.TRIVIAL), reg) is None


# --- оценка сложности и декомпозиция ----------------------------------------------------------------


def test_estimate_complexity_keywords_and_tokens():
    assert estimate_complexity("fix typo in readme") is Complexity.TRIVIAL
    assert estimate_complexity("перепроектировать архитектуру модуля") is Complexity.COMPLEX
    assert estimate_complexity("ревью алгоритма") is Complexity.COMPLEX
    assert estimate_complexity("обработать запрос") is Complexity.MODERATE
    assert estimate_complexity("что-то", declared=Complexity.COMPLEX) is Complexity.COMPLEX
    assert estimate_complexity("что-то", estimated_tokens=5000) is Complexity.COMPLEX
    assert estimate_complexity("что-то", estimated_tokens=100) is Complexity.TRIVIAL


def test_strong_orchestrator_decomposes_task():
    payload = json.dumps([
        {"id": "s1", "description": "fix typo in doc", "complexity": "trivial", "estimated_tokens": 50},
        {"id": "s2", "description": "перепроектировать алгоритм", "complexity": "complex", "estimated_tokens": 1500},
        {"id": "s3", "description": "написать обработчик"},
    ])
    orchestrator = FakeModel([payload])
    subtasks = decompose("сделать релиз", orchestrator)
    assert [s.id for s in subtasks] == ["s1", "s2", "s3"]
    assert [s.complexity for s in subtasks] == [Complexity.TRIVIAL, Complexity.COMPLEX, Complexity.MODERATE]
    assert len(orchestrator.calls) == 1
    assert "JSON" in orchestrator.calls[0][0]["content"]


def test_decompose_parses_fenced_json():
    payload = "```json\n" + decomposition("fix typo in doc", "trivial") + "\n```"
    assert decompose("goal", FakeModel([payload]))[0].complexity is Complexity.TRIVIAL


def test_parse_subtasks_falls_back_to_single_complex_subtask():
    subtasks = parse_subtasks("мне не понятно", "сложная архитектура и ревью")
    assert len(subtasks) == 1
    assert subtasks[0].id == "s1"
    assert subtasks[0].complexity is Complexity.COMPLEX


def test_decompose_falls_back_when_orchestrator_fails():
    subtasks = decompose("сложная архитектура", FakeModel([ModelError("orbit down")]))
    assert len(subtasks) == 1
    assert subtasks[0].complexity is Complexity.COMPLEX


# --- маршрутизация по сложности и бюджету ----------------------------------------------------------


def test_route_by_complexity():
    reg = registry()
    assert route(Subtask("a", "fix typo", Complexity.TRIVIAL, 50), reg).ref == "weak/flash"
    assert route(Subtask("b", "handle request", Complexity.MODERATE, 500), reg).ref == "medium/pro"
    assert route(Subtask("c", "архитектура", Complexity.COMPLEX, 1500), reg).ref == "strong/reasoning"


def test_route_downgrades_on_tight_budget():
    reg = registry()
    subtask = Subtask("s", "архитектура", Complexity.COMPLEX, 1500)
    assert route(subtask, reg, remaining_usd=0.01).ref == "medium/pro"
    assert route(subtask, reg, remaining_usd=0.0001) is None


def test_plan_maps_goal_to_assignments():
    reg = registry()
    orchestrator = FakeModel([json.dumps([
        {"id": "a", "description": "fix typo", "complexity": "trivial"},
        {"id": "b", "description": "архитектура", "complexity": "complex"},
    ])])
    engine = ModelOrchestrator(reg, orchestrator, DictResolver({}))
    plan = engine.plan("goal")
    assert [a.model_ref for a in plan] == ["weak/flash", "strong/reasoning"]
    assert all(isinstance(a, Assignment) for a in plan)


# --- контроль качества и эскалация -----------------------------------------------------------------


def test_low_quality_weak_result_escalates_to_strong():
    reg = registry()
    orchestrator = FakeModel([decomposition("написать функцию", "moderate")])
    medium = FakeModel(["TODO: сделаю позже"])
    strong = FakeModel(["готово: функция написана"])
    engine = ModelOrchestrator(
        reg, orchestrator, DictResolver({"medium/pro": medium, "strong/reasoning": strong}),
        quality_gate=HeuristicQualityGate(),
    )
    report = engine.run("задача")
    assert report.results["s1"] == "готово: функция написана"
    assert report.escalations == [("s1", "medium/pro", "strong/reasoning")]
    assert report.quality_rejects == ["s1"]
    assert report.stopped_reason is None


def test_escalation_can_be_capped():
    reg = registry()
    orchestrator = FakeModel([decomposition("написать функцию", "moderate")])
    medium = FakeModel(["TODO: сделаю позже"])
    engine = ModelOrchestrator(
        reg, orchestrator, DictResolver({"medium/pro": medium}),
        quality_gate=HeuristicQualityGate(), max_escalations=0,
    )
    report = engine.run("задача")
    assert report.results["s1"] == "TODO: сделаю позже"
    assert report.escalations == []
    assert report.quality_rejects == ["s1"]


def test_accepted_weak_result_is_not_escalated():
    reg = registry()
    orchestrator = FakeModel([decomposition("fix typo in doc", "trivial")])
    weak = FakeModel(["исправлено"])
    engine = ModelOrchestrator(
        reg, orchestrator, DictResolver({"weak/flash": weak}), quality_gate=HeuristicQualityGate()
    )
    report = engine.run("задача")
    assert report.results["s1"] == "исправлено"
    assert report.escalations == []
    assert report.assignments == [Assignment("s1", "weak/flash", Tier.WEAK, 0.0)]


# --- fallback при отказе модели --------------------------------------------------------------------


def test_model_error_falls_back_to_another_model():
    reg = TierRegistry()
    reg.register(ModelSpec("weak/cheap", Tier.WEAK, 0.1, 0.2, 0.4))
    reg.register(ModelSpec("weak/backup", Tier.WEAK, 0.2, 0.3, 0.5))
    orchestrator = FakeModel([decomposition("fix typo in doc", "trivial")])
    cheap = FakeModel([ModelError("connection refused")])
    backup = FakeModel(["исправлено запасной"])
    engine = ModelOrchestrator(
        reg, orchestrator, DictResolver({"weak/cheap": cheap, "weak/backup": backup})
    )
    report = engine.run("задача")
    assert report.results["s1"] == "исправлено запасной"
    assert report.fallbacks == [("s1", "weak/cheap")]
    assert not reg.is_available("weak/cheap")
    assert len(cheap.calls) == 1 and len(backup.calls) == 1


def test_no_fallback_candidate_stops_cleanly():
    reg = registry()
    orchestrator = FakeModel([decomposition("fix typo in doc", "trivial")])
    weak = FakeModel([ModelError("down")])
    engine = ModelOrchestrator(reg, orchestrator, DictResolver({"weak/flash": weak}))
    report = engine.run("задача")
    assert report.stopped_reason == "no_model"
    assert report.results == {}


# --- бюджет исполнения -----------------------------------------------------------------------------


def test_budget_guard_on_reply_tokens_stops_before_charging():
    reg = registry()
    orchestrator = FakeModel([decomposition("fix typo in doc", "trivial")])
    weak = FakeModel([ModelReply("ok", input_tokens=1_000_000, output_tokens=1_000_000)])
    engine = ModelOrchestrator(
        reg, orchestrator, DictResolver({"weak/flash": weak}), max_cost_usd=0.1
    )
    report = engine.run("задача")
    assert report.stopped_reason == "budget"
    assert report.total_cost_usd == 0.0
    assert report.results == {}


def test_budget_is_accounted_across_subtasks():
    reg = registry()
    orchestrator = FakeModel([json.dumps([
        {"id": "a", "description": "fix typo in doc", "complexity": "trivial"},
        {"id": "b", "description": "fix typo in readme", "complexity": "trivial"},
    ])])
    weak = FakeModel([ModelReply("ok", 1_000_000, 1_000_000), ModelReply("ok", 1_000_000, 1_000_000)])
    engine = ModelOrchestrator(reg, orchestrator, DictResolver({"weak/flash": weak}))
    report = engine.run("задача")
    assert report.total_cost_usd == pytest.approx(0.6)
    assert set(report.results) == {"a", "b"}


# --- conductor (model per step) и auto-scaling -----------------------------------------------------


def test_model_per_step_maps_steps_to_models():
    reg = registry()
    steps = [
        Subtask("a", "fix typo", Complexity.TRIVIAL, 10),
        Subtask("b", "архитектура", Complexity.COMPLEX, 10),
    ]
    assert model_per_step(steps, reg) == {"a": "weak/flash", "b": "strong/reasoning"}


def test_suggest_workers_bounds():
    assert suggest_workers(0) == 1
    assert suggest_workers(3) == 3
    assert suggest_workers(100) == 8
    assert suggest_workers(2, min_workers=4, max_workers=6) == 4
    with pytest.raises(ValueError):
        suggest_workers(1, min_workers=5, max_workers=2)


def test_concurrency_limiter_nested_and_threaded():
    limiter = ConcurrencyLimiter(2)
    with limiter.slot():
        assert limiter.in_use == 1
        with limiter.slot():
            assert limiter.in_use == 2
    assert limiter.in_use == 0

    observed: list[int] = []
    lock = threading.Lock()

    def worker() -> None:
        with limiter.slot():
            with lock:
                observed.append(limiter.in_use)
            time.sleep(0.02)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(lambda _: worker(), range(6)))
    assert max(observed) <= 2
    assert limiter.in_use == 0


def test_bad_engine_arguments_rejected():
    reg = registry()
    with pytest.raises(ValueError):
        ModelOrchestrator(reg, FakeModel([]), DictResolver({}), max_escalations=-1)
    with pytest.raises(ValueError):
        ModelOrchestrator(reg, FakeModel([]), DictResolver({}), max_cost_usd=0)
    with pytest.raises(ValueError):
        ConcurrencyLimiter(0)
