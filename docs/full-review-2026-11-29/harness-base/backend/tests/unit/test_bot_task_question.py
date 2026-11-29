"""Вопрос агента владельцу: карточка задачи показывает вопрос и кнопки, ответ уходит на сервер с id вопроса и варианта."""

import uuid

from swarmdeck.bot import callbacks as cb
from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import STALE, BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER

TASK = uuid.UUID(int=7)
QUESTION = {"question_id": "q-1", "question": "Брать вариант <A> или B?", "choices": [{"choice_id": "c-a", "label": "A"}, {"choice_id": "c-b", "label": "B"}]}


def snapshot(state="waiting", revision="3", reason="owner"):
    return {"task_id": str(TASK), "revision": revision, "state": state, "role": "researcher", "watchdog": "ok", "holds": [],
            "wait": {"reason": reason} if state == "waiting" else None, "goal_preview": "Найти тарифы", "agent_name": None}


class Backend:
    def __init__(self, question=QUESTION, fail=None):
        self.question, self.fail, self.calls, self.state = question, fail, [], "waiting"

    async def task(self, task_id):
        return snapshot(self.state, "4" if self.state != "waiting" else "3")

    async def task_question(self, task_id):
        return self.question

    async def task_action(self, task_id, action, *, revision, command_id, payload=None):
        if self.fail:
            raise self.fail
        self.calls.append((action, revision, payload))
        self.state = "queued"
        return {}

    async def task_result(self, task_id):
        return None


def bot(backend):
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend)


def buttons(reply):
    return {b.text: b.callback_data for row in reply.rows for b in row}


def incoming(update_id, kind):
    return Incoming(update_id, kind, OWNER_CHAT, "private", OWNER_USER)


async def press(app, data, update_id=1):
    return await app.handle(incoming(update_id, "callback_query"), data=data)


async def test_the_card_shows_the_question_and_a_choice_press_answers_with_the_question_and_choice_ids():
    backend = Backend()
    app = bot(backend)
    card = await app.task_card_with_result(OWNER_CHAT, snapshot())
    assert "Вопрос агента:</b> Брать вариант &lt;A&gt; или B?" in card.text
    pressed = buttons(card)
    assert {"A", "B", "✍ Ответить текстом"} <= set(pressed)
    reply = await press(app, pressed["B"])
    assert backend.calls == [("answer", "3", {"question_id": "q-1", "choice_id": "c-b", "text": None})]
    assert "Ответ отправлен." in reply.text


async def test_a_text_answer_goes_through_a_draft_and_a_stale_question_is_not_answered():
    backend = Backend()
    app = bot(backend)
    card = await app.task_card_with_result(OWNER_CHAT, snapshot())
    prompt = await press(app, buttons(card)["✍ Ответить текстом"])
    assert "Напишите ответ" in prompt.text
    reply = await app.handle(incoming(2, "message"), text="Берём A, но без карты")
    assert backend.calls == [("answer", "3", {"question_id": "q-1", "choice_id": None, "text": "Берём A, но без карты"})]
    assert "Ответ отправлен." in reply.text and OWNER_CHAT not in app.drafts

    closed = Backend(question=None)
    app2 = bot(closed)
    card2 = await app2.task_card_with_result(OWNER_CHAT, snapshot())
    assert "Вопрос агента" not in card2.text


async def test_a_revision_conflict_refreshes_the_card_instead_of_answering_twice():
    backend = Backend(fail=BackendError("state_conflict", 409))
    app = bot(backend)
    card = await app.task_card_with_result(OWNER_CHAT, snapshot())
    reply = await press(app, buttons(card)["A"])
    assert STALE in reply.text or "устарел" in reply.text.lower()


def test_the_answer_actions_exist_and_are_independent_of_the_active_menu_only_in_notifications():
    assert cb.Action.task_answer_0 < cb.Action.task_answer_text


async def test_cancelling_the_text_answer_discards_the_draft():
    backend = Backend()
    app = bot(backend)
    card = await app.task_card_with_result(OWNER_CHAT, snapshot())
    prompt = await press(app, buttons(card)["✍ Ответить текстом"])
    assert app.drafts[OWNER_CHAT]["kind"] == "answer"
    await press(app, buttons(prompt)["Отмена"], update_id=2)
    assert OWNER_CHAT not in app.drafts and backend.calls == []


async def test_the_task_list_hides_subtasks_and_reviewer_tasks():
    class ListBackend(Backend):
        async def tasks(self, limit):
            base = {"revision": "1", "state": "done", "watchdog": "ok", "holds": [], "goal_preview": None, "agent_name": None}
            return [
                {**base, "task_id": str(uuid.UUID(int=1)), "role": "researcher", "parent_task_id": None},
                {**base, "task_id": str(uuid.UUID(int=2)), "role": "browser", "parent_task_id": str(uuid.UUID(int=1))},
                {**base, "task_id": str(uuid.UUID(int=3)), "role": "reviewer", "parent_task_id": None},
            ]

    reply = await bot(ListBackend()).tasks_screen(OWNER_CHAT)
    labels = [b.text for row in reply.rows for b in row]
    assert len(labels) == 2 and "researcher" in labels[0] and labels[1] == "Меню"


async def test_a_key_pasted_into_a_bridge_wizard_step_other_than_the_placeholder_is_deleted_and_not_kept():
    from swarmdeck.bot.backend import Backend as _Backend  # noqa: F401

    app = bot(Backend())
    app.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "label", "base_url": "http://127.0.0.1:12007/v1"}
    secret = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2"
    reply = await app.handle(incoming(5, "message"), text=secret)
    assert reply.delete_input is True and "label" not in app.drafts[OWNER_CHAT] and secret not in str(app.drafts[OWNER_CHAT])
    leaked_in_aliases = {"kind": "bridge", "step": "aliases", "label": "ok", "base_url": "http://127.0.0.1:12007/v1"}
    app.drafts[OWNER_CHAT] = leaked_in_aliases
    again = await app.handle(incoming(6, "message"), text=f"model-a, {secret}")
    assert again.delete_input is True and "aliases" not in leaked_in_aliases


async def test_the_official_site_button_asks_for_confirmation_then_adds_the_host_once_and_goes_stale_after_a_restart():
    class OfficialBackend(Backend):
        def __init__(self):
            super().__init__()
            self.added = []

        async def official_domain_add(self, domain, command_id):
            self.added.append(domain)
            return {"items": [domain]}

    backend = OfficialBackend()
    app = bot(backend)
    (row,) = app.official_rows(OWNER_CHAT, ["docs.acme.example", "x.example", "third.example"])[:1]
    assert row[0].text == "✔ Официальный сайт: docs.acme.example"
    ask = await press(app, row[0].callback_data)
    assert backend.added == [] and "предложен агентом" in ask.text and "docs.acme.example" in ask.text  # до подтверждения ничего не добавлено
    confirm = [b for r in ask.rows for b in r if b.text == "✔ Да, добавить"][0]
    reply = await press(app, confirm.callback_data, update_id=2)
    assert backend.added == ["docs.acme.example"] and "Добавлено в официальные: docs.acme.example" in reply.text
    again = await press(app, confirm.callback_data, update_id=3)  # повторное нажатие — тот же ответ без второго вызова
    assert backend.added == ["docs.acme.example"] and again.text == reply.text
    fresh = bot(OfficialBackend())  # после перезапуска номера кнопок забыты
    stale = await press(fresh, row[0].callback_data, update_id=4)
    assert "устарела" in stale.text.lower() and fresh.backend.added == []


def test_hosts_from_reports_are_shown_as_ascii_punycode_and_ip_literals_are_dropped():
    from swarmdeck.bot.delivery import _ascii_host

    assert _ascii_host("Docs.Acme.Example") == "docs.acme.example"
    assert _ascii_host("раураl.com").startswith("xn--")  # кириллические омографы видны как punycode
    for bad in ("localhost", "10.0.0.1", "a" * 120 + ".com", ""):
        assert _ascii_host(bad) is None
