"""Кнопки форм без актуального черновика или с чужой ревизией ничего не меняют.

В приложении `STALE` — пустая строка, поэтому «устарело» проверяется состоянием: черновик не изменён, backend не вызван."""

import pytest
from test_bot_message_forms import Incoming, TaskBackend, app_for, budget_draft

from swarmdeck.bot import callbacks as cb
from swarmdeck.testing.telegram import OWNER_CHAT, OWNER_USER

A = cb.Action
_updates = iter(range(5000, 10**6))


async def press(bot, action, *, revision=0):
    token = bot._button(OWNER_CHAT, "x", action, menu=bot._new_menu(OWNER_CHAT), revision=revision).callback_data
    return await bot.handle(Incoming(next(_updates), "callback_query", OWNER_CHAT, "private", OWNER_USER), data=token)


BUDGET_ACTIONS = [
    (A.budget_amount, {}), (A.budget_back, {"step": "confirm"}), (A.budget_enable, {"step": "screen"}),
    (A.budget_disable, {"step": "screen"}), (A.budget_toggle, {"step": "confirm"}), (A.budget_confirm, {"step": "confirm"}),
]


@pytest.mark.parametrize(("action", "extra"), BUDGET_ACTIONS, ids=[item[0].name for item in BUDGET_ACTIONS])
async def test_budget_buttons_need_a_matching_draft_and_revision(action, extra):
    bot, backend = app_for(TaskBackend())
    cases = [(None, 7), (budget_draft(limit_usd="999", **extra), 8), ({"kind": "task", "step": "goal"}, 7)]  # нет черновика, чужая ревизия, чужая форма
    for draft, revision in cases:
        bot.drafts.pop(OWNER_CHAT, None)
        if draft is not None:
            bot.drafts[OWNER_CHAT] = draft
        await press(bot, action, revision=revision)
        # вместо действия — свежий экран лимита из backend (значение 999 из чужого черновика не применено)
        assert bot.drafts[OWNER_CHAT]["step"] == "screen" and bot.drafts[OWNER_CHAT]["limit_usd"] == "200"
    assert backend.patches == []


async def test_budget_toggle_enable_disable_and_back_follow_the_draft():
    bot, backend = app_for(TaskBackend())
    bot.drafts[OWNER_CHAT] = budget_draft(step="screen", enabled=False)
    await press(bot, A.budget_enable, revision=7)
    assert bot.drafts[OWNER_CHAT]["enabled"] is True and bot.drafts[OWNER_CHAT]["confirm_origin"] == "screen"
    bot.drafts[OWNER_CHAT]["step"] = "screen"
    await press(bot, A.budget_disable, revision=7)
    assert bot.drafts[OWNER_CHAT]["enabled"] is False and bot.drafts[OWNER_CHAT]["step"] == "confirm"
    await press(bot, A.budget_toggle, revision=7)
    assert bot.drafts[OWNER_CHAT]["enabled"] is True
    bot.drafts[OWNER_CHAT]["confirm_origin"] = "amount"
    assert "Введите лимит" in (await press(bot, A.budget_back, revision=7)).text
    bot.drafts[OWNER_CHAT].update(step="confirm", confirm_origin="screen")
    assert "Введите лимит" not in (await press(bot, A.budget_back, revision=7)).text
    assert backend.patches == []


@pytest.mark.parametrize("action", [A.claim_trust_back, A.claim_trust_confirm])
async def test_claim_trust_buttons_need_the_confirm_draft_with_the_same_revision(action):
    bot, backend = app_for(TaskBackend())
    await press(bot, action, revision=3)
    for draft in (
        {"kind": "claim_trust", "step": "confirm", "mode": "confirm", "revision": "4"},  # чужая ревизия
        {"kind": "budget", "step": "confirm", "revision": "3"},  # чужая форма
        {"kind": "claim_trust", "step": "other", "revision": "3"},  # не тот шаг
    ):
        bot.drafts[OWNER_CHAT] = dict(draft)
        await press(bot, action, revision=3)
    assert backend.claim_patches == []


async def test_claim_trust_back_drops_the_draft_without_saving_and_confirm_saves_once():
    bot, backend = app_for(TaskBackend())
    draft = {"kind": "claim_trust", "step": "confirm", "mode": "confirm", "revision": "3"}
    bot.drafts[OWNER_CHAT] = dict(draft)
    await press(bot, A.claim_trust_back, revision=3)
    assert OWNER_CHAT not in bot.drafts and backend.claim_patches == []
    bot.drafts[OWNER_CHAT] = dict(draft)
    await press(bot, A.claim_trust_confirm, revision=3)
    assert OWNER_CHAT not in bot.drafts and [item["mode"] for item in backend.claim_patches] == ["confirm"]


@pytest.mark.parametrize(
    "action",
    [A.task_role_researcher, A.task_role_finder, A.task_role_browser, A.task_role_coder, A.task_important_yes, A.task_important_no,
     A.task_edit_goal, A.task_edit_role, A.task_edit_important, A.task_back],
)
async def test_task_form_buttons_without_a_task_draft_go_to_the_menu_and_create_nothing(action):
    bot, backend = app_for(TaskBackend())
    assert "swarmdeck" in (await press(bot, action)).text
    bot.drafts[OWNER_CHAT] = budget_draft()
    assert "swarmdeck" in (await press(bot, action)).text and OWNER_CHAT not in bot.drafts
    assert backend.created == []


@pytest.mark.parametrize(
    ("action", "role"),
    [(A.task_role_researcher, "researcher"), (A.task_role_finder, "finder"), (A.task_role_browser, "browser"), (A.task_role_coder, "coder")],
)
async def test_role_buttons_set_the_role_only_on_the_role_step(action, role):
    bot, _ = app_for(TaskBackend())
    bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "goal", "goal": "г"}
    await press(bot, action)
    assert OWNER_CHAT not in bot.drafts  # не тот шаг: форма сброшена, роль не принята
    bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "role", "goal": "г"}
    await press(bot, action)
    assert bot.drafts[OWNER_CHAT]["role"] == role and bot.drafts[OWNER_CHAT]["step"] == "important"


async def test_importance_buttons_set_the_flag_only_on_the_importance_step():
    bot, _ = app_for(TaskBackend())
    bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "role", "goal": "г", "role": "coder"}
    await press(bot, A.task_important_yes)
    assert OWNER_CHAT not in bot.drafts
    for action, expected in ((A.task_important_yes, True), (A.task_important_no, False)):
        bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "important", "goal": "г", "role": "coder"}
        await press(bot, action)
        assert bot.drafts[OWNER_CHAT]["important"] is expected and bot.drafts[OWNER_CHAT]["step"] == "preview"


async def test_back_and_edit_buttons_return_to_the_right_form_screen():
    bot, backend = app_for(TaskBackend())
    base = {"kind": "task", "goal": "цель", "role": "coder", "important": True}
    cases = [(A.task_edit_goal, "preview", "цель"), (A.task_back, "role", "цель"), (A.task_edit_role, "preview", "роль"),
             (A.task_back, "important", "роль"), (A.task_edit_important, "preview", "важн"), (A.task_back, "preview", "важн")]
    for action, step, marker in cases:
        bot.drafts[OWNER_CHAT] = {**base, "step": step}
        assert marker in (await press(bot, action)).text.lower(), (action, step)
    assert backend.created == []
