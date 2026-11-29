"""BotApp._refresh: устаревшая кнопка обновляет именно свой экран, а не выполняет действие."""

import uuid

import pytest
from test_bot_budget_tasks import Backend
from test_bot_message_forms import app_for

from swarmdeck.bot import callbacks as cb
from swarmdeck.bot.app import _FINDING_ACTIONS, Reply
from swarmdeck.testing.telegram import OWNER_CHAT

TARGET = uuid.UUID(int=42)
NOTICE = "устарело-тест"  # NOTICE в приложении — пустая строка, по ней префикс не проверить

ASYNC_SCREENS = [
    "notifications_screen", "services_screen", "verify_screen", "patches_screen", "_bridge_addresses", "_bridge_created",
    "keys_screen", "claim_trust_screen", "models_screen", "budget_screen", "profiles_screen",
]
SYNC_CARDS = ["patch_screen", "finding_card", "task_card"]


class Lookups(Backend):
    async def patch(self, ident):
        return {"id": str(ident)}

    async def finding(self, ident):
        return {"id": str(ident)}

    async def task(self, ident):
        return {"id": str(ident)}


@pytest.fixture
def app():
    bot, _ = app_for(Lookups())
    for name in ASYNC_SCREENS:
        async def screen(chat, *, prefix="", _name=name):
            return Reply(text=f"{_name}|{prefix}")

        setattr(bot, name, screen)
    for name in SYNC_CARDS:
        setattr(bot, name, lambda chat, data, *, prefix="", _name=name: Reply(text=f"{_name}|{prefix}"))
    return bot


A = cb.Action
CASES = [
    (A.notifications_view, None, "notifications_screen"), (A.notifications_quiet, None, "notifications_screen"),
    (A.notifications_digest, None, "notifications_screen"), (A.services_view, None, "services_screen"),
    (A.verify_view, None, "verify_screen"), (A.patches_view, None, "patches_screen"),
    (A.patch_open, TARGET, "patch_screen"), (A.patch_reject, TARGET, "patch_screen"),
    (A.bridge_new, None, "_bridge_addresses"), (A.bridge_address, None, "_bridge_addresses"),
    (A.claim_trust_view, None, "claim_trust_screen"), (A.claim_trust_confirm, None, "claim_trust_screen"),
    (A.claim_trust_back, None, "claim_trust_screen"), (A.models_view, None, "models_screen"),
    (A.budget_view, None, "budget_screen"), (A.budget_confirm, None, "budget_screen"), (A.budget_toggle, None, "budget_screen"),
    (A.profile_run, None, "profiles_screen"), (A.key_toggle, None, "keys_screen"),
    (A.task_cancel, TARGET, "task_card"), (A.task_retry, TARGET, "task_card"),
    *[(action, TARGET, "finding_card") for action in sorted(_FINDING_ACTIONS, key=lambda item: item.name)],
]


@pytest.mark.parametrize(("action", "target", "expected"), CASES, ids=[f"{c[0].name}" for c in CASES])
async def test_a_stale_button_refreshes_its_own_screen_with_the_stale_notice(app, action, target, expected):
    reply = await app._refresh(OWNER_CHAT, cb.Callback(action, 1, 3, 0, target), NOTICE)
    assert reply.text == f"{expected}|{NOTICE}"


@pytest.mark.parametrize("action", [A.bridge_create, A.bridge_enable_ask, A.bridge_enable_confirm])
async def test_stale_bridge_buttons_return_to_the_created_card_only_after_creation(app, action):
    pressed = cb.Callback(action, 1, 0, 0, None)
    app.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "created"}
    assert (await app._refresh(OWNER_CHAT, pressed, NOTICE)).text == f"_bridge_created|{NOTICE}"
    app.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "preview"}
    assert (await app._refresh(OWNER_CHAT, pressed, NOTICE)).text == f"keys_screen|{NOTICE}"
    app.drafts.pop(OWNER_CHAT)
    assert (await app._refresh(OWNER_CHAT, pressed, NOTICE)).text == f"keys_screen|{NOTICE}"


async def test_unknown_actions_and_targetless_task_or_patch_buttons_fall_back_to_the_menu(app):
    for action, target in ((A.open_menu, None), (A.task_cancel, None), (A.patch_open, None), (A.finding_open, None)):
        reply = await app._refresh(OWNER_CHAT, cb.Callback(action, 1, 0, 0, target), NOTICE)
        assert NOTICE in reply.text and "swarmdeck" in reply.text
