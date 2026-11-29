"""TelegramApi.download_text и BotRunner.run: границы скачивания, ответы 429, цикл опроса с отсрочкой — без сети."""

import asyncio
import json

import httpx
import pytest

from swarmdeck.bot.access import BotSettings
from swarmdeck.bot.app import BotApp
from swarmdeck.bot.transport import BotRunner, TelegramApi, TelegramError
from swarmdeck.testing.telegram import KEY, OWNER_CHAT, OWNER_USER, TOKEN


def api_with(handler):
    return TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def file_api(*, file_path="docs/a.txt", file_response=None, info=None):
    """getFile отдаёт путь, GET файла — `file_response`."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": info if info is not None else {"file_path": file_path}})
        return file_response(request) if callable(file_response) else file_response

    return api_with(handler)


async def code_of(awaitable):
    with pytest.raises(TelegramError) as info:
        await awaitable
    return info.value


async def test_a_text_file_is_decoded_as_utf8():
    api = file_api(file_response=httpx.Response(200, content="привет, мир".encode()))
    assert await api.download_text("f", max_bytes=100) == "привет, мир"


@pytest.mark.parametrize("info", [{}, {"file_path": ""}, {"file_path": "../etc/passwd"}, {"file_path": 5}, {"file_path": "a/../b"}])
async def test_a_missing_empty_or_traversing_file_path_is_a_bad_response(info):
    api = file_api(info=info, file_response=httpx.Response(200, content=b"x"))
    assert (await code_of(api.download_text("f", max_bytes=100))).code == "bad_response"


async def test_a_file_over_the_limit_is_refused_while_exactly_at_the_limit_is_read():
    api = file_api(file_response=httpx.Response(200, content=b"x" * 10))
    assert await api.download_text("f", max_bytes=10) == "x" * 10
    assert (await code_of(api.download_text("f", max_bytes=9))).code == "file_too_large"


async def test_non_utf8_content_is_not_text():
    api = file_api(file_response=httpx.Response(200, content=b"\xff\xfe\x00"))
    assert (await code_of(api.download_text("f", max_bytes=100))).code == "not_text"


async def test_error_statuses_are_reported_and_a_429_keeps_its_retry_after():
    assert (await code_of(file_api(file_response=httpx.Response(404)).download_text("f", max_bytes=10))).code == "http_404"
    limited = await code_of(file_api(file_response=httpx.Response(429, headers={"retry-after": "7"})).download_text("f", max_bytes=10))
    assert (limited.code, limited.retry_after) == ("rate_limited", 7.0)
    no_header = await code_of(file_api(file_response=httpx.Response(429)).download_text("f", max_bytes=10))
    assert (no_header.code, no_header.retry_after) == ("rate_limited", None)
    odd = await code_of(file_api(file_response=httpx.Response(429, headers={"retry-after": "soon"})).download_text("f", max_bytes=10))
    assert odd.retry_after is None


async def test_a_network_failure_while_downloading_is_a_network_error():
    def broken(request):
        raise httpx.ConnectError("нет сети")

    assert (await code_of(file_api(file_response=broken).download_text("f", max_bytes=10))).code == "network"


async def test_the_error_reply_of_get_file_carries_retry_after_from_parameters():
    def handler(request):
        return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 3}})

    error = await code_of(api_with(handler).download_text("f", max_bytes=10))
    assert (error.code, error.retry_after) == ("rate_limited", 3.0)


async def test_callback_answers_are_clipped_to_200_characters_and_empty_text_is_omitted():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    api = api_with(handler)
    await api.answer_callback("cb", "я" * 500)
    await api.answer_callback("cb")
    assert len(seen[0]["text"]) == 200 and "text" not in seen[1] and seen[1]["callback_query_id"] == "cb"


class Backend:
    async def jobs(self):
        return []

    async def system(self):
        return {"paused": False, "stop_barrier": None, "revision": "1"}


def runner(api, **kw):
    return BotRunner(api, BotApp(BotSettings(OWNER_USER, OWNER_CHAT), KEY, Backend()), **kw)


async def test_the_polling_loop_backs_off_doubling_up_to_the_cap_honours_retry_after_and_resets_after_success(monkeypatch):
    waits = []
    outcomes = [TelegramError("network"), TelegramError("network"), TelegramError("rate_limited", retry_after=9.0), 0]
    bot = runner(api_with(lambda r: httpx.Response(200, json={"ok": True, "result": []})), backoff_max=4.0)

    async def fake_poll(**kw):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        bot.stop()
        return outcome

    async def fake_wait_for(awaitable, limit):
        waits.append(limit)
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(bot, "poll_once", fake_poll)
    monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
    await bot.run()
    assert waits == [1.0, 2.0, 4.0]  # 1, 2, затем retry_after=9 ограничено потолком 4


async def test_stop_ends_the_loop_even_while_it_waits_between_failures():
    bot = runner(api_with(lambda r: httpx.Response(500, json={"ok": False})), backoff_max=60.0)
    task = asyncio.create_task(bot.run())
    await asyncio.sleep(0.05)
    bot.stop()
    await asyncio.wait_for(task, 2)
