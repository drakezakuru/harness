"""Экраны «Патчи агентов»: пустой список, предел списка, состояния, проверка базы, длинные списки файлов и тексты."""

import uuid

import pytest
from test_bot_budget_tasks import Backend
from test_bot_message_forms import app_for

from swarmdeck.bot.app import LIST_LIMIT
from swarmdeck.testing.telegram import OWNER_CHAT


def patch(n=1, **over):
    return {
        "patch_id": str(uuid.UUID(int=n)), "revision": "3", "state": "proposed", "summary": f"правка {n}", "base_label": "seed:swarmdeck",
        "digest": "sha256:" + "ab" * 32, "additions": 5, "deletions": 1, "base_check": {"state": "applies", "files": []},
        "files": [{"path": "backend/a.py", "additions": 5, "deletions": 1}], **over,
    }


class PatchBackend(Backend):
    def __init__(self, items=()):
        super().__init__()
        del self.patches  # базовый Backend хранит там список; нужен метод класса
        self.items = list(items)

    async def patches(self):
        return self.items

    async def patch(self, patch_id):
        return next(item for item in self.items if item["patch_id"] == str(patch_id))


def labels(reply):
    return [item.text for row in reply.rows for item in row]


async def test_an_empty_list_says_so_and_still_offers_refresh_and_back():
    bot, _ = app_for(PatchBackend())
    reply = await bot.patches_screen(OWNER_CHAT)
    assert "Патчей нет." in reply.text and labels(reply) == ["Обновить", "Назад", "Меню"]


async def test_the_list_shows_at_most_the_list_limit_and_one_button_per_patch():
    bot, _ = app_for(PatchBackend([patch(n) for n in range(1, LIST_LIMIT + 5)]))
    reply = await bot.patches_screen(OWNER_CHAT)
    assert reply.text.count("(+5/−1, файлов 1)") == LIST_LIMIT
    assert len([text for text in labels(reply) if text.startswith("🟡")]) == LIST_LIMIT


@pytest.mark.parametrize(("state", "icon"), [("proposed", "🟡"), ("accepted", "✅"), ("rejected", "✖"), ("странное", "•")])
async def test_each_state_has_its_own_icon_in_the_list(state, icon):
    bot, _ = app_for(PatchBackend([patch(1, state=state)]))
    assert f"{icon} правка 1" in (await bot.patches_screen(OWNER_CHAT)).text


async def test_a_long_summary_is_clipped_in_the_list_and_markup_is_escaped():
    bot, _ = app_for(PatchBackend([patch(1, summary="<b>" + "я" * 200)]))
    reply = await bot.patches_screen(OWNER_CHAT)
    assert "&lt;b&gt;" in reply.text and "<b>я" not in reply.text and "я" * 81 not in reply.text
    assert all(len(text) <= 50 for text in labels(reply) if text.startswith("🟡"))


async def test_only_a_proposed_patch_offers_accept_and_reject():
    bot, _ = app_for(PatchBackend())
    proposed = bot.patch_screen(OWNER_CHAT, patch(1, state="proposed"))
    assert "Принять…" in labels(proposed) and "Отклонить" in labels(proposed)
    for state in ("accepted", "rejected", "странное"):
        done = bot.patch_screen(OWNER_CHAT, patch(1, state=state))
        assert "Принять…" not in labels(done) and "Отклонить" not in labels(done) and "К списку" in labels(done)


@pytest.mark.parametrize(
    ("check", "expected"),
    [({"state": "applies"}, "Ложится на текущую базу: да"), ({"state": "conflict"}, "НЕТ — база изменилась"), ({"state": "?"}, "не проверено"), ({}, None), (None, None)],
)
async def test_the_base_check_is_shown_in_words_or_omitted(check, expected):
    bot, _ = app_for(PatchBackend())
    text = bot.patch_screen(OWNER_CHAT, patch(1, base_check=check)).text
    if expected is None:
        assert "Ложится на текущую базу" not in text
    else:
        assert expected in text


async def test_more_than_ten_files_are_summarized_and_the_state_is_in_words():
    files = [{"path": f"backend/f{n}.py", "additions": n, "deletions": 0} for n in range(14)]
    bot, _ = app_for(PatchBackend())
    text = bot.patch_screen(OWNER_CHAT, patch(1, files=files)).text
    assert "backend/f9.py" in text and "backend/f10.py" not in text and "…и ещё 4 файл(ов)" in text
    assert "ждёт решения" in text and "принят" in bot.patch_screen(OWNER_CHAT, patch(1, state="accepted")).text
    assert "Принять патч — не значит выложить его" in text  # приём ничего не применяет


async def test_the_checksum_is_shortened_and_the_prefix_is_shown_first():
    bot, _ = app_for(PatchBackend())
    text = bot.patch_screen(OWNER_CHAT, patch(1), prefix="Патч принят.").text
    assert text.startswith("Патч принят.") and "ab" * 8 in text and "ab" * 9 not in text
