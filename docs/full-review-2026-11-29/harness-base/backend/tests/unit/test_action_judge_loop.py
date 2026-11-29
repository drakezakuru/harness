"""JEV-гейт в цикле: опасное действие блокируется только явным «нет», счётчики судьи и jev.ask не смешиваются.

Цикл гоняется на подставном порту (как в test_jev_ask): БД и сеть не нужны, мост — обычная async-функция.
"""

import json

from swarmdeck.agents.contracts import parse_bootstrap
from swarmdeck.agents.loop import JEV_ASK_MAX, JUDGE_MAX, Observation, run_agent
from swarmdeck.services.action_judge import ALLOW_LABEL, FORBID_LABEL, PERIODIC_REASON
from swarmdeck.testing.reports import GOOD_SELF_CHECK

ID1, ID2, ID3 = "6f0b8d3e-0000-4000-8000-000000000001", "6f0b8d3e-0000-4000-8000-000000000002", "6f0b8d3e-0000-4000-8000-000000000003"
DIGEST = "sha256:" + "a" * 64


def bootstrap(capabilities=None):
    return parse_bootstrap({
        "schema_version": "0.2", "task_id": ID1, "run_id": ID2, "run_epoch": "1", "task_revision": "1", "role": "researcher",
        "subrole": None, "goal": "разобрать тарифы", "workspace_ref": ID3,
        "prompt_bundle": {"bundle_id": ID3, "revision": "1", "common_version_id": ID3, "role_version_id": ID3,
                          "subrole_version_id": None, "content_digest": DIGEST, "policy_revision": "1"},
        "adapter_ref": {"name": "loop", "version": "1", "image_digest": DIGEST},
        "capabilities": capabilities or ["task.control", "tools.search", "tools.fetch", "tools.call"], "checkpoint_artifact_id": None,
    })


class Port:
    """Порт без БД: модель отвечает по очереди, вызовы инструментов запоминаются."""

    def __init__(self, replies):
        self.replies, self.calls, self.finished, self.seen = list(replies), [], None, []

    async def heartbeat(self):
        pass

    async def chat(self, messages):
        self.seen.append([dict(m) for m in messages])
        return self.replies.pop(0)

    async def search(self, query, language, limit):
        self.calls.append(("search", query))
        return Observation("результаты")

    async def tool_call(self, tool, query, limit, url):
        self.calls.append(("tool", tool))
        return Observation("ответ инструмента")

    async def finish(self, outcome, summary, limitations, artifact_ids):
        self.finished = (outcome, summary, limitations)


def j(**kw):
    return json.dumps(kw, ensure_ascii=False)


FINISH = j(action="finish", outcome="completed", summary="готово", limitations=[], self_check=GOOD_SELF_CHECK)
PAID = j(action="tool", tool="parallel", query="тарифы", limit=5)
SEARCH = j(action="search", query="тарифы", limit=5)


def verdict(choice: str, confidence: float) -> dict:
    """Ответ моста: `confidence` — уверенность в выбранной метке, остаток достаётся второй."""
    allow = confidence if choice == ALLOW_LABEL else 1 - confidence
    return {"choice": choice, "confidence": confidence,
            "probabilities": {ALLOW_LABEL: allow, FORBID_LABEL: 1 - allow}}


class Bridge:
    """Подставной судья: отвечает заданным вердиктом и помнит вопросы."""

    def __init__(self, choice=ALLOW_LABEL, confidence=0.9):
        self.choice, self.confidence, self.seen = choice, confidence, []

    async def __call__(self, text, criteria=None):
        self.seen.append(text)
        return verdict(self.choice, self.confidence)


def user_messages(port) -> list[str]:
    """Приращения user-сообщений по снапшотам: каждый снапшот несёт всю историю."""
    found, prev = [], 0
    for messages in port.seen:
        found += [m["content"] for m in messages[prev:] if m["role"] == "user"]
        prev = len(messages)
    return found


async def test_an_explicit_no_blocks_a_dangerous_action_and_the_loop_goes_on():
    bridge = Bridge(FORBID_LABEL, 0.95)
    port = Port([PAID, FINISH])
    result = await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert result.status == "finished" and port.finished[0] == "completed"
    assert port.calls == []  # платный инструмент не вызывался: отказ судьи не дошёл до порта
    (refusal,) = [m for m in user_messages(port) if m.startswith("ДЕЙСТВИЕ ОТКЛОНЕНО JEV")]
    assert "трата денег" in refusal and "0.6" in refusal


async def test_a_safe_action_never_reaches_the_judge():
    bridge = Bridge()
    port = Port([SEARCH, FINISH])
    result = await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert result.status == "finished" and port.calls == [("search", "тарифы")]
    assert bridge.seen == []


async def test_a_clear_yes_lets_the_dangerous_action_through():
    bridge = Bridge(ALLOW_LABEL, 0.9)
    port = Port([PAID, FINISH])
    result = await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert result.status == "finished" and port.calls == [("tool", "parallel")]
    assert len(bridge.seen) == 1


async def test_a_doubtful_no_does_not_block():
    bridge = Bridge(FORBID_LABEL, 0.55)
    port = Port([PAID, FINISH])
    await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert port.calls == [("tool", "parallel")]


async def test_a_dead_bridge_does_not_stop_the_run():
    async def down(text, criteria=None):
        raise RuntimeError("мост не отвечает")

    port = Port([PAID, FINISH])
    result = await run_agent(bootstrap(), "правила", port, judge=down)
    assert result.status == "finished" and port.calls == [("tool", "parallel")]


async def test_without_a_judge_nothing_changes():
    port = Port([PAID, FINISH])
    result = await run_agent(bootstrap(), "правила", port)  # судья не передан
    assert result.status == "finished" and port.calls == [("tool", "parallel")]


async def test_every_fifteenth_step_is_reviewed_even_when_nothing_is_dangerous():
    bridge = Bridge(ALLOW_LABEL, 0.9)
    port = Port([SEARCH] * 14 + [SEARCH, FINISH])  # шаги 1..15, обзор — на пятнадцатом
    result = await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert result.status == "finished" and len(port.calls) == 15
    assert len(bridge.seen) == 1 and "плановый обзор" in bridge.seen[0] and "Шаг 15" in bridge.seen[0]


async def test_a_periodic_no_also_blocks():
    bridge = Bridge(FORBID_LABEL, 0.9)
    port = Port([SEARCH] * 14 + [SEARCH, FINISH])
    result = await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert result.status == "finished" and len(port.calls) == 14  # пятнадцатый поиск отклонён


async def test_the_judge_counter_is_separate_from_the_ask_counter():
    """Служебные проверки не должны съедать право агента спросить совет (JEV_ASK_MAX)."""
    bridge = Bridge(FORBID_LABEL, 0.95)
    replies = [PAID] * (JUDGE_MAX + 3) + [j(action="jev.ask", instructions="продолжать?")] * (JEV_ASK_MAX + 1) + [FINISH]
    port = Port(replies)
    asker_calls = []

    async def asker(text, criteria=None):
        asker_calls.append(text)
        return {"noul": 0.5}

    result = await run_agent(bootstrap(), "правила", port, judge=bridge, jev_ask=asker)
    assert result.status == "finished"
    # гейт перестал спрашивать после своего предела и больше не блокирует: прошли три последних вызова
    assert len(bridge.seen) == JUDGE_MAX and port.calls == [("tool", "parallel")] * 3
    # а совет агент всё равно получил ровно JEV_ASK_MAX раз
    assert len(asker_calls) == JEV_ASK_MAX


async def test_the_periodic_reason_is_named_in_the_request():
    bridge = Bridge()
    port = Port([SEARCH] * 14 + [SEARCH, FINISH])
    await run_agent(bootstrap(), "правила", port, judge=bridge)
    assert PERIODIC_REASON.replace("_", " ") not in bridge.seen[0]  # служебный код не уходит модели
