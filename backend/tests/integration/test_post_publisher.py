"""Отправка одобренных постов: один пост — одна отправка, только одобренные, сбой Telegram не теряет пост."""

import json
import uuid

import httpx
import pytest

from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.db import transaction
from swarmdeck.services import post_publisher, posts

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)
CHAT = -1004319747276


class Telegram:
    def __init__(self, ok=True):
        self.ok, self.sent = ok, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content))
        if not self.ok:
            return httpx.Response(400, json={"ok": False, "description": "bad"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})


def publisher(sessionmaker, tg):
    api = TelegramApi("0:" + "t" * 30, client=httpx.AsyncClient(transport=httpx.MockTransport(tg.handler)))
    return post_publisher.PostPublisher(sessionmaker, api, chat_id=CHAT, owner_id=OWNER)


async def make(sessionmaker, html="<b>Привет</b>", approve=True):
    async with transaction(sessionmaker) as session:
        row = await posts.create(session, OWNER, html=html, title="t", source="manual")
        if approve:
            await posts.approve(session, OWNER, row.id, expected_revision=row.revision, sending_enabled=True)
        return row.id


async def status(sessionmaker, post_id):
    async with transaction(sessionmaker) as session:
        row = await posts.get(session, OWNER, post_id)
        return row.status, row.error


async def test_an_approved_post_is_sent_once_to_the_channel(sessionmaker):
    tg = Telegram()
    post = await make(sessionmaker)
    pub = publisher(sessionmaker, tg)
    assert await pub.tick() == 1 and await pub.tick() == 0
    assert len(tg.sent) == 1 and tg.sent[0]["chat_id"] == CHAT and tg.sent[0]["parse_mode"] == "HTML"
    assert (await status(sessionmaker, post))[0] == "sent"


async def test_drafts_are_never_sent(sessionmaker):
    tg = Telegram()
    post = await make(sessionmaker, approve=False)
    assert await publisher(sessionmaker, tg).tick() == 0 and tg.sent == []
    assert (await status(sessionmaker, post))[0] == "draft"


async def test_a_telegram_failure_marks_the_post_failed_without_retrying(sessionmaker):
    tg = Telegram(ok=False)
    post = await make(sessionmaker)
    pub = publisher(sessionmaker, tg)
    assert await pub.tick() == 0 and await pub.tick() == 0
    state, error = await status(sessionmaker, post)
    assert state == "failed" and "Telegram" in error and len(tg.sent) == 1


async def test_a_post_left_in_sending_state_is_not_resent_after_a_crash(sessionmaker):
    tg = Telegram()
    post = await make(sessionmaker)
    async with transaction(sessionmaker) as session:
        row = await posts.get(session, OWNER, post, lock=True)
        row.note = post_publisher.SENDING
    assert await publisher(sessionmaker, tg).tick() == 0 and tg.sent == []
    state, error = await status(sessionmaker, post)
    assert state == "failed" and "неизвестен" in error
