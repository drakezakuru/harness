"""Сквозной сценарий владельца на синтетике (К1, К4, К6): сообщение в Telegram → задача → агент читает страницу → карточка находки
→ уведомления с кнопками → решение «беру сам». Подставные: Bot API, модель, веб; настоящие: API, очередь, агент, находки, outbox."""

import json
import re

import httpx
import pytest
from sqlalchemy import select, text
from test_agent_runtime import j
from test_worker import OWNER, Models, build, prepare, settle

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import BotRunner, TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import FindingRow
from swarmdeck.services import reviews
from swarmdeck.testing.reports import GOOD_REPORT, GOOD_SELF_CHECK
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER, TOKEN, Telegram, message

pytestmark = pytest.mark.pg

TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
    "description": "Кредиты для новых аккаунтов", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
    "card_requirement": "unknown",
}


class FinderModel(Models):
    """Модель-искатель: читает страницу, оформляет карточку по доказательству из результата fetch, завершает задачу."""

    def chat_for(self, goal):
        steps = iter(["fetch", "draft", "finish"])

        async def chat(messages):
            self.calls += 1
            step = next(steps)
            if step == "fetch":
                return j(action="fetch", url="https://acme.example/free")
            if step == "draft":
                evidence = re.search(r"evidence=([0-9a-f-]{36})", "\n".join(m["content"] for m in messages)).group(1)
                return j(action="draft_finding", terms=TERMS, evidence_ids=[evidence], expires_text=None, is_referral=True)
            return j(action="finish", outcome="completed", summary="Нашёл 1 предложение: Acme, 80 USD разово.", report=GOOD_REPORT, self_check=GOOD_SELF_CHECK)

        return chat


async def test_from_a_telegram_message_to_the_owners_decision(sessionmaker, tmp_path):
    await prepare(sessionmaker)
    api_app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    telegram = Telegram([message(1, "найди бесплатные кредиты для моделей", chat=OWNER_CHAT, user=OWNER_USER)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api_app), base_url="http://t") as http:
        tg_api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
        bot = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, HttpBackend(http))
        runner, delivery = BotRunner(tg_api, bot), DeliveryWorker(sessionmaker, tg_api, chat_id=OWNER_CHAT, owner_id=OWNER, app=bot)

        await runner.poll_once()  # К4: одно сообщение — одна задача
        accepted = telegram.sent("sendMessage")[0]["text"]
        assert "Принято" in accepted and "<b>Задача</b>" in accepted and "&lt;" not in accepted  # разметка не экранируется второй раз

        models = FinderModel()
        models.scripts["найди бесплатные кредиты для моделей"] = []
        worker, _ = build(sessionmaker, tmp_path, models)
        await settle(worker, 12)

        for _ in range(10):  # доставка идёт пачками: тик за тиком, пока очередь не опустеет
            report = await delivery.tick()
            if report.sent + report.skipped + report.failed == 0:
                break
        texts = [p["text"] for p in telegram.sent("sendMessage")]
        assert not any("Нашёл 1 предложение" in t for t in texts)  # отчёт ждёт ревью: владельцу уходит только принятое
        assert await reviews.tick(sessionmaker) == (1, 0)
        async with transaction(sessionmaker) as session:
            review_id = await session.scalar(text("SELECT id FROM tasks WHERE role = 'reviewer'"))
            await session.execute(
                text("UPDATE tasks SET state = 'done', result_outcome = 'completed', result = CAST(:r AS jsonb) WHERE id = :i"),
                {"r": json.dumps({"summary": "ВЕРДИКТ: принять", "reason": None, "limitations": [], "artifact_ids": [], "test_result_ids": []}), "i": review_id},
            )
        assert await reviews.tick(sessionmaker) == (0, 1)
        for _ in range(10):
            report = await delivery.tick()
            if report.sent + report.skipped + report.failed == 0:
                break
        texts = [p["text"] for p in telegram.sent("sendMessage")]
        assert any("готово" in t and "Нашёл 1 предложение" in t for t in texts)  # принятый итог пришёл владельцу
        card = next(p for p in telegram.sent("sendMessage") if "Находка:</b> Acme" in p["text"])
        assert "⚠ Ссылка реферальная" in card["text"] and "Условия не подтверждены" in card["text"]  # К6: честные пометки
        buttons = {b["text"]: b["callback_data"] for row in card["reply_markup"]["inline_keyboard"] for b in row}

        await runner.process({"update_id": 2, "callback_query": {"id": "cb2", "from": {"id": OWNER_USER}, "data": buttons["✋ Беру сам"], "message": {"chat": {"id": OWNER_CHAT, "type": "private"}}}})
        async with transaction(sessionmaker) as session:
            finding = (await session.scalars(select(FindingRow))).one()
        assert finding.status == "taken" and finding.is_referral is True and finding.owner_id == OWNER
        assert any("беру сам" in p["text"].lower() for p in telegram.sent("sendMessage")[-2:])
        assert models.calls == 3
