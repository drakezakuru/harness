"""Вопрос агента владельцу доходит уведомлением с кнопками ответа (PostgreSQL; события пишутся в outbox по-настоящему)."""

import httpx
import pytest
from test_agent_runtime import CAPS, boot, j, make_port, scripted

from swarmdeck.agents.loop import run_agent
from swarmdeck.core.db import transaction
from swarmdeck.services import tasks
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg


async def test_the_owner_sees_the_agents_question_with_buttons_in_the_notification_and_the_service_exposes_it(sessionmaker, tmp_path):
    from swarmdeck.bot.access import BotSettings
    from swarmdeck.bot.app import BotApp
    from swarmdeck.bot.delivery import DeliveryWorker
    from swarmdeck.bot.transport import TelegramApi
    from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER, TOKEN, Telegram

    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="ask", question="Брать вариант A или B?", choices=["A", "B"])])
    assert (await run_agent(boot(run), "ПРОМПТ", make_port(sessionmaker, run, chat, tmp_path))).status == "waiting_owner"
    async with transaction(sessionmaker) as session:
        question = await tasks.get_owner_question(session, run.task_id)
    assert question["question"] == "Брать вариант A или B?" and [c["label"] for c in question["choices"]] == ["A", "B"]

    telegram = Telegram()
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    app = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, None)
    await DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=run.owner_id, app=app).tick()
    sent = [p for p in telegram.sent("sendMessage") if "агент спрашивает" in p["text"]]
    assert len(sent) == 1 and "Брать вариант A или B?" in sent[0]["text"]
    labels = [b["text"] for row in sent[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert labels == ["A", "B", "✍ Ответить текстом"]


async def test_the_resumed_agent_is_told_the_label_of_the_chosen_variant(sessionmaker, tmp_path):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = scripted([j(action="ask", question="A или B?", choices=["Альфа", "Бета"])])
    port = make_port(sessionmaker, run, chat, tmp_path)
    await run_agent(boot(run), "ПРОМПТ", port)
    async with transaction(sessionmaker) as session:
        question = await tasks.get_owner_question(session, run.task_id)
        snap = await tasks.get_task_snapshot(session, run.task_id)
        await tasks.answer_owner(session, run.task_id, expected_revision=snap.revision, question_id=question["question_id"],
                                 choice_id=question["choices"][1]["choice_id"], text=None)
    note = await port.resume_note()
    assert '"choice_label": "Бета"' in note
