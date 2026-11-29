"""Действие агента `jev.ask`: любая роль может спросить решателя JEV; сбой моста — «совета нет», а не падение цикла.

Мост подменяется `httpx.MockTransport` (как в test_jev_client.py): сеть не нужна. Цикл гоняется на подставном порту без БД.
"""

import json
from pathlib import Path

import httpx
import pytest

from swarmdeck.agents.actions import ActionError, JevAsk, parse_action
from swarmdeck.agents.contracts import parse_bootstrap
from swarmdeck.agents.jev import ASK_URL_DEFAULT, QUESTION_CHARS, JevClient, ask_protocol, ask_url
from swarmdeck.agents.loop import JEV_ASK_MAX, run_agent
from swarmdeck.testing.reports import GOOD_SELF_CHECK

ID1, ID2, ID3 = "6f0b8d3e-0000-4000-8000-000000000001", "6f0b8d3e-0000-4000-8000-000000000002", "6f0b8d3e-0000-4000-8000-000000000003"
DIGEST = "sha256:" + "a" * 64
PROMPTS = Path(__file__).parents[2] / "swarmdeck" / "agents" / "prompts"


def bootstrap():
    return parse_bootstrap({
        "schema_version": "0.2", "task_id": ID1, "run_id": ID2, "run_epoch": "1", "task_revision": "1", "role": "researcher",
        "subrole": None, "goal": "разобрать тарифы", "workspace_ref": ID3,
        "prompt_bundle": {"bundle_id": ID3, "revision": "1", "common_version_id": ID3, "role_version_id": ID3,
                          "subrole_version_id": None, "content_digest": DIGEST, "policy_revision": "1"},
        "adapter_ref": {"name": "loop", "version": "1", "image_digest": DIGEST},
        "capabilities": ["task.control"], "checkpoint_artifact_id": None,
    })


class Port:
    """Минимальный порт: модель отвечает по очереди, finish запоминается."""

    def __init__(self, replies):
        self.replies, self.seen, self.finished = list(replies), [], None

    async def heartbeat(self):
        pass

    async def chat(self, messages):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0)

    async def finish(self, outcome, summary, limitations, artifact_ids):
        self.finished = (outcome, summary, limitations)


def j(**kw):
    return json.dumps(kw, ensure_ascii=False)


FINISH = j(action="finish", outcome="completed", summary="готово", limitations=[], self_check=GOOD_SELF_CHECK)
CHOICE_REPLY = {"answers": {"q": {"type": "choice", "choice": "verify", "confidence": 0.72,
                                  "probabilities": {"verify": 0.72, "continue": 0.28}}}}
NOUL_REPLY = {"answers": {"q": {"type": "noul", "noul": 0.87}}}


def bridge(reply, seen):
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply)

    return JevClient("http://127.0.0.1:12042", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def jev_observations(port):
    """Наблюдения jev.ask по порядку: каждый снапшот несёт всю историю, поэтому смотрим только приращения."""
    found, prev = [], 0
    for messages in port.seen:
        found += [m["content"] for m in messages[prev:] if m["role"] == "user" and m["content"].startswith("РЕЗУЛЬТАТ jev.ask")]
        prev = len(messages)
    return found


def test_jev_ask_parses_both_modes_and_rejects_junk():
    assert parse_action(j(action="jev.ask", instructions="продолжать?")) == JevAsk("продолжать?", None)
    criteria = {"verify": "Проверить.", "stop": "Завершить."}
    assert parse_action(j(action="jev.ask", instructions="что дальше?", criteria=criteria)) == JevAsk("что дальше?", criteria)
    for bad in (
        j(action="jev.ask"),  # нет вопроса
        j(action="jev.ask", instructions=""),  # пустой вопрос
        j(action="jev.ask", instructions="x" * 2001),  # длиннее предела
        j(action="jev.ask", instructions="?", criteria={"one": "единственный вариант — не развилка"}),
        j(action="jev.ask", instructions="?", criteria={f"k{i}": "v" for i in range(25)}),  # больше 24 вариантов
        j(action="jev.ask", instructions="?", criteria={"a": 1, "b": 2}),  # смысл не строкой
        j(action="jev.ask", instructions="?", criteria={"a": "x", "b": "y"}, extra=1),  # лишнее поле
    ):
        with pytest.raises(ActionError):
            parse_action(bad)


def test_bridge_url_comes_from_env_with_the_default_bridge_as_fallback():
    assert ask_url({}) == ASK_URL_DEFAULT == "http://127.0.0.1:12043"  # classifier2api: jev2api (12042) мёртв
    assert ask_url({"SWARMDECK_LOOP_ADVISOR_URL": "http://127.0.0.1:12000/"}) == "http://127.0.0.1:12000"
    with pytest.raises(ValueError):
        ask_url({"SWARMDECK_LOOP_ADVISOR_URL": "http://jev-ai.pro"})  # не loopback — отказ на старте


def test_protocol_follows_the_bridge_port_and_can_be_overridden():
    assert ask_protocol("http://127.0.0.1:12043") == "classify"  # classifier.dev: inputs/labels
    assert ask_protocol("http://127.0.0.1:12042") == "systemone"  # jev-ai.pro: state/questions
    assert ask_protocol("http://127.0.0.1:12042", {"SWARMDECK_LOOP_ADVISOR_PROTOCOL": "classify"}) == "classify"
    assert ask_protocol("http://127.0.0.1:12043", {"SWARMDECK_LOOP_ADVISOR_PROTOCOL": "мусор"}) == "classify"


async def test_classify_bridge_answers_in_the_same_shape():
    """classifier2api принимает inputs/labels, а агент видит ту же форму ответа, что и у TypeSafe."""
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"results": [{"label": "verify", "confidence": 0.8,
                                                      "scores": {"verify": 0.8, "stop": 0.2}}]})

    client = JevClient("http://127.0.0.1:12043", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    answer = await client.ask("продолжать?", {"verify": "Проверить.", "stop": "Остановить."})
    assert answer["choice"] == "verify" and answer["confidence"] == 0.8
    assert seen[0]["inputs"] and seen[0]["labels"] == ["verify", "stop"] and seen[0]["model"] == "jev"


async def test_agent_gets_a_choice_with_probabilities():
    seen = []
    client = bridge(CHOICE_REPLY, seen)
    port = Port([j(action="jev.ask", instructions="что делать дальше?", criteria={"verify": "Проверить.", "continue": "Продолжить."}), FINISH])
    result = await run_agent(bootstrap(), "правила", port, jev_ask=client.ask)
    assert result.status == "finished" and port.finished[0] == "completed"
    (observation,) = jev_observations(port)
    assert '"choice": "verify"' in observation and '"probabilities"' in observation
    assert seen[0]["questions"]["q"]["type"] == "choice" and seen[0]["questions"]["q"]["criteria"] == {"verify": "Проверить.", "continue": "Продолжить."}


async def test_agent_gets_a_probability_in_noul_mode():
    seen = []
    client = bridge(NOUL_REPLY, seen)
    port = Port([j(action="jev.ask", instructions="оффер ещё жив?"), FINISH])
    await run_agent(bootstrap(), "правила", port, jev_ask=client.ask)
    (observation,) = jev_observations(port)
    assert '"noul": 0.87' in observation and seen[0]["questions"]["q"]["type"] == "noul"


async def test_a_broken_bridge_means_an_honest_no_advice_and_the_loop_goes_on():
    def down(request):
        raise httpx.ConnectError("мост не отвечает")

    client = JevClient("http://127.0.0.1:12042", client=httpx.AsyncClient(transport=httpx.MockTransport(down)))
    port = Port([j(action="jev.ask", instructions="продолжать?"), FINISH])
    result = await run_agent(bootstrap(), "правила", port, jev_ask=client.ask)
    assert result.status == "finished" and port.finished[0] == "completed"
    (observation,) = jev_observations(port)
    assert "Совета нет" in observation


async def test_without_a_wired_bridge_the_agent_is_told_to_decide_itself():
    port = Port([j(action="jev.ask", instructions="продолжать?"), FINISH])
    result = await run_agent(bootstrap(), "правила", port)  # jev_ask не передан
    assert result.status == "finished"
    (observation,) = jev_observations(port)
    assert "Совета нет" in observation and "не подключён" in observation


async def test_a_long_question_is_truncated_before_it_reaches_the_bridge():
    seen = []
    client = bridge(NOUL_REPLY, seen)
    port = Port([j(action="jev.ask", instructions="x" * 2000), FINISH])
    await run_agent(bootstrap(), "правила", port, jev_ask=client.ask)
    assert port.finished is not None
    # недоверенный раздутый текст не уходит в мост: вопрос и состояние усекаются до предела
    assert len(seen[0]["questions"]["q"]["instructions"]) <= QUESTION_CHARS and len(seen[0]["state"]) <= 3000
    # а слишком длинный вопрос отклоняется ещё разбором, до цикла
    with pytest.raises(ActionError):
        parse_action(j(action="jev.ask", instructions="x" * 2001))


async def test_the_fifth_question_is_the_last_one_the_bridge_sees():
    seen = []
    client = bridge(NOUL_REPLY, seen)
    replies = [j(action="jev.ask", instructions=f"вопрос {i}?") for i in range(JEV_ASK_MAX + 2)] + [FINISH]
    port = Port(replies)
    result = await run_agent(bootstrap(), "правила", port, jev_ask=client.ask)
    assert result.status == "finished"  # лимит не роняет и не блокирует цикл
    assert len(seen) == JEV_ASK_MAX
    observations = jev_observations(port)
    assert len(observations) == JEV_ASK_MAX + 2 and "лимит" in observations[JEV_ASK_MAX] and "лимит" in observations[JEV_ASK_MAX + 1]


def test_every_role_seed_mentions_jev_ask():
    seeds = sorted(PROMPTS.glob("role__*.md"))
    assert seeds, "сиды ролей не найдены"
    for seed in seeds:
        assert "jev.ask" in seed.read_text("utf-8"), f"сид {seed.name} не упоминает jev.ask"


def test_the_loop_lists_jev_ask_for_every_role():
    port = Port([FINISH])
    import asyncio

    asyncio.run(run_agent(bootstrap(), "правила", port))
    system = port.seen[0][0]["content"]
    assert system.startswith("правила") and '"action":"jev.ask"' in system
