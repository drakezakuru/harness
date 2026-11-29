"""Intent-before-execute: намерение пишется до вызова инструмента, результат — после; шаг verify — перед финалом."""

import json

from swarmdeck.agents.loop import run_agent
from swarmdeck.testing.reports import GOOD_SELF_CHECK
from tests.unit.test_agent_loop import Port, bootstrap, j


class EventPort(Port):
    def __init__(self, replies, **kw):
        super().__init__(replies, **kw)
        self.events = []

    async def record_event(self, kind, payload):
        self.events.append((kind, dict(payload), len(self.calls)))


REPLIES = [j(action="fetch", url="https://a.example/"), j(action="finish", outcome="completed", summary="ok", self_check=GOOD_SELF_CHECK)]


async def test_intent_is_recorded_before_the_tool_and_result_after():
    port = EventPort(REPLIES)
    await run_agent(bootstrap(), "sys", port)
    kinds = [(k, calls) for k, _, calls in port.events]
    assert kinds == [("step_intent", 0), ("step_result", 1), ("step_intent", 1), ("verify", 1), ("step_result", 1)]
    first = port.events[0][1]
    assert first["action"] == "Fetch:https://a.example/" and len(first["hash"]) == 16
    assert port.events[1][1]["operation_id"] == first["operation_id"] and port.events[1][1]["status"] == "ok"
    assert port.events[3][1]["met"] == "true" and port.events[3][1]["failure_kind"] == ""
    assert port.events[4][1]["status"] == "finished"


async def test_intent_hash_is_stable_and_never_carries_the_content():
    one, two = EventPort(REPLIES), EventPort(REPLIES)
    await run_agent(bootstrap(), "sys", one)
    await run_agent(bootstrap(), "sys", two)
    assert one.events[0][1] == two.events[0][1]
    assert "secret" not in json.dumps(one.events)


async def test_flag_off_disables_intent_and_a_port_without_the_hook_still_works(monkeypatch):
    monkeypatch.setenv("SWARMDECK_AGENT_INTENT", "0")
    port = EventPort(REPLIES)
    await run_agent(bootstrap(), "sys", port)
    assert port.events == []
    monkeypatch.delenv("SWARMDECK_AGENT_INTENT")
    plain = Port(REPLIES)
    assert (await run_agent(bootstrap(), "sys", plain)).status == "finished"
