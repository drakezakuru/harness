"""Главный: разбор ответа модели, лимиты плана, ценник и сценарии (офлайн или через живую модель)."""

import json
import os

import pytest
from conductor_scenarios import CANNED, SCENARIOS

from swarmdeck.services import conductor
from swarmdeck.services.conductor_bridge import bridge_chat
from swarmdeck.wire.errors import SwarmError

GOOD = {"title": "T", "goal": "G", "agents": [{"role": "finder", "goal": "x", "count": 2}, {"role": "coder", "goal": "y"}]}


def test_valid_plan_is_normalised_and_estimated():
    plan = conductor.validate_plan(GOOD)
    assert plan["agents"][1]["count"] == 1
    est = conductor.estimate_plan(plan)
    assert est["agents"] == 4 and est["cost_usd"] > 0 and est["minutes"] == 20


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["agents"].__setitem__(0, {"role": "claim", "goal": "x"}),
        lambda p: p["agents"].__setitem__(0, {"role": "finder", "goal": "x", "count": 0}),
        lambda p: p["agents"].__setitem__(0, {"role": "finder", "goal": "x", "count": 11}),
        lambda p: p.update(agents=[{"role": "finder", "goal": "x", "count": 10}] * 6),
        lambda p: p.update(agents=[{"role": "finder", "goal": "x", "count": 10}] * 5),
        lambda p: p.update(title=" "),
    ],
)
def test_limits_reject(mutate):
    plan = json.loads(json.dumps(GOOD))
    mutate(plan)
    with pytest.raises(SwarmError):
        conductor.validate_plan(plan)


def test_fifty_agent_tree_limit_counts_the_root():
    ok = {"title": "T", "goal": "G", "agents": [{"role": "finder", "goal": "x", "count": 10}] * 4 + [{"role": "coder", "goal": "y", "count": 9}]}
    assert conductor.estimate_plan(conductor.validate_plan(ok))["agents"] == 50


def test_parse_reply_variants():
    assert conductor.parse_reply("просто текст") == ("просто текст", None)
    reply, plan = conductor.parse_reply("```json\n" + json.dumps({"reply": "ok", "plan": GOOD}) + "\n```")
    assert reply == "ok" and plan["title"] == "T"
    reply, plan = conductor.parse_reply(json.dumps({"reply": "ok", "plan": {"title": "x"}}))
    assert plan is None and "лимитов" in reply


@pytest.mark.parametrize(("idea", "roles", "max_agents"), SCENARIOS, ids=[s[0][:30] for s in SCENARIOS])
async def test_conductor_scenarios(idea, roles, max_agents):
    live_url, live_model = os.environ.get("SWARMDECK_CONDUCTOR_LIVE_URL"), os.environ.get("SWARMDECK_CONDUCTOR_LIVE_MODEL")
    live_key = os.environ.get("SWARMDECK_CONDUCTOR_LIVE_KEY", "bridge")

    async def canned(messages):
        return CANNED[messages[-1]["content"]]

    chat = bridge_chat(live_url, live_model, api_key=live_key) if live_url and live_model else canned
    reply, plan = conductor.parse_reply(await chat([{"role": "system", "content": conductor.SYSTEM_PROMPT}, {"role": "user", "content": idea}]))
    if live_url and plan is None and reply.count("?") == 1:
        return  # один уточняющий вопрос вместо плана — допустимое поведение живой модели
    assert plan is not None, reply
    assert {a["role"] for a in plan["agents"]} & roles
    assert conductor.estimate_plan(plan)["agents"] <= max_agents
