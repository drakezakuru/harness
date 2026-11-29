"""Тесты роли-лекаря fixer: диагноз, лесенка лечения, лимиты, эпизоды."""

import json

from swarmdeck.services import fixer
from swarmdeck.services.fixer import AgentState, Episode


def obs(**kw):
    base = dict(name="roy-x", alive=True, log_age_sec=10.0, files_changed=1,
                log_tail="step 1\nstep 2", verdict=None, has_report=False, model="kimi-k3",
                task_kind="волна 5")
    base.update(kw)
    return AgentState(**base)


# ---- диагноз -----------------------------------------------------------------------------------


def test_healthy_agent_has_no_diagnosis():
    assert fixer.diagnose(obs()) is None


def test_agent_with_report_is_not_treated():
    assert fixer.diagnose(obs(log_age_sec=99999, has_report=True)) is None


def test_dead_agent():
    assert fixer.diagnose(obs(alive=False)) == "dead"


def test_stale_log_is_stuck():
    assert fixer.diagnose(obs(log_age_sec=900), stale_sec=600) == "stuck"


def test_repeating_tail_is_looping():
    assert fixer.diagnose(obs(log_tail="build\nbuild\nbuild")) == "looping"


def test_overseer_verdict_wins():
    assert fixer.diagnose(obs(log_age_sec=5, verdict="offtask")) == "offtask"


# ---- лесенка -----------------------------------------------------------------------------------


def test_stuck_goes_continue_then_narrow_then_remodel_then_handover_then_escalate():
    ep = Episode()
    steps = []
    for _ in range(6):
        step = fixer.next_step("stuck", ep)
        steps.append(step)
        ep.take(step, "stuck")
    assert steps[:5] == ["continue", "continue", "narrow", "remodel", "handover"]
    assert steps[5] == "escalate"


def test_looping_starts_from_remodel():
    assert fixer.next_step("looping", Episode()) == "remodel"


def test_offtask_goes_straight_to_handover():
    assert fixer.next_step("offtask", Episode()) == "handover"


def test_limits_are_per_episode():
    ep = Episode()
    ep.take("continue", "stuck")
    ep.take("continue", "stuck")
    assert not ep.can("continue")
    assert fixer.next_step("stuck", ep) == "narrow"


# ---- тексты ------------------------------------------------------------------------------------


def test_continue_prompt_mentions_where_it_stopped():
    text = fixer.continue_prompt(obs(log_tail="pip install\npytest -q"))
    assert "ПРОДОЛЖИ С МЕСТА" in text and "pytest -q" in text


def test_narrow_prompt_asks_for_one_item():
    text = fixer.narrow_prompt(obs(), done_items=["сид роли", "тесты"])
    assert "ЗАДАЧА СУЖЕНА" in text and "сид роли" in text and "один пункт" in text


def test_handover_note_contains_diagnosis_and_tried():
    ep = Episode()
    ep.take("continue", "stuck")
    text = fixer.handover_note(obs(), "stuck", ep)
    assert "Передача Главному" in text and "stuck" in text and "continue×1" in text


def test_escalate_note_says_stopped():
    text = fixer.escalate_note(obs(), "stuck", Episode())
    assert "исчерпал попытки" in text and "остановлен" in text


# ---- план и состояние --------------------------------------------------------------------------


def test_plan_skips_healthy():
    assert fixer.plan(obs(), Episode())["action"] == "skip"


def test_plan_remodel_flag():
    ep = Episode()
    ep.take("continue", "stuck")
    ep.take("continue", "stuck")
    ep.take("narrow", "stuck")
    result = fixer.plan(obs(log_age_sec=900), ep)
    assert result["step"] == "remodel" and result.get("remodel") is True


def test_apply_persists_and_resets_on_recovery(tmp_path):
    root = tmp_path / "fixer"
    r1 = fixer.apply(root, obs(log_age_sec=900))
    assert r1["step"] == "continue" and r1["action"] == "restart"
    state = json.loads((root / "fixer-state.json").read_text())
    assert state["agents"]["roy-x"]["steps"] == {"continue": 1}
    # выздоровел — эпизод закрыт
    r2 = fixer.apply(root, obs())
    assert r2["action"] == "skip"
    state = json.loads((root / "fixer-state.json").read_text())
    assert "roy-x" not in state["agents"]


def test_apply_stops_after_ladder_exhausted(tmp_path):
    root = tmp_path / "fixer"
    actions = []
    for _ in range(6):
        actions.append(fixer.apply(root, obs(log_age_sec=900))["action"])
    assert actions[:5] == ["restart"] * 4 + ["handover"]
    assert actions[5] == "stop"
