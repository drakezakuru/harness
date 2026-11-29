"""ServicePort без БД: повторы чата при лимите, сопоставление ошибок инструментов, команды и права браузера."""

import uuid
from types import SimpleNamespace

import pytest

from swarmdeck.agents import service_port as sp
from swarmdeck.agents.loop import RunStopped, ToolRefused, ToolUnknown
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.wire.errors import ErrorCode, SwarmError

RUN, TASK = uuid.UUID(int=1), uuid.UUID(int=2)


def port(chat_fn=None, *, tools=None, browser=None, capabilities=()):
    async def default(messages):
        return "ответ"

    return ServicePort(
        None, task_id=TASK, run_id=RUN, run_token="tok", owner_id=uuid.UUID(int=3), capabilities=tuple(capabilities),
        chat_fn=chat_fn or default, storage=None, producer_id=uuid.UUID(int=4), tools=tools, browser=browser,
    )


def err(code, **kw):
    return SwarmError(code, **kw)


@pytest.mark.parametrize("code", sorted(sp._STOP_CODES, key=str))
def test_stop_codes_become_run_stopped_and_others_stay_as_they_are(code):
    assert isinstance(ServicePort._stop_or(err(code)), RunStopped)
    other = err(ErrorCode.rate_limited)
    assert ServicePort._stop_or(other) is other


def test_not_found_is_not_a_run_stop():
    error = err(ErrorCode.not_found)
    assert ServicePort._stop_or(error) is error


def test_command_ids_are_deterministic_per_run_and_unique_per_call():
    first, second = port(), port()
    a1, a2 = first._command_id("fetch"), first._command_id("fetch")
    assert a1 != a2 and (second._command_id("fetch"), second._command_id("fetch")) == (a1, a2)  # повтор запуска даёт те же id
    assert port()._command_id("search") != port()._command_id("fetch")


async def test_a_successful_chat_does_not_touch_the_heartbeat():
    beats = []
    p = port()
    p.heartbeat = lambda: beats.append(1)
    assert await p.chat([{"role": "user", "content": "привет"}]) == "ответ"
    assert beats == []


async def rate_limited_port(failures, **kw):
    calls, sleeps, beats = [], [], []

    async def chat_fn(messages):
        calls.append(1)
        if len(calls) <= failures:
            raise err(ErrorCode.rate_limited, retry_after_ms=kw.get("retry_after_ms"))
        return "наконец"

    async def sleep(seconds):
        sleeps.append(seconds)

    async def heartbeat():
        beats.append(1)

    p = port(chat_fn)
    p._sleep, p.heartbeat = sleep, heartbeat
    return p, calls, sleeps, beats


async def test_a_rate_limit_waits_the_advised_time_keeps_the_lease_alive_and_retries():
    p, calls, sleeps, beats = await rate_limited_port(2, retry_after_ms=5000)
    assert await p.chat([]) == "наконец"
    assert len(calls) == 3 and sleeps == [5.0, 5.0] and len(beats) == 4  # до и после каждого ожидания


@pytest.mark.parametrize(("advised_ms", "expected"), [(None, 2.0), (500, 0.5), (999_000, sp.MAX_RETRY_WAIT)])
async def test_the_wait_defaults_to_two_seconds_and_is_capped(advised_ms, expected):
    p, _, sleeps, _ = await rate_limited_port(1, retry_after_ms=advised_ms)
    await p.chat([])
    assert sleeps == [expected]


async def test_after_the_retries_are_used_up_the_rate_limit_is_raised_not_swallowed():
    p, calls, sleeps, _ = await rate_limited_port(99, retry_after_ms=1000)
    with pytest.raises(SwarmError) as info:
        await p.chat([])
    assert info.value.code == ErrorCode.rate_limited and len(calls) == sp.CHAT_RETRIES + 1 and len(sleeps) == sp.CHAT_RETRIES


@pytest.mark.parametrize(("code", "expected"), [(ErrorCode.stale_run, RunStopped), (ErrorCode.dependency_unavailable, SwarmError)])
async def test_other_chat_failures_are_not_retried_and_a_stop_becomes_run_stopped(code, expected):
    calls = []

    async def chat_fn(messages):
        calls.append(1)
        raise err(code)

    with pytest.raises(expected):
        await port(chat_fn).chat([])
    assert calls == [1]  # платный повтор после неясного отказа недопустим


async def tool_result(**over):
    base = {"items": [], "artifact_ids": [], "limitations": [], "operation_id": None, "evidence_ids": []}
    return SimpleNamespace(**{**base, **over})


async def run_tool(awaitable):
    return await port()._tool(awaitable)


async def test_a_tool_result_with_text_keeps_the_text_the_url_and_the_evidence():
    result = await tool_result(items=[{"text": "содержимое", "url": "https://x.example/a"}], artifact_ids=["a1"], limitations=["усечено"], operation_id="op", evidence_ids=["e1"])
    observation = await run_tool(_value(result))
    assert (observation.text, observation.url, observation.artifact_ids, observation.limitations) == ("содержимое", "https://x.example/a", ("a1",), ("усечено",))
    assert (observation.operation_id, observation.evidence_ids) == ("op", ("e1",))


async def test_search_items_are_listed_as_lines_and_an_empty_result_says_so():
    result = await tool_result(items=[{"title": "Заголовок", "url": "https://a.example", "snippet": "кратко"}, {"url": "https://b.example"}])
    observation = await run_tool(_value(result))
    assert observation.text.split("\n") == ["- Заголовок https://a.example кратко", "-  https://b.example"]  # без заголовка остаётся двойной пробел and observation.url is None
    assert (await run_tool(_value(await tool_result()))).text == "нет результатов"


async def test_text_without_a_string_url_reports_no_final_url():
    assert (await run_tool(_value(await tool_result(items=[{"text": "т", "url": 5}])))).url is None


async def _value(value):
    return value


async def _raise(exc):
    raise exc


async def test_tool_errors_are_translated_for_the_model():
    with pytest.raises(ToolUnknown) as unknown:
        await run_tool(_raise(err(ErrorCode.operation_unknown, operation_id="op-9")))
    assert unknown.value.operation_id == "op-9"
    with pytest.raises(RunStopped):
        await run_tool(_raise(err(ErrorCode.stale_run)))
    for code in sp._REFUSED_CODES:
        with pytest.raises(ToolRefused) as refused:
            await run_tool(_raise(err(code)))
        assert refused.value.code == code.value
    with pytest.raises(ToolRefused) as generic:
        await run_tool(_raise(err(ErrorCode.dependency_unavailable)))
    assert generic.value.code == "dependency_unavailable" and "временно недоступен" in str(generic.value)


async def test_fetch_and_search_without_tools_are_refused_not_crashed():
    p = port()
    for call in (p.fetch("https://a.example", 100), p.search("запрос", None, 5)):
        with pytest.raises(ToolRefused) as info:
            await call
        assert info.value.code == "dependency_unavailable"


async def test_browser_actions_need_the_right_capability_and_a_connected_browser():
    with pytest.raises(ToolRefused) as no_cap:
        await port(browser=object())._browser_call("click", {}, read=False)
    assert no_cap.value.code == "forbidden" and "browser.act" in str(no_cap.value)
    with pytest.raises(ToolRefused) as no_read_cap:
        await port(browser=object(), capabilities=("browser.act",))._browser_call("extract", {}, read=True)
    assert "browser.read" in str(no_read_cap.value)
    with pytest.raises(ToolRefused) as none_connected:
        await port(capabilities=("browser.read",))._browser_call("extract", {}, read=True)
    assert none_connected.value.code == "dependency_unavailable"
