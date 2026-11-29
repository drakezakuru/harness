"""Волна 4 МАСТЕР-РОЯ: схема шагов плана, политика подтверждения, JEV-классификатор, экспорт."""

import json

import pytest

from swarmdeck.services import conductor, roy_chat
from swarmdeck.wire.errors import SwarmError

STEP_PLAN = {
    "title": "Починить оплату",
    "goal": "Исправить шлюз и добавить тест",
    "steps": [
        {
            "zone": "swarmdeck",
            "prompt": "Почини баг в шлюзе оплаты",
            "requires": {"ram_mb": 512, "cpu": 1000},
            "role": "coder",
            "model": "kimi-k3",
            "budget": 1.5,
        },
        {
            "zone": "swarmdeck",
            "prompt": "Добавь регрессионный тест",
            "role": "coder",
            "budget": 0.5,
        },
    ],
}


def test_validate_roy_plan_normalises_steps():
    plan = conductor.validate_roy_plan(json.loads(json.dumps(STEP_PLAN)))
    assert plan["steps"][0]["model"] == "kimi-k3"
    assert plan["steps"][1]["requires"] == {}
    assert plan["steps"][1]["budget"] == 0.5
    assert plan["steps"][1]["model"] is None


def test_estimate_step_plan_uses_budgets():
    plan = conductor.validate_roy_plan(STEP_PLAN)
    est = conductor.estimate_plan(plan)
    assert est["agents"] == 2
    assert est["cost_usd"] == 2.0
    assert est["minutes"] > 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["steps"][0].update(zone="prod"),
        lambda p: p["steps"][0].update(role="claim"),
        lambda p: p["steps"][0].update(budget=-1),
        lambda p: p["steps"][0].update(budget=101),
        lambda p: p["steps"][0].update(requires={"gpu": 1}),
        lambda p: p["steps"][0].update(model="плохое имя"),
        lambda p: p.update(steps=[]),
        lambda p: p.update(steps=[p["steps"][0]] * 51),
    ],
)
def test_validate_roy_plan_rejects_bad_steps(mutate):
    plan = json.loads(json.dumps(STEP_PLAN))
    mutate(plan)
    with pytest.raises(SwarmError):
        conductor.validate_roy_plan(plan)


def test_parse_reply_accepts_step_plan_and_legacy():
    reply, plan = conductor.parse_reply(json.dumps({"reply": "ok", "plan": STEP_PLAN}))
    assert reply == "ok" and plan is not None and len(plan["steps"]) == 2
    legacy = {"title": "T", "goal": "G", "agents": [{"role": "finder", "goal": "x", "count": 1}]}
    _, old = conductor.parse_reply(json.dumps({"reply": "ok", "plan": legacy}))
    assert old is not None and old["agents"][0]["role"] == "finder"


def test_plan_goal_mentions_zone_model_and_budget():
    plan = conductor.validate_roy_plan(STEP_PLAN)
    goal = conductor.plan_goal(plan)
    assert "swarmdeck" in goal and "kimi-k3" in goal and "1.50" in goal


def test_confirmation_modes_are_safe_by_default():
    plan = conductor.validate_roy_plan(STEP_PLAN)
    assert roy_chat.normalize_mode(None) == "always"
    assert roy_chat.normalize_mode("unknown") == "always"
    assert roy_chat.needs_confirmation("always", plan) is True
    assert roy_chat.needs_confirmation("never", plan) is False
    cheap = {"steps": [{"zone": "swarmdeck", "role": "coder", "budget": 1.0}]}
    assert roy_chat.needs_confirmation("smart", cheap) is False
    expensive = {"steps": [{"zone": "swarmdeck", "role": "coder", "budget": 6.0}]}
    assert roy_chat.needs_confirmation("smart", expensive) is True
    site = {"steps": [{"zone": "site", "role": "coder", "budget": 0.1}]}
    assert roy_chat.needs_confirmation("smart", site) is True


def test_policy_file_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv(roy_chat.POLICY_ENV, raising=False)
    path = tmp_path / "policy.json"
    assert roy_chat.read_mode(path) == "always"
    assert roy_chat.write_mode("smart", path) == "smart"
    assert roy_chat.read_mode(path) == "smart"
    assert (path.stat().st_mode & 0o777) == 0o600
    with pytest.raises(SwarmError):
        roy_chat.validate_mode("auto")


async def test_classifier_uses_rules_and_never_downgrades_critical():
    routine = await roy_chat.classify_question("Какой источник выбрать?")
    assert routine["critical"] is False and routine["source"] == "rules"
    secret = await roy_chat.classify_question("Пришли ключ от прод-сервера?")
    assert secret["critical"] is True and "ключ" in secret["reasons"]

    async def says_routine(text: str) -> str:
        return "routine"

    assert (await roy_chat.classify_question("Пришли ключ?", classify=says_routine))["critical"] is True

    async def says_critical(text: str) -> str:
        return "critical"

    assert (await roy_chat.classify_question("Какой формат отчёта?", classify=says_critical))["critical"] is True

    async def broken(text: str) -> str:
        raise RuntimeError("jev down")

    assert (await roy_chat.classify_question("Какой формат отчёта?", classify=broken))["critical"] is False


def test_question_detection_and_markdown_for_steps():
    assert roy_chat.is_question("Уточни источник?") is True
    assert roy_chat.is_question("Вот план") is False
    view = {
        "plan": STEP_PLAN,
        "status": "proposed",
        "agents": 2,
        "cost_usd": 2.0,
    }
    lines = "\n".join(roy_chat.plan_markdown(view))
    assert "[swarmdeck] coder" in lines and "kimi-k3" in lines and "1.50" in lines
