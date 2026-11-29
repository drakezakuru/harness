"""2b: сессии в боте — список, выбор (сохраняется), сообщения и отправка."""

import uuid

from swarmdeck.bot.access import BotSettings, Incoming
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER

S1, S2 = uuid.UUID(int=11), uuid.UUID(int=12)
MESSAGES = {"messages": [
    {"id": 2, "author": "conductor", "content": "Готово: <3 тарифа>", "created_at": "2026-11-09T10:05:00+00:00"},
    {"id": 1, "author": "owner", "content": "Найди тарифы", "created_at": "2026-11-09T10:00:00+00:00"},
], "more": False}


class Backend:
    def __init__(self, *, sessions=None, current=None, fail=None):
        self.items = sessions if sessions is not None else [
            {"session_id": str(S1), "title": "Тарифы", "latest_activity_at": "2026-11-09T10:05:00+00:00"},
            {"session_id": str(S2), "title": "Второй разговор", "latest_activity_at": "2026-11-08T09:00:00+00:00"},
        ]
        self.current, self.fail = current, fail
        self.selected, self.sent = [], []

    async def sessions(self, limit, archive="active"):
        return self.items[:limit]

    async def session_messages(self, session_id, limit):
        return MESSAGES

    async def session_send(self, session_id, text, command_id):
        if self.fail:
            raise self.fail
        self.sent.append((session_id, text, command_id))
        return {"state": "dispatched"}

    async def current_session(self):
        return self.current

    async def set_current_session(self, session_id):
        self.selected.append(session_id)
        self.current = session_id
        return session_id


def bot(backend):
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend)


def buttons(reply):
    return {b.text: b.callback_data for row in reply.rows for b in row}


def incoming(update_id):
    return Incoming(update_id, "message", OWNER_CHAT, "private", OWNER_USER)


async def press(app, data, update_id=1):
    return await app.handle(Incoming(update_id, "callback_query", OWNER_CHAT, "private", OWNER_USER), data=data)


async def test_the_list_marks_the_current_session_and_opens_one():
    backend = Backend(current=S1)
    app = bot(backend)
    screen = await app.sessions_screen(OWNER_CHAT)
    assert "✅ Тарифы" in screen.text and "✅ ✅ Тарифы" not in screen.text
    pressed = buttons(screen)
    assert "✅ Тарифы" in pressed and "Второй разговор" in pressed

    card = await press(app, pressed["Второй разговор"])
    assert backend.selected == [S2]  # выбор ушёл на сервер — панель его увидит
    assert "<b>Второй разговор</b>" in card.text
    assert "Агент</b> · 11-09 10:05" in card.text
    assert "Готово: &lt;3 тарифа&gt;" in card.text  # экранирование
    assert {"✍ Написать", "🔄 Обновить", "К списку"} <= set(buttons(card))


async def test_empty_list_says_where_to_create_a_session():
    app = bot(Backend(sessions=[]))
    screen = await app.sessions_screen(OWNER_CHAT)
    assert "Сессий пока нет — создайте её в панели → Чат." in screen.text


async def test_writing_goes_through_a_draft_and_sends_one_message():
    backend = Backend()
    app = bot(backend)
    card = await app.session_screen(OWNER_CHAT, S1)
    prompt = await press(app, buttons(card)["✍ Написать"])
    assert "Сообщение в сессию" in prompt.text

    sent = await app.handle(incoming(2), text="Добавь ещё провайдера")
    assert backend.sent and backend.sent[0][0] == S1 and backend.sent[0][1] == "Добавь ещё провайдера"
    assert "Отправлено." in sent.text
    assert any("Обновить" in label for label in buttons(sent))
    assert OWNER_CHAT not in app.drafts  # черновик закрыт после отправки


async def test_a_stale_send_refreshes_the_card_instead_of_failing():
    backend = Backend(fail=BackendError("stale_revision", 409))
    app = bot(backend)
    card = await app.session_screen(OWNER_CHAT, S1)
    await press(app, buttons(card)["✍ Написать"])
    # исключение поймано обработчиком: карточка перерисована, а не текст ошибки
    reply = await app.handle(incoming(2), text="привет")
    assert "<b>Тарифы</b>" in reply.text
    assert "stale" not in reply.text.lower() and "ошибка" not in reply.text.lower()


async def test_no_session_draft_does_not_create_a_task():
    """Раньше любой текст вне формы ставил задачу — черновик сессии не должен этого делать."""
    backend = Backend()
    app = bot(backend)
    app.drafts[OWNER_CHAT] = {"kind": "session_message", "session_id": str(S1)}
    created = []

    async def create_task(*a, **k):
        created.append(a)
        return {}

    backend.create_task = create_task
    await app.handle(incoming(2), text="сообщение")
    assert created == [] and backend.sent


async def test_leaving_the_write_prompt_cancels_the_draft():
    """«Отмена» (или любая другая кнопка) закрывает черновик: текст не должен уехать в сессию."""
    backend = Backend()
    app = bot(backend)
    card = await app.session_screen(OWNER_CHAT, S1)
    prompt = await press(app, buttons(card)["✍ Написать"])
    assert OWNER_CHAT in app.drafts
    await press(app, buttons(prompt)["Отмена"], update_id=2)
    assert OWNER_CHAT not in app.drafts
    # следующий текст — обычная постановка задачи, а не сообщение в сессию
    created = []

    async def create_task(goal, command_id, *, role, important):
        created.append(goal)
        return {"task_id": str(uuid.UUID(int=99)), "revision": "1", "state": "queued", "role": role, "watchdog": "ok",
                "holds": [], "wait": None, "goal_preview": goal, "agent_name": None}

    backend.create_task = create_task
    await app.handle(incoming(3), text="новая задача")
    assert created == ["новая задача"] and backend.sent == []
