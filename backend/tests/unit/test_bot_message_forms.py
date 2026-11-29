"""Текстовые сообщения владельца: быстрая постановка, пошаговые формы, отказ на ключи и слишком длинный текст."""

import uuid

import pytest
from test_bot_budget_tasks import Backend

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import FILE_GOAL_LIMIT, GOAL_LIMIT, BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER

SECRET = "sk-" + "a" * 40
_ids = iter(range(1000, 10**6))


class TaskBackend(Backend):
    async def create_task(self, goal, command_id, *, role, important):
        snapshot = await super().create_task(goal, command_id, role=role, important=important)
        return {**snapshot, "revision": "1", "watchdog": "ok"}


def app_for(backend=None):
    backend = backend or TaskBackend()
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend), backend


def budget_draft(**extra):
    return {"kind": "budget", "step": "amount", "limit_usd": None, "revision": "7", "enabled": True, **extra}


async def say(bot: BotApp, text: str, *, from_file=False):
    return await bot.handle(Incoming(next(_ids), "message", OWNER_CHAT, "private", OWNER_USER), text=text, from_file=from_file)


@pytest.mark.parametrize("command", ["/start", "/menu", " /menu "])
async def test_start_and_menu_reset_any_draft(command):
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "goal"}
    reply = await say(bot, command)
    assert "swarmdeck" in reply.text and OWNER_CHAT not in bot.drafts


async def test_empty_text_shows_the_menu_but_an_empty_budget_amount_asks_again():
    bot, _ = app_for()
    assert "swarmdeck" in (await say(bot, "   ")).text
    bot.drafts[OWNER_CHAT] = budget_draft()
    assert "числом" in (await say(bot, "")).text


async def test_too_long_text_is_refused_but_a_file_may_be_longer():
    bot, backend = app_for()
    long_text = "а" * (GOAL_LIMIT + 1)
    reply = await say(bot, long_text)
    assert "Слишком длинное" in reply.text and backend.created == []
    await say(bot, long_text, from_file=True)
    assert len(backend.created) == 1
    assert "Слишком длинное" in (await say(bot, "а" * (FILE_GOAL_LIMIT + 1), from_file=True)).text


async def test_text_that_looks_like_a_key_is_deleted_and_creates_no_task():
    bot, backend = app_for()
    reply = await say(bot, f"найди кредиты, мой ключ {SECRET}")
    assert reply.delete_input and "Ключи через бота не принимаются" in reply.text and backend.created == []


async def test_plain_text_is_quick_created_as_a_normal_researcher_task():
    bot, backend = app_for()
    reply = await say(bot, "найди бесплатные кредиты")
    assert [(goal, role, important) for goal, role, important, _ in backend.created] == [("найди бесплатные кредиты", "researcher", False)]
    assert "Принято: найди бесплатные кредиты" in reply.text


async def test_quick_create_failure_is_shown_without_a_traceback():
    class Failing(TaskBackend):
        async def create_task(self, goal, command_id, *, role, important):
            raise BackendError("system_paused", 409)

    bot, _ = app_for(Failing())
    reply = await say(bot, "задача")
    assert reply.text and "Traceback" not in reply.text


async def test_the_same_update_id_gives_the_same_command_id_so_a_resend_is_not_a_second_task():
    bot, backend = app_for()
    update = Incoming(777, "message", OWNER_CHAT, "private", OWNER_USER)
    await bot.handle(update, text="одна")
    await bot.handle(update, text="одна")
    assert backend.created[0][3] == backend.created[1][3]


async def test_answer_draft_refuses_overlong_answers_and_drops_the_draft():
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "answer", "task": str(uuid.uuid4()), "revision": 1}
    reply = await say(bot, "я" * 1001)
    assert "сократите до 1000" in reply.text and OWNER_CHAT not in bot.drafts


@pytest.mark.parametrize("text", ["abc", "-5", "1e3", "1.1234567890123", "١٢٣", "01"])
async def test_budget_amount_must_be_a_plain_non_negative_number(text):
    bot, backend = app_for()
    bot.drafts[OWNER_CHAT] = budget_draft()
    reply = await say(bot, text)
    assert "неотрицательную сумму" in reply.text and bot.drafts[OWNER_CHAT]["limit_usd"] is None


async def test_budget_amount_from_a_file_is_not_accepted_and_valid_amounts_reach_confirmation():
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = budget_draft()
    assert "неотрицательную сумму" in (await say(bot, "25", from_file=True)).text
    for amount in ("0", "25", "12.50"):
        bot.drafts[OWNER_CHAT] = budget_draft()
        reply = await say(bot, amount)
        assert bot.drafts[OWNER_CHAT]["limit_usd"] == amount and reply.rows


async def test_budget_draft_on_other_steps_shows_confirmation_or_the_screen_instead_of_taking_text():
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = budget_draft(step="confirm", limit_usd="10")
    confirm = await say(bot, "что-то")
    assert confirm.rows and "limit_usd" in bot.drafts[OWNER_CHAT]
    bot.drafts[OWNER_CHAT] = budget_draft(step="other")
    assert (await say(bot, "что-то")).rows


async def test_bridge_label_aliases_and_placeholder_steps_validate_input():
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "label", "base_url": "http://127.0.0.1:12001/v1"}
    assert "слишком длинная" in (await say(bot, "м" * 81)).text
    assert bot.drafts[OWNER_CHAT]["step"] == "label"
    await say(bot, "Мой мост")
    assert bot.drafts[OWNER_CHAT]["step"] == "aliases" and bot.drafts[OWNER_CHAT]["label"] == "Мой мост"
    for bad in ("a,a", "bad alias", ",", ",".join(f"m{n}" for n in range(21)), "-start", "ключ"):
        assert "разных алиасов" in (await say(bot, bad)).text
        assert bot.drafts[OWNER_CHAT]["step"] == "aliases"
    await say(bot, "fast, slow:2")
    assert bot.drafts[OWNER_CHAT]["aliases"] == ["fast", "slow:2"] and bot.drafts[OWNER_CHAT]["step"] == "placeholder"
    wrong = await say(bot, "настоящее-значение")
    assert wrong.delete_input and bot.drafts[OWNER_CHAT]["step"] == "placeholder"
    done = await say(bot, "заглушка")
    assert done.delete_input and bot.drafts[OWNER_CHAT]["step"] == "preview"
    assert bot.drafts[OWNER_CHAT]["placeholder_confirmed"] is True
    again = await say(bot, "ещё текст")
    assert again.text and bot.drafts[OWNER_CHAT]["step"] == "preview"


@pytest.mark.parametrize("step", ["label", "aliases", "placeholder", "preview"])
async def test_a_key_in_the_bridge_form_is_deleted_and_never_stored(step):
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": step, "base_url": "http://127.0.0.1:12001/v1", "label": "м", "aliases": ["a"]}
    reply = await say(bot, SECRET)
    assert reply.delete_input and SECRET not in str(bot.drafts[OWNER_CHAT])


async def test_task_form_goal_moves_to_roles_and_other_steps_redisplay_their_screen():
    bot, backend = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "task", "step": "goal"}
    roles = await say(bot, "цель задачи")
    assert bot.drafts[OWNER_CHAT]["goal"] == "цель задачи" and bot.drafts[OWNER_CHAT]["role"] == "researcher" and roles.rows
    assert backend.created == []
    for step in ("role", "important", "preview"):
        bot.drafts[OWNER_CHAT] = {"kind": "task", "step": step, "goal": "цель", "role": "researcher", "important": False}
        reply = await say(bot, "лишний текст")
        assert reply.rows and bot.drafts[OWNER_CHAT]["goal"] == "цель"
    assert backend.created == []
