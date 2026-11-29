import asyncio

import httpx
import pytest

from swarmdeck.gateway.search_searxng import MAX_RESPONSE_BYTES, SearxngSearch


def provider(handler, **kw):
    return SearxngSearch("http://127.0.0.1:8888/", client=httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))


async def test_results_become_links_for_fetch_and_unsafe_ones_are_dropped():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": [
            {"title": "Acme free credits", "url": "https://acme.example/free", "content": "80 USD"},
            {"title": "creds", "url": "https://user:pw@evil.example/x", "content": ""},
            {"title": "js", "url": "javascript:alert(1)", "content": ""},
            {"title": "ftp", "url": "ftp://x.example/", "content": ""},
            {"title": 5, "url": "https://x.example"}, "мусор",
            {"title": "Second", "url": "http://second.example/", "content": None},
        ]})

    items = await provider(handler).search("free llm credits", language="ru", limit=5)
    assert [i.url for i in items] == ["https://acme.example/free", "http://second.example/"] and items[1].snippet == ""
    assert seen[0].url.path == "/search" and dict(seen[0].url.params) == {"q": "free llm credits", "format": "json", "language": "ru"}


async def test_the_limit_is_honoured_and_failures_are_closed_codes():
    many = {"results": [{"title": f"t{i}", "url": f"https://s{i}.example/"} for i in range(30)]}
    assert len(await provider(lambda r: httpx.Response(200, json=many)).search("q", language=None, limit=3)) == 3
    for response, code in ((httpx.Response(503), "search_status_503"), (httpx.Response(200, content=b"<html>"), "search_bad_json"),
                           (httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 10)), "search_response_too_large")):
        with pytest.raises(RuntimeError, match=code):
            await provider(lambda r, resp=response: resp).search("q", language=None, limit=3)


def test_the_address_must_be_http():
    with pytest.raises(ValueError):
        SearxngSearch("file:///etc/passwd")


async def test_a_response_that_trickles_in_is_cut_off_by_the_overall_deadline():
    class Trickle(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"results": ['
            await asyncio.sleep(30)  # каждое чтение «успевает» по таймауту httpx, но весь ответ не заканчивается
            yield b"]}"

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Trickle())))
    started = asyncio.get_running_loop().time()
    with pytest.raises(RuntimeError, match="search_timeout"):
        await SearxngSearch("https://search.example", client=client, deadline=0.2).search("q", language=None, limit=3)
    assert asyncio.get_running_loop().time() - started < 5
