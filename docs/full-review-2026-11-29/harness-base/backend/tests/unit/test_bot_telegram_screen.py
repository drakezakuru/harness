"""Экран «Telegram / редакция» бота и возврат к шагу формы моста."""

import uuid

import pytest
from test_bot_budget_tasks import Backend
from test_bot_message_forms import app_for

from swarmdeck.testing.telegram import OWNER_CHAT

QUEUED, PREVIEW, SENT, ASSIGN, REVOKED = (str(uuid.UUID(int=n)) for n in (1, 2, 3, 4, 5))


class TelegramBackend(Backend):
    sending = True

    def __init__(self):
        super().__init__()
        self.actions = []
        self.sources = []

    async def telegram(self):
        return {
            "status": {"external_sending": self.sending},
            "registry": [{"kind": "bot", "label": "Редактор", "enabled": True, "id": "r1"}, {"kind": "entity", "label": "Канал <b>", "enabled": False, "id": "r2"}],
            "drafts": [{"id": "d1", "revision": 2, "status": "accepted", "version": {"body": "т" * 600}}],
            "queue": [
                {"id": QUEUED, "kind": "post", "state": "queued", "scheduled_at": None, "revision": 3},
                {"id": PREVIEW, "kind": "post", "state": "preview", "scheduled_at": "2026-10-13", "revision": 1},
                {"id": SENT, "kind": "post", "state": "sent", "scheduled_at": None, "revision": 9},
            ],
            "assignments": [
                {"id": ASSIGN, "task_id": "t1", "actions": ["draft", "media"], "revoked": False, "revision": 2},
                {"id": REVOKED, "task_id": "t2", "actions": ["draft"], "revoked": True, "revision": 4},
            ],
            "media": [1, 2],
            "source_health": self.sources,
        }

    async def telegram_action(self, path, body):
        self.actions.append((path, body))


def labels(reply):
    return [item.text for row in reply.rows for item in row]


async def test_status_section_summarizes_counts_and_shows_the_sending_flag():
    bot, backend = app_for(TelegramBackend())
    reply = await bot.telegram_screen(OWNER_CHAT)
    assert "Внешняя отправка: включена" in reply.text and "Реестр: 2; черновики: 1; очередь: 3; медиа: 2" in reply.text
    backend.sending = False
    assert "ВЫКЛЮЧЕНА" in (await bot.telegram_screen(OWNER_CHAT)).text
    assert labels(reply)[-6:] == ["Реестр", "Назначения", "Источники", "Черновики", "Очередь", "Меню"]


async def test_registry_section_lists_entries_and_escapes_markup():
    bot, _ = app_for(TelegramBackend())
    text = (await bot.telegram_screen(OWNER_CHAT, "registry")).text
    assert "bot · Редактор · включён · r1" in text and "&lt;b&gt;" in text and "<b>Канал" not in text


async def test_drafts_section_clips_the_body():
    bot, _ = app_for(TelegramBackend())
    text = (await bot.telegram_screen(OWNER_CHAT, "drafts")).text
    assert "d1 · v2 · accepted" in text and "т" * 500 in text and "т" * 501 not in text


async def test_queue_section_offers_cancel_only_for_preview_and_queued_entries():
    bot, _ = app_for(TelegramBackend())
    reply = await bot.telegram_screen(OWNER_CHAT, "queue")
    cancels = [text for text in labels(reply) if text.startswith("Отменить")]
    assert cancels == [f"Отменить {QUEUED[:8]}", f"Отменить {PREVIEW[:8]}"]


async def test_assignments_section_offers_revoke_only_for_active_ones():
    bot, _ = app_for(TelegramBackend())
    reply = await bot.telegram_screen(OWNER_CHAT, "assignments")
    assert [text for text in labels(reply) if text.startswith("Отозвать")] == [f"Отозвать {ASSIGN[:8]}"]
    assert "активно" in reply.text and "отозвано" in reply.text


async def test_cancel_and_revoke_buttons_call_the_backend_with_the_buttons_revision():
    bot, backend = app_for(TelegramBackend())
    reply = await bot.telegram_screen(OWNER_CHAT, "queue")
    button = next(item for row in reply.rows for item in row if item.text == f"Отменить {QUEUED[:8]}")
    after = await bot.handle(_incoming(), data=button.callback_data)
    assert backend.actions == [(f"queue/{QUEUED}/cancel", {"expected_revision": 3})]
    assert "Реестр: " not in after.text and "queued" in after.text

    reply = await bot.telegram_screen(OWNER_CHAT, "assignments")
    button = next(item for row in reply.rows for item in row if item.text.startswith("Отозвать"))
    await bot.handle(_incoming(2), data=button.callback_data)
    assert backend.actions[-1] == (f"assignments/{ASSIGN}/revoke", {"expected_revision": 2})


def _incoming(update_id=1):
    from swarmdeck.bot.access import Incoming
    from swarmdeck.testing.telegram import OWNER_USER

    return Incoming(update_id, "callback_query", OWNER_CHAT, "private", OWNER_USER)


@pytest.mark.parametrize(
    ("step", "marker"),
    [("label", "метк"), ("aliases", "алиас"), ("placeholder", "ЗАГЛУШК"), ("preview", "Предпросмотр")],
)
def test_bridge_form_returns_to_the_current_step(step, marker):
    bot, _ = app_for()
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": step, "base_url": "http://127.0.0.1:12001/v1", "label": "м", "aliases": ["a"]}
    assert marker.lower() in bot._bridge_form(OWNER_CHAT).text.lower()


def test_bridge_form_without_a_known_step_is_the_main_menu_and_drops_the_draft():
    bot, _ = app_for()
    assert "swarmdeck" in bot._bridge_form(OWNER_CHAT).text
    bot.drafts[OWNER_CHAT] = {"kind": "bridge", "step": "created"}
    assert "swarmdeck" in bot._bridge_form(OWNER_CHAT).text and OWNER_CHAT not in bot.drafts


def source(label, **over):
    return {"source_id": str(uuid.uuid4()), "label": label, "enabled": True, "cursor_status": "active", "paused_until": None, "posts": 12, "filtered_share": None, "sampled": 0,
            "last_observed": "2026-10-12T21:47:49.935730+00:00", "last_run_status": "task_created", "next_due_at": "2026-10-13T21:00:00+00:00", **over}


async def test_sources_section_without_sources_says_where_they_are_added():
    bot, _ = app_for(TelegramBackend())
    text = (await bot.telegram_screen(OWNER_CHAT, "sources")).text
    assert "Источников пока нет" in text and "панели" in text


async def test_sources_section_shows_state_posts_last_post_and_pause_for_each_channel():
    backend = TelegramBackend()
    backend.sources = [
        source("Eclipse_Node", filtered_share=0.67, sampled=100),
        source("Закрытый", cursor_status="session_missing", posts=0, last_observed=None),
        source("Отозван", cursor_status="session_revoked"),
        source("Выключен", enabled=False),
        source("Флуд", paused_until="2026-10-13T03:30:00+00:00", last_run_status="rate_limited"),
        source("Новый", cursor_status=None),
    ]
    bot, _ = app_for(backend)
    text = (await bot.telegram_screen(OWNER_CHAT, "sources")).text
    assert "Каналов-источников: 6" in text
    lines = {line.split(" · ")[0]: line for line in text.split("\n") if " · " in line}
    assert "читается · постов 12 · последний пост: 2026-10-12 21:47 · отброшено фильтром 67 %" in lines["Eclipse_Node"]
    assert "последний обход" not in lines["Eclipse_Node"] and "отброшено фильтром" not in lines["Новый"]  # нет оценки — доли нет
    assert "нет сессии читателя · постов 0 · последний пост: нет" in lines["Закрытый"]
    assert "сессия отозвана" in lines["Отозван"] and "выключен" in lines["Выключен"]
    assert "пауза до 2026-10-13 03:30" in lines["Флуд"] and "последний обход: rate_limited" in lines["Флуд"]
    assert "читается" in lines["Новый"]  # курсора ещё нет — канал считается рабочим, а не сломанным


async def test_sources_section_escapes_channel_names_and_caps_the_list():
    backend = TelegramBackend()
    backend.sources = [source("<b>x</b> & co")] + [source(f"к{n}") for n in range(30)]
    bot, _ = app_for(backend)
    text = (await bot.telegram_screen(OWNER_CHAT, "sources")).text
    assert "&lt;b&gt;x&lt;/b&gt; &amp; co" in text and "<b>x</b>" not in text
    assert "Каналов-источников: 31" in text and text.count(" · постов ") == 20  # показываются первые 20


async def test_the_sources_button_opens_the_section_and_every_section_links_back_to_it():
    backend = TelegramBackend()
    backend.sources = [source("Eclipse_Node")]
    bot, _ = app_for(backend)
    status = await bot.telegram_screen(OWNER_CHAT)
    button = next(item for row in status.rows for item in row if item.text == "Источники")
    opened = await bot.handle(_incoming(), data=button.callback_data)
    assert "Каналов-источников: 1" in opened.text and "Eclipse_Node" in opened.text
    assert "Источники" in labels(opened)
