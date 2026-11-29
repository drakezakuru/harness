import uuid

from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.backend import BackendError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


def snapshot(state, **extra):
    return {"task_id": str(uuid.uuid4()), "revision": "3", "role": "researcher", "state": state, "watchdog": "ok", "holds": [],
            "goal_preview": "Найти кредиты", **extra}


class Backend:
    def __init__(self, result=None, fail=False):
        self.result, self.fail, self.asked = result, fail, 0

    async def task_result(self, task_id):
        self.asked += 1
        if self.fail:
            raise BackendError("unavailable", 503)
        return self.result


def bot(backend):
    return BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, backend)


async def test_a_finished_task_shows_its_summary_limits_and_files_escaped_and_clipped():
    result = {"summary": "Нашёл <b>3</b> способа " + "я" * 3000, "reason": None, "limitations": ["без проверки", "a", "b", "скрыто"], "artifact_ids": ["x", "y"]}
    reply = await bot(Backend(result)).task_card_with_result(OWNER_CHAT, snapshot("done"))
    assert "<b>Итог:</b> Нашёл &lt;b&gt;3&lt;/b&gt; способа" in reply.text and "…" in reply.text and len(reply.text) < 3600
    assert "• без проверки" in reply.text and "скрыто" not in reply.text and "Файлов: 2" in reply.text


async def test_a_failed_task_shows_the_reason_and_a_running_one_never_asks_for_a_result():
    failed = await bot(Backend({"summary": "Не вышло", "reason": "Внутренняя ошибка исполнителя.", "limitations": [], "artifact_ids": []})).task_card_with_result(OWNER_CHAT, snapshot("failed"))
    assert "Причина: Внутренняя ошибка исполнителя." in failed.text and "↻ Повторить" in [b.text for row in failed.rows for b in row]
    backend = Backend({"summary": "x"})
    running = await bot(backend).task_card_with_result(OWNER_CHAT, snapshot("running"))
    assert "Итог" not in running.text and backend.asked == 0


async def test_a_result_read_failure_keeps_the_card():
    reply = await bot(Backend(fail=True)).task_card_with_result(OWNER_CHAT, snapshot("done"))
    assert "Состояние" in reply.text and "Итог" not in reply.text
    assert "Итог" not in (await bot(Backend(None)).task_card_with_result(OWNER_CHAT, snapshot("done"))).text
