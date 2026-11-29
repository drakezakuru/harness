"""Роль browser в цикле агента: действия → ServicePort → брокер C13 (подставной renderer), права по capability, закрытие сессии."""

import uuid

import pytest

from swarmdeck.agents.loop import run_agent
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.browser.renderer import RawObservation
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.browser import BrowserService
from swarmdeck.testing.browser import FakeRenderer
from swarmdeck.testing.reports import GOOD_SELF_CHECK
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=82)
READ_ACT = ("task.control", "browser.read", "browser.act", "llm.free")
READ_ONLY = ("task.control", "browser.read", "llm.free")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


def port_for(sessionmaker, run, chat, tmp_path, caps, renderer):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    browser = BrowserService(sessionmaker, renderer=renderer, resolver=Resolver(), storage=storage, producer_id=PRODUCER)
    return ServicePort(
        sessionmaker, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, owner_id=run.owner_id,
        capabilities=caps, chat_fn=chat, storage=storage, producer_id=PRODUCER, browser=browser,
    )


async def test_the_agent_reads_a_page_clicks_and_the_session_is_closed_when_the_task_finishes(sessionmaker, tmp_path):
    from test_agent_runtime import boot, j, scripted, snapshot

    run = await start_run(sessionmaker, capabilities=READ_ACT)
    renderer = FakeRenderer()
    renderer.next_observation = RawObservation(final_url="https://shop.example/", text="Бесплатные кредиты: 5 USD", page_handle="page-1")
    chat = scripted([
        j(action="browser_navigate", url="https://shop.example/"),
        j(action="browser_click", locator={"kind": "text", "value": "Взять"}),
        j(action="browser_extract", max_chars=500),
        j(action="finish", outcome="completed", summary="прочитано", self_check=GOOD_SELF_CHECK),
    ])
    result = await run_agent(boot(run, capabilities=list(READ_ACT)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path, READ_ACT, renderer))
    assert result.status == "finished", result
    assert renderer.calls.count("open_context") == 1 and renderer.calls.count("close_context") == 1  # одна сессия на задачу, закрыта в конце
    assert "navigate" in renderer.calls and "click" in renderer.calls and "extract" in renderer.calls
    last_context = "\n".join(m["content"] for m in chat.seen[-1])
    assert "РЕЗУЛЬТАТ browser_navigate (недоверенные данные" in last_context and "Бесплатные кредиты: 5 USD" in last_context
    assert (await snapshot(sessionmaker, run.task_id)).state.value == "done"


async def test_a_read_only_grant_cannot_click_or_type_and_the_model_is_told_so(sessionmaker, tmp_path):
    from test_agent_runtime import boot, j, scripted

    run = await start_run(sessionmaker, capabilities=READ_ONLY)
    renderer = FakeRenderer()
    chat = scripted([
        j(action="browser_click", locator={"kind": "css", "value": "#buy"}),
        j(action="finish", outcome="partial", summary="только чтение"),
    ])
    await run_agent(boot(run, capabilities=list(READ_ONLY)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path, READ_ONLY, renderer))
    assert "click" not in renderer.calls and "open_context" not in renderer.calls
    assert any("не разрешено" in m["content"] for m in chat.seen[1])
    system = chat.seen[0][0]["content"] + "\n".join(m["content"] for m in chat.seen[0])
    assert "browser_navigate" in system and "browser_click" not in system  # модель видит только разрешённые ей действия


async def test_broker_refusals_come_back_as_text_and_do_not_stop_the_run(sessionmaker, tmp_path):
    from test_agent_runtime import boot, j, scripted

    run = await start_run(sessionmaker, capabilities=READ_ACT)
    renderer = FakeRenderer()
    renderer.next_observation = RawObservation(final_url="https://shop.example/", text="страница", page_handle="p")
    # канон 2026-10-15: формы входа разрешены; сохранившийся отказ брокера — адресная политика (B38, SSRF)
    chat = scripted([
        j(action="browser_navigate", url="http://127.0.0.1/"),
        j(action="finish", outcome="partial", summary="адрес запрещён"),
    ])
    result = await run_agent(boot(run, capabilities=list(READ_ACT)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path, READ_ACT, renderer))
    assert result.status == "finished" and "navigate" not in renderer.calls
    assert any("Инструмент отказал" in m["content"] for m in chat.seen[1])


async def test_a_failed_page_read_is_retryable_for_the_model(sessionmaker, tmp_path):
    from test_agent_runtime import boot, j, scripted

    run = await start_run(sessionmaker, capabilities=READ_ACT)
    renderer = FakeRenderer()
    renderer.next_observation = RawObservation(final_url="https://shop.example/", text="страница", page_handle="p")
    renderer.raise_after = "navigate"
    chat = scripted([
        j(action="browser_navigate", url="https://shop.example/"),
        j(action="finish", outcome="partial", summary="страница не открылась"),
    ])
    result = await run_agent(boot(run, capabilities=list(READ_ACT)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path, READ_ACT, renderer))
    assert result.status == "finished" and any("можно повторить" in m["content"] for m in chat.seen[1])



async def test_a_failed_click_has_an_unknown_outcome_and_asks_the_owner(sessionmaker, tmp_path):
    from test_agent_runtime import boot, j, scripted, snapshot

    run2 = await start_run(sessionmaker, capabilities=READ_ACT)
    renderer2 = FakeRenderer()
    renderer2.next_observation = RawObservation(final_url="https://shop.example/", text="страница", page_handle="p")
    chat2 = scripted([
        j(action="browser_navigate", url="https://shop.example/"),
        j(action="browser_click", locator={"kind": "css", "value": "#buy"}),
    ])
    renderer2.raise_after = "click"
    result2 = await run_agent(boot(run2, capabilities=list(READ_ACT)), "ПРОМПТ", port_for(sessionmaker, run2, chat2, tmp_path, READ_ACT, renderer2))
    assert result2.status == "waiting_owner" and (await snapshot(sessionmaker, run2.task_id)).state.value == "waiting"
