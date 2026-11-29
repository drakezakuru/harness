"""2b: уведомление о согласовании приходит с кнопками, нажатие меняет статус (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import HttpBackend
from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import BotRunner, TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.services import approvals
from swarmdeck.services.approvals import ActionTarget
from swarmdeck.testing.factories import digest
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER, TOKEN, Telegram
from swarmdeck.wire.c05_approval import ApprovalKind

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=0xB09)


def press(update_id, data):
    return {"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "from": {"id": OWNER_USER}, "data": data,
        "message": {"chat": {"id": OWNER_CHAT, "type": "private"}},
    }}


@pytest.fixture
async def stack(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        telegram = Telegram()
        api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
        bot = BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, HttpBackend(client))
        yield telegram, BotRunner(api, bot), DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER, app=bot)


async def new_approval(sessionmaker) -> uuid.UUID:
    async with transaction(sessionmaker) as session:
        row = await approvals.create_approval(
            session, owner_id=OWNER,
            target=ActionTarget(action_kind=ApprovalKind.patch_accept, target_id=uuid.uuid4(), target_revision=1,
                                payload_hash=digest("p")),
        )
        return row.approval_id


async def status_of(sessionmaker, approval_id) -> str:
    async with transaction(sessionmaker) as session:
        row = await session.scalar(select(OwnerApproval).where(OwnerApproval.approval_id == approval_id))
        return row.status


def buttons(telegram, index=-1):
    markup = telegram.sent("sendMessage")[index]["reply_markup"]["inline_keyboard"]
    return {b["text"]: b["callback_data"] for row in markup for b in row}


async def test_the_approval_notice_carries_the_buttons_and_a_tap_decides_once(stack, sessionmaker):
    telegram, runner, delivery = stack
    approval_id = await new_approval(sessionmaker)
    await delivery.tick()

    sent = telegram.sent("sendMessage")
    notice = [p for p in sent if "Нужно ваше согласие" in p["text"]]
    assert len(notice) == 1 and "принять патч" in notice[0]["text"]
    tokens = buttons(telegram, sent.index(notice[0]))
    assert any(label.startswith("✅ Разрешить") for label in tokens)
    assert any(label.startswith("🚫 Запретить") for label in tokens)
    assert await status_of(sessionmaker, approval_id) == "pending"

    approve = next(data for label, data in tokens.items() if label.startswith("✅ Разрешить"))
    await runner.process(press(1, approve))
    assert await status_of(sessionmaker, approval_id) == "approved"
    reply = telegram.sent("sendMessage")[-1]
    assert "Разрешено." in reply["text"] and "Ничего не ждёт решения." in reply["text"]

    # повторное нажатие той же кнопки не решает второй раз (дедуп по command_id)
    await runner.process(press(2, approve))
    assert await status_of(sessionmaker, approval_id) == "approved"


async def test_the_reject_button_marks_the_approval_rejected(stack, sessionmaker):
    telegram, runner, delivery = stack
    approval_id = await new_approval(sessionmaker)
    await delivery.tick()
    tokens = buttons(telegram)
    reject = next(data for label, data in tokens.items() if label.startswith("🚫 Запретить"))
    await runner.process(press(1, reject))
    assert await status_of(sessionmaker, approval_id) == "rejected"
    assert "Отказано." in telegram.sent("sendMessage")[-1]["text"]
