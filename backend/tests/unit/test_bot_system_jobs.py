"""Экран «Система» бота показывает итог фоновых задач; сбой чтения этого блока экран не ломает (без сети)."""

from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER


def run(status):
    return {"status": status, "detail": None, "due_at": "2026-10-09T04:30:00Z", "finished_at": None}


class Backend:
    def __init__(self, jobs):
        self._jobs = jobs

    async def system(self):
        return {"paused": False, "stop_barrier": None, "revision": "1"}

    async def jobs(self):
        if isinstance(self._jobs, Exception):
            raise self._jobs
        return self._jobs


def job(name, last, enabled=True):
    return {"job_key": name, "name": name, "subject": None, "enabled": enabled, "schedule": {}, "last_run": last}


async def screen(jobs):
    return (await BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend(jobs)).system_screen(OWNER_CHAT)).text


async def test_the_system_screen_lists_background_jobs_with_their_last_outcome():
    text = await screen([
        job("backup", run("succeeded")), job("retention", run("failed")), job("restore_test", None),
        job("key_expiry_reminder", run("succeeded"), enabled=False), job("source_sweep", run("failed")), job("source_sweep", run("succeeded")),
        job("source_sweep", run("claimed")), job("source_sweep", run("unknown")), job("source_sweep", run("failed"), enabled=False),
    ])
    assert "✅ Резервная копия: успешно" in text and "⚠ Очистка по сроку: сбой" in text and "⏳ Проверка восстановления: ещё не запускалась" in text
    assert "Напоминание" not in text and "Обходы, закончившиеся сбоем: 1" in text


async def test_a_failing_jobs_endpoint_does_not_break_the_screen():
    text = await screen(RuntimeError("x"))
    assert "Система работает." in text and "Фоновые задачи" not in text
