"""Тесты цикла само-развития «3 гениев» (H-SELF-DEV).

Покрываются: триггер только при пустой очереди, не менее пяти идей и выбор лучшей,
два независимых критика с оценкой 1..10 и интеграцией обоих отзывов, граница в 7
раундов, self-review навыков/промпта, журнал, идемпотентность и guard-ы.
"""

from __future__ import annotations

from typing import Any

import pytest

from harness.config import ConfigError, parse
from harness.memory import MemoryDB
from harness.review import digest
from harness.self_dev import (
    CLIENT_ROLES,
    DEFAULT_ROLES_DIR,
    MAX_ROUNDS,
    MIN_IDEAS,
    ROLE_NAMES,
    BacklogTask,
    ClientReview,
    Idea,
    SelfDevCycle,
    SelfDevError,
    SelfDevHooks,
    SelfDevStore,
    heuristic_ideator,
    load_role,
    load_self_dev,
    normalize_client,
    pending_tasks,
    queue_is_empty,
)
from harness.self_review import SelfReview
from harness.skills import SkillBook
from harness.soul import Persona

OBSERVATIONS = (
    "tests: 3 падения в test_review",
    "review: 2 замечания критика",
    "latency: 900 мс на прогон",
    "memory: утечка в long-run",
    "safety: нет проверки входа",
)


def _ideas(count: int = MIN_IDEAS, *, owner: bool = False) -> tuple[Idea, ...]:
    result = [
        Idea(f"idea-{i:02d}", f"Идея {i}", OBSERVATIONS[i % len(OBSERVATIONS)],
             f"line-{i}\ntarget-{i}\ntail", 3, 3, 3)
        for i in range(count)
    ]
    if owner:
        result.append(
            Idea("idea-owner", "Публикация результата", "нужно одобрение", "owner change\ntail",
                 10, 1, 1, owner_gate=True)
        )
    return tuple(result)


def _hooks(count: int = MIN_IDEAS, *, critic=None, implementer=None, owner: bool = False) -> SelfDevHooks:
    return SelfDevHooks(
        lambda obs, prompt: _ideas(count, owner=owner),
        implementer or (lambda idea, prompt: idea.proposed_change),
        critic or (lambda role, code, prompt: ClientReview(role, 9, ("tail",), {})),
    )


def _cycle(tmp_path, *, hooks=None, self_review=None, max_rounds=MAX_ROUNDS, roles_dir=DEFAULT_ROLES_DIR):
    return SelfDevCycle(
        state_dir=tmp_path / "state", roles_dir=roles_dir, hooks=hooks,
        self_review=self_review, max_rounds=max_rounds,
    )


def _reviewer(tmp_path):
    db = MemoryDB(tmp_path / "mem.db", clock=lambda: 1000.0)
    skills = SkillBook(db, clock=lambda: 1000.0)
    return db, skills, SelfReview(
        db, "u1", skills, Persona(), tmp_path / "base-prompt.txt", clock=lambda: 1000.0,
    )


def test_queue_is_empty_only_when_all_tasks_and_dependencies_done():
    assert queue_is_empty([])
    assert queue_is_empty([BacklogTask("a", "done"), BacklogTask("b", "done", ("a",))])
    assert not queue_is_empty([BacklogTask("a", "todo")])
    assert not queue_is_empty([BacklogTask("a", "done"), BacklogTask("b", "done", ("c",))])
    assert not queue_is_empty([{"task_id": "a", "state": "done"}, {"id": "b", "status": "doing"}])
    assert pending_tasks([
        BacklogTask("a", "done"), BacklogTask("b", "done", ("c",)), BacklogTask("d", "todo"),
    ]) == ("c", "d")


def test_cycle_does_not_fire_while_queue_is_not_empty(tmp_path):
    cycle = _cycle(tmp_path)
    result = cycle.run(
        "queue-blocked", OBSERVATIONS,
        tasks=[BacklogTask("a", "done"), BacklogTask("b", "todo", ("a",))],
    )
    assert result.triggered is False and result.status == "skipped"
    assert result.reason.startswith("queue_not_empty") and "b" in result.reason
    assert result.ideas == () and result.rounds_used == 0
    assert [event["kind"] for event in cycle.journal("queue-blocked")] == ["trigger", "result"]
    assert cycle.should_run([BacklogTask("b", "todo")]) is False
    assert cycle.should_run([BacklogTask("b", "done")]) is True


def test_offline_ideator_produces_at_least_five_grounded_ideas():
    ideas = heuristic_ideator(OBSERVATIONS[:2], load_role(DEFAULT_ROLES_DIR, "idea-architect"))
    assert len(ideas) >= MIN_IDEAS
    assert len({idea.idea_id for idea in ideas}) == len(ideas)
    assert all(OBSERVATIONS[0][:10] in idea.rationale or OBSERVATIONS[1][:10] in idea.rationale
               or "наблюдения" in idea.rationale for idea in ideas)
    with pytest.raises(SelfDevError, match="промпт idea-architect пуст"):
        heuristic_ideator(OBSERVATIONS, "   ")


def test_best_idea_is_chosen_by_deterministic_score(tmp_path):
    cycle = _cycle(tmp_path)
    result = cycle.run("best", OBSERVATIONS, tasks=[BacklogTask("a", "done")])
    expected = min(result.ideas, key=lambda idea: (-idea.score, idea.idea_id))
    assert result.selected == expected.idea_id
    selected_event = next(e for e in cycle.journal("best") if e["kind"] == "selected")
    assert selected_event["payload"]["rule"] == "impact - cost - risk, затем idea_id"
    assert selected_event["payload"]["ranking"][0]["idea_id"] == result.selected


def test_too_few_or_duplicate_ideas_are_rejected(tmp_path):
    with pytest.raises(SelfDevError, match="не менее 5 идей"):
        _cycle(tmp_path, hooks=_hooks(3)).run("few", OBSERVATIONS)
    hooks = SelfDevHooks(lambda obs, prompt: (_ideas(1)[0],) * MIN_IDEAS,
                         lambda idea, prompt: idea.proposed_change,
                         lambda role, code, prompt: ClientReview(role, 9, ("tail",), {}))
    with pytest.raises(SelfDevError, match="дубли idea_id"):
        _cycle(tmp_path / "dup", hooks=hooks).run("dup", OBSERVATIONS)


def test_two_independent_clients_with_ratings_and_distinct_role_prompts(tmp_path):
    seen: list[tuple[str, str, str]] = []

    def critic(role, code, prompt):
        seen.append((role, code, prompt))
        return ClientReview(role, 9 if role == CLIENT_ROLES[0] else 8, ("tail",), {})

    cycle = _cycle(tmp_path, hooks=_hooks(critic=critic))
    result = cycle.run("clients", OBSERVATIONS)
    assert len(seen) == 2
    assert {role for role, _, _ in seen} == set(CLIENT_ROLES)
    assert len({prompt for _, _, prompt in seen}) == 2
    assert "client-ux" in seen[0][2] and "client-reliability" in seen[1][2]
    round_event = next(e for e in cycle.journal("clients") if e["kind"] == "round")
    payload = round_event["payload"]
    assert payload["independence_ok"] is True
    assert payload["ratings"] == {"client-ux": 9, "client-reliability": 8}
    assert set(payload["reviews"]) == set(CLIENT_ROLES)
    assert result.rounds[0].ratings == (("client-ux", 9), ("client-reliability", 8))


def test_client_rating_is_bounded_and_client_names_are_fixed():
    assert normalize_client("ux") == "client-ux"
    assert normalize_client("client-2") == "client-reliability"
    with pytest.raises(SelfDevError, match="неизвестный критик"):
        normalize_client("client-3")
    for rating in (0, 11, -1, True, 9.5):
        with pytest.raises(SelfDevError, match="rating"):
            ClientReview("client-ux", rating)
    review = ClientReview("ux", 7, ("a",), {"b": "c"})
    assert review.to_dict()["client"] == "client-ux"
    assert ClientReview.from_dict({"client": "reliability", "rating": 6,
                                   "dislikes": {"x": "y"}}).client == "client-reliability"


def test_both_feedbacks_are_integrated_and_converge_after_second_round(tmp_path):
    calls: dict[str, int] = {role: 0 for role in CLIENT_ROLES}

    def critic(role, code, prompt):
        calls[role] += 1
        if calls[role] == 1:
            target, replacement = (("alpha", "ALPHA") if role == CLIENT_ROLES[0]
                                   else ("beta", "BETA"))
            return ClientReview(role, 9, ("tail",), {target: replacement})
        return ClientReview(role, 9, ("tail",), {})

    hooks = SelfDevHooks(_hooks().ideator, lambda idea, prompt: "alpha\nbeta\ntail", critic)
    result = _cycle(tmp_path, hooks=hooks).run("integrate", OBSERVATIONS)
    assert "ALPHA" in result.final_code and "BETA" in result.final_code
    assert "alpha" not in result.final_code and "beta" not in result.final_code
    assert result.rounds_used == 2 and result.converged is True
    first, second = result.rounds
    assert first.converged is False and second.converged is True
    assert set(first.applied) == {"alpha", "beta"}
    assert second.applied == ()
    assert result.final_digest == digest(result.final_code)


def test_conflicting_replacements_are_recorded_without_silent_overwrite(tmp_path):
    def critic(role, code, prompt):
        return ClientReview(role, 9, ("tail",), {"alpha": "UX" if role == CLIENT_ROLES[0] else "REL"})

    hooks = SelfDevHooks(_hooks().ideator, lambda idea, prompt: "alpha\ntail", critic)
    result = _cycle(tmp_path, hooks=hooks).run("conflict", OBSERVATIONS)
    assert result.final_code == "alpha\ntail"
    assert result.rounds[0].conflicts == ("alpha",)
    assert result.rounds[0].converged is True
    assert result.rounds_used == 1


def test_cycle_is_bounded_to_seven_rounds(tmp_path):
    markers = " ".join(f"v{i}" for i in range(MAX_ROUNDS)) + " tail"
    calls: dict[str, int] = {role: 0 for role in CLIENT_ROLES}

    def critic(role, code, prompt):
        number = calls[role]
        calls[role] += 1
        target = f"v{number}"
        assert target in code
        return ClientReview(role, 5, ("tail",), {target: f"ok{number}"})

    hooks = SelfDevHooks(_hooks().ideator, lambda idea, prompt: markers, critic)
    cycle = _cycle(tmp_path, hooks=hooks)
    result = cycle.run("bounded", OBSERVATIONS)
    assert result.rounds_used == MAX_ROUNDS == 7
    assert result.converged is False
    assert all("ok" in marker for marker in result.final_code.split() if marker.startswith("ok"))
    bounds = next(e for e in cycle.journal("bounded") if e["kind"] == "bounds")
    assert bounds["payload"] == {"rounds": 7, "cap": 7, "converged": False}
    assert len(calls) == 2 and set(calls.values()) == {7}


def test_critic_cannot_reference_fragment_absent_from_artifact(tmp_path):
    def critic(role, code, prompt):
        return ClientReview(role, 7, ("ghost",), {})

    with pytest.raises(SelfDevError, match="отсутствует в артефакте"):
        _cycle(tmp_path, hooks=_hooks(critic=critic)).run("ghost", OBSERVATIONS)


def test_critic_must_reply_for_its_own_role(tmp_path):
    def critic(role, code, prompt):
        other = CLIENT_ROLES[1] if role == CLIENT_ROLES[0] else CLIENT_ROLES[0]
        return ClientReview(other, 9, ("tail",), {})

    with pytest.raises(SelfDevError, match="вернул отзыв от"):
        _cycle(tmp_path, hooks=_hooks(critic=critic)).run("wrong-role", OBSERVATIONS)


def test_idempotency_conflict_and_disk_reload(tmp_path):
    cycle = _cycle(tmp_path)
    first = cycle.run("idem", OBSERVATIONS)
    event_count = len(cycle.journal("idem"))
    again = cycle.run("idem", OBSERVATIONS)
    assert again.to_dict() == first.to_dict()
    assert len(cycle.journal("idem")) == event_count
    reloaded = load_self_dev(tmp_path / "state", "idem")
    assert reloaded is not None and reloaded.to_dict() == first.to_dict()
    with pytest.raises(SelfDevError, match="другими входами"):
        cycle.run("idem", OBSERVATIONS + ("новое наблюдение",))
    fresh = _cycle(tmp_path / "other")
    assert fresh.run("idem", OBSERVATIONS).to_dict() == first.to_dict()


def test_secrets_and_destructive_input_are_refused_with_journal(tmp_path):
    cycle = _cycle(tmp_path)
    with pytest.raises(SelfDevError, match="guard: observation: секрет"):
        cycle.run("secret", ('api_key = "abcdefgh1234"',))
    guard_events = [e for e in cycle.journal("secret") if e["kind"] == "guard"]
    assert guard_events and guard_events[0]["payload"]["reason"] == "секрет или путь к секрету"
    with pytest.raises(SelfDevError, match="разрушительное действие"):
        _cycle(tmp_path / "rm").run("rm", ("rm -rf /srv/data",))
    with pytest.raises(SelfDevError, match="содержит секрет"):
        Idea("leak", "title", "rationale", "sk-abcdefghijklmnop1234")


@pytest.mark.parametrize("kwargs", [{"owner": True}, {"gate": "owner-gate"}, {"high_risk": True}])
def test_owner_gate_blocks_until_approved(tmp_path, kwargs):
    if kwargs.get("owner"):
        hooks = _hooks(owner=True)
    else:
        def ideator(obs, prompt):
            ideas = list(_ideas())
            if kwargs.get("gate"):
                ideas[0] = Idea("idea-00", "owner gate title", ideas[0].rationale,
                                ideas[0].proposed_change, 10, 1, 1, gate="owner-gate")
            else:
                ideas[0] = Idea("idea-00", "риск", ideas[0].rationale, ideas[0].proposed_change,
                                10, 1, 9)
            return tuple(ideas)

        hooks = SelfDevHooks(ideator, lambda idea, prompt: idea.proposed_change,
                             lambda role, code, prompt: ClientReview(role, 9, ("tail",), {}))
    cycle = _cycle(tmp_path / str(kwargs), hooks=hooks)
    with pytest.raises(SelfDevError, match="одобрение владельца"):
        cycle.run("gated", OBSERVATIONS)
    gate_events = [e for e in cycle.journal("gated") if e["kind"] == "owner_gate"]
    assert gate_events and gate_events[0]["payload"]["approved"] is False
    approved = cycle.run("gated-approved", OBSERVATIONS, owner_approved=True)
    assert approved.status == "done" and approved.triggered is True


def test_role_prompts_are_loaded_and_substituted():
    assert set(ROLE_NAMES) == {"idea-architect", "client-ux", "client-reliability", "self-dev-loop"}
    for role in ROLE_NAMES:
        text = load_role(DEFAULT_ROLES_DIR, role)
        assert role in text and len(text) > 100
    with pytest.raises(SelfDevError, match="не читается"):
        load_role("/nonexistent/roles", "idea-architect")
    with pytest.raises(SelfDevError, match="неизвестная роль"):
        load_role(DEFAULT_ROLES_DIR, "hacker")


def test_self_review_updates_skills_and_base_prompt(tmp_path):
    db, skills, reviewer = _reviewer(tmp_path)
    cycle = _cycle(tmp_path, self_review=reviewer)
    try:
        result = cycle.run("learn", OBSERVATIONS)
        details = result.self_review
        assert details["performed"] is True and details["prompt_changed"] is True
        assert details["facts_kept"] >= 2
        prompt = (tmp_path / "base-prompt.txt").read_text(encoding="utf-8")
        assert "self-dev: сработало" in prompt and "self-dev: провалилось" in prompt
        skill = skills.get(details["skill_slug"])
        assert skill is not None and skill.origin == "learned" and skill.version >= 1
        assert "предел раундов" in skill.body
        assert all(fact.source == "self-dev" for fact in db.facts("u1"))
        before = len(db.facts("u1"))
        cycle.run("learn", OBSERVATIONS)
        assert len(db.facts("u1")) == before
    finally:
        db.close()


def test_self_review_absence_is_reported_not_silently_skipped(tmp_path):
    result = _cycle(tmp_path).run("no-review", OBSERVATIONS)
    assert result.self_review == {"performed": False, "reason": "self_review_not_configured"}


def test_store_snapshot_and_events_are_persistent_and_deduplicated(tmp_path):
    store = SelfDevStore(tmp_path / "store")
    event = {"event_id": "e1", "kind": "test", "cycle_id": "c1"}
    assert store.append(event) is True
    assert store.append(event) is False
    assert store.events("c1") == (event,)
    assert store.events() == (event,)
    with pytest.raises(SelfDevError, match="не читается"):
        (tmp_path / "store" / "self-dev.json").write_text("{broken", encoding="utf-8")
        store.get("c1")
    damaged = SelfDevStore(tmp_path / "store")
    with pytest.raises(SelfDevError, match="журнал self-dev повреждён"):
        (tmp_path / "store" / "self-dev.jsonl").write_text("not-json\n", encoding="utf-8")
        damaged.events()


def test_default_hooks_work_without_injection(tmp_path):
    cycle = SelfDevCycle(state_dir=tmp_path / "state")
    result = cycle.run("offline", OBSERVATIONS)
    assert result.status == "done" and len(result.ideas) >= MIN_IDEAS
    assert result.rounds and result.rounds[0].independence_ok is True
    assert all(0 < round_record.round <= MAX_ROUNDS for round_record in result.rounds)


def test_prompt_config_still_rejects_nonfinite_self_review_interval():
    with pytest.raises(ConfigError, match=r"\[memory\]\.review_interval_hours"):
        parse({"memory": {"review_interval_hours": float("nan")}})


def test_result_json_roundtrip_preserves_all_fields(tmp_path):
    from harness.self_dev import SelfDevResult

    result = _cycle(tmp_path).run("roundtrip", OBSERVATIONS)
    raw: dict[str, Any] = result.to_dict()
    assert SelfDevResult.from_dict(raw).to_dict() == raw
