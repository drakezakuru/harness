"""Intake skill: deep-question → одобрение feature-идей → реализация (careful/ultra)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sqwidix.intake import (
    Decision,
    FeatureIdea,
    IntakeError,
    IntakeMode,
    IntakeSkill,
    Phase,
    Question,
    build_feature_ideas,
    build_questions,
    conduct,
)


def answer_all(skill: IntakeSkill, prefix: str = "ответ") -> None:
    for question in skill.questions:
        skill.answer(question.id, f"{prefix} {question.id}")


def ready(skill: IntakeSkill, reject: str = "") -> IntakeSkill:
    answer_all(skill)
    skill.to_spec()
    for idea in skill.ideas:
        skill.decide(idea.id, idea.id != reject)
    skill.confirm_spec()
    return skill


def test_question_roundtrip_preserves_options_and_required_flag():
    question = Question("acceptance", "Как проверить?", "Нужен критерий", ("тесты", "ревью"), "тесты", False)
    assert Question.from_dict(question.to_dict()) == question
    with pytest.raises(IntakeError, match="options"):
        Question.from_dict({**question.to_dict(), "options": [42]})


def test_deep_questions_are_specific_deterministic_and_cover_room1_research():
    questions = build_questions("сделать API")

    assert len(questions) >= 8
    assert [q.id for q in questions] == [q.id for q in build_questions("сделать API")]
    assert len({q.id for q in questions}) == len(questions)
    assert all(isinstance(q, Question) and q.text and q.why and q.options and q.required for q in questions)
    assert any("сделать API" in q.text for q in questions)
    assert {q.id for q in questions} >= {"objective", "acceptance", "constraints", "risks", "autonomy"}


def test_careful_flow_research_spec_implement_produces_spec_for_build():
    skill = IntakeSkill(session_id="careful-1", goal="сделать API")

    assert skill.mode is IntakeMode.CAREFUL and skill.phase is Phase.RESEARCH
    with pytest.raises(IntakeError, match="реализация до одобрения spec"):
        skill.handoff()
    for index, question in enumerate(skill.questions):
        assert skill.next_question() == question
        skill.answer(question.id, f"ответ-{index}")
    assert skill.next_question() is None

    ideas = skill.to_spec()
    assert skill.phase is Phase.SPEC and len(ideas) == 4
    with pytest.raises(IntakeError, match="реализация до одобрения spec"):
        skill.handoff()

    for idea in ideas:
        skill.decide(idea.id, idea.id != "adoption")
    assert skill.spec_ready()
    spec = skill.confirm_spec()

    assert skill.phase is Phase.IMPLEMENT and skill.handoff() == spec
    assert spec.startswith("# Spec: сделать API")
    assert "## Исследование (room-1: research)" in spec
    assert "## Одобренные feature-идеи (room-1: spec)" in spec
    assert "## Отклонённые идеи (не реализовывать)" in spec
    assert "- adoption:" in spec and "ответ-9" in spec


def test_build_gate_requires_all_decisions_and_at_least_one_approval():
    skill = IntakeSkill(session_id="gate-1", goal="цель")
    answer_all(skill)
    skill.to_spec()

    with pytest.raises(IntakeError, match="неизвестная идея"):
        skill.decide("nope", True)
    with pytest.raises(IntakeError, match="хотя бы одно одобрение"):
        skill.confirm_spec()
    for idea in skill.ideas:
        skill.decide(idea.id, False)
    assert not skill.spec_ready()
    with pytest.raises(IntakeError, match="хотя бы одно одобрение"):
        skill.confirm_spec()

    skill.decide(skill.ideas[0].id, True)
    skill.confirm_spec()
    with pytest.raises(IntakeError, match="уже зафиксировано в spec"):
        skill.decide(skill.ideas[0].id, False)


def test_to_spec_requires_all_required_answers_and_forbids_premature_steps():
    skill = IntakeSkill(session_id="order-1", goal="цель")
    with pytest.raises(IntakeError, match="идеи предлагаются только на фазе spec"):
        skill.propose()
    with pytest.raises(IntakeError, match="неизвестная идея"):
        skill.decide("mvp", True)
    skill.answer(skill.questions[0].id, "первый")
    with pytest.raises(IntakeError, match="не отвечены обязательные вопросы"):
        skill.to_spec()
    for question in skill.questions[1:]:
        skill.answer(question.id, "далее")
    assert len(skill.to_spec()) == 4


def test_repeated_operations_are_idempotent():
    skill = IntakeSkill(session_id="idem-1", goal="цель")
    question = skill.questions[0]
    assert skill.answer(question.id, "одинаково") == "одинаково"
    revision = skill.revision
    assert skill.answer(question.id, "одинаково") == "одинаково"
    assert skill.revision == revision and len(skill.history) == 1
    with pytest.raises(IntakeError, match="уже зафиксирован"):
        skill.answer(question.id, "другое")

    for other in skill.questions[1:]:
        skill.answer(other.id, "ответ")
    skill.to_spec()
    snapshot = skill.to_dict()
    skill.propose()
    skill.propose(build_feature_ideas(skill.goal, skill.answers))
    assert skill.to_dict() == snapshot

    idea = skill.ideas[0]
    for other in skill.ideas:
        skill.decide(other.id, True, "принято")
    revision = skill.revision
    assert skill.decide(idea.id, True, "принято") == Decision(idea.id, True, "принято")
    assert skill.revision == revision
    spec = skill.confirm_spec()
    snapshot = skill.to_dict()
    assert skill.confirm_spec() == spec and skill.to_dict() == snapshot


def test_ultra_is_careful_counterpart_without_owner_questions():
    asked: list[object] = []

    def ask(question: Question) -> str:
        asked.append(question)
        return "не спрашивать"

    def approve(idea: FeatureIdea) -> bool:
        asked.append(idea)
        return False

    skill = conduct("сделать API", ask=ask, approve=approve, mode="ultra")
    assert asked == []
    assert skill.mode is IntakeMode.ULTRA and skill.phase is Phase.IMPLEMENT
    # W045-02: ultra не выдумывает ответы владельца; неотвеченные поля помечены unknown.
    assert skill.answers == {}
    assert [idea.id for idea in skill.ideas] == ["mvp"]
    assert all(decision.approved for decision in skill.decisions.values())
    assert skill.decisions[skill.ideas[0].id] == Decision(skill.ideas[0].id, True, "ultra: авто-одобрение")
    spec = skill.handoff()
    assert "## Одобренные feature-идеи" in spec and "сделать API" in spec
    assert "unknown" in spec and all(q.id in spec for q in build_questions("сделать API"))
    assert "pytest" not in spec and "acceptance:" not in spec


def test_conduct_asks_every_question_then_every_idea_and_persists(tmp_path: Path):
    calls: list[tuple[str, str]] = []
    inputs = iter([f"ответ-{n}" for n in range(10)])
    approvals = iter([True, False, True, True])
    store = tmp_path / "nested" / "intake.json"

    skill = conduct(
        "починить API",
        ask=lambda q: calls.append(("ask", q.id)) or next(inputs),
        approve=lambda i: calls.append(("approve", i.id)) or next(approvals),
        session_id="flow-1",
        store=store,
    )

    assert [kind for kind, _ in calls] == ["ask"] * 10 + ["approve"] * 4
    assert skill.phase is Phase.IMPLEMENT and skill.spec_ready()
    assert json.loads(store.read_text(encoding="utf-8"))["phase"] == "implement"
    assert skill.handoff() == IntakeSkill.load(store).handoff()


def test_conduct_resumes_unanswered_questions_from_store(tmp_path: Path):
    store = tmp_path / "intake.json"
    partial = IntakeSkill(session_id="flow-2", goal="цель")
    first = partial.questions[0].id
    partial.answer(first, "уже отвечено")
    partial.save(store)

    asked: list[str] = []
    skill = conduct(
        "цель",
        ask=lambda q: asked.append(q.id) or "новый ответ",
        approve=lambda _i: True,
        mode="careful",
        store=store,
    )
    assert asked == [q.id for q in build_questions("цель") if q.id != first]
    assert skill.answers[first] == "уже отвечено"
    assert skill.phase is Phase.IMPLEMENT


def test_conduct_repeat_on_completed_store_is_idempotent(tmp_path: Path):
    store = tmp_path / "intake.json"
    calls: list[str] = []
    skill = conduct("цель", ask=lambda q: calls.append("ask") or "ответ",
                    approve=lambda i: calls.append("approve") or True,
                    session_id="done-1", store=store)

    assert skill.phase is Phase.IMPLEMENT and calls == ["ask"] * 10 + ["approve"] * 4
    snapshot = skill.to_dict()
    calls.clear()
    again = conduct("цель", ask=lambda q: calls.append("ask") or "новый",
                    approve=lambda i: calls.append("approve") or False,
                    session_id="done-1", store=store)

    assert calls == []
    assert again.to_dict() == snapshot
    assert again.handoff() == skill.handoff()


def test_conduct_resume_from_spec_skips_already_decided_ideas(tmp_path: Path):
    store = tmp_path / "intake.json"
    partial = IntakeSkill(session_id="spec-resume", goal="цель")
    for question in partial.questions:
        partial.answer(question.id, "ответ")
    partial.to_spec()
    first = partial.ideas[0].id
    partial.decide(first, True)
    partial.save(store)

    asked: list[str] = []
    skill = conduct("цель", ask=lambda q: asked.append(q.id) or "новый",
                    approve=lambda i: asked.append(i.id) or True, store=store)

    assert asked == [idea.id for idea in partial.ideas[1:]]
    assert skill.phase is Phase.IMPLEMENT
    assert all(decision.approved for decision in skill.decisions.values())
    assert skill.decisions[first].approved is True
    assert IntakeSkill.load(store).to_dict() == skill.to_dict()


def test_conduct_rejects_mismatched_stored_goal_or_mode(tmp_path: Path):
    store = tmp_path / "intake.json"
    ready(IntakeSkill(session_id="flow-3", goal="цель"), "mvp").save(store)
    with pytest.raises(IntakeError, match="другой цели или режиму"):
        conduct("иная цель", ask=lambda _q: "x", approve=lambda _i: True, store=store)
    with pytest.raises(IntakeError, match="другой цели или режиму"):
        conduct("цель", ask=lambda _q: "x", approve=lambda _i: True, mode="ultra", store=store)


def test_persistence_roundtrip_corruption_and_rewrite_idempotence(tmp_path: Path):
    skill = ready(IntakeSkill(session_id="persist-1", goal="цель"))
    path = tmp_path / "state.json"
    skill.save(path)
    content = path.read_text(encoding="utf-8")
    skill.save(path)
    assert path.read_text(encoding="utf-8") == content
    assert IntakeSkill.load(path).to_dict() == skill.to_dict()
    assert not (tmp_path / "state.json.tmp").exists()

    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(IntakeError, match="не удалось прочитать"):
        IntakeSkill.load(broken)

    data = json.loads(content)
    data["version"] = 99
    broken.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(IntakeError, match="неизвестная версия"):
        IntakeSkill.load(broken)


def test_invalid_state_and_inputs_are_rejected():
    with pytest.raises(IntakeError, match="недопустимый id сессии"):
        IntakeSkill(session_id="../escape", goal="цель")
    with pytest.raises(IntakeError, match="пустая цель"):
        IntakeSkill(session_id="x", goal="   ")
    with pytest.raises(IntakeError, match="неизвестный режим или фаза"):
        IntakeSkill(session_id="x", goal="цель", mode="turbo")
    skill = IntakeSkill(session_id="x", goal="цель")
    with pytest.raises(IntakeError, match="неизвестный вопрос"):
        skill.answer("nope", "x")
    with pytest.raises(IntakeError, match="пустой ответ"):
        skill.answer(skill.questions[0].id, "  ")
    with pytest.raises(IntakeError):
        IntakeSkill.from_dict({"version": 1})


def test_feature_ideas_use_interview_answers():
    skill = IntakeSkill(session_id="ideas-1", goal="цель")
    skill.answers.update({"acceptance": "pytest зелёный", "constraints": "без новых зависимостей",
                          "users": "администратор", "risks": "БД не трогать"})
    ideas = build_feature_ideas(skill.goal, skill.answers)

    assert [idea.id for idea in ideas] == ["mvp", "verification", "safety", "adoption"]
    assert "pytest зелёный" in ideas[1].why
    assert "без новых зависимостей" in ideas[2].why and "БД не трогать" in ideas[2].why
    assert "администратор" in ideas[3].title
    assert all(isinstance(idea, FeatureIdea) for idea in ideas)
