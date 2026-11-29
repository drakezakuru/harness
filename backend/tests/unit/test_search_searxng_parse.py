import httpx
import pytest

from swarmdeck.gateway.search_searxng import MAX_RESPONSE_BYTES, SearxngSearch, _safe


def provider(handler, **kw):
    return SearxngSearch("http://127.0.0.1:8888/", client=httpx.AsyncClient(transport=httpx.MockTransport(handler), **kw))


def test_safe_accepts_plain_http_urls_with_query_fragment_and_uppercase_scheme():
    assert _safe("http://example.com")
    assert _safe("https://example.com/path?q=1#frag")
    assert _safe("HTTP://EXAMPLE.COM/")  # urlsplit приводит схему к нижнему регистру


def test_safe_rejects_credentials_non_http_schemes_and_broken_urls():
    assert not _safe("https://user@example.com/")
    assert not _safe("https://:pw@example.com/")
    assert not _safe("https://user:pw@example.com/")
    assert not _safe("javascript:alert(1)")
    assert not _safe("ftp://example.com/")
    assert not _safe("mailto:a@example.com")
    assert not _safe("//example.com/path")  # без схемы
    assert not _safe("http:///path-only")  # без хоста
    assert not _safe("")
    assert not _safe("http://[::1")  # urlsplit бросает ValueError — ветка except


async def test_base_url_is_normalized_and_path_prefix_is_kept():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": []})

    await SearxngSearch("http://127.0.0.1:8888", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))).search(
        "q", language=None, limit=1)
    await SearxngSearch("http://127.0.0.1:8888/prefix/", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))).search(
        "q", language=None, limit=1)
    assert [r.url.path for r in seen] == ["/search", "/prefix/search"]


def test_base_url_without_http_scheme_is_rejected():
    for bad in ("", "example.com", "ftp://example.com", "//example.com"):
        with pytest.raises(ValueError):
            SearxngSearch(bad)


async def test_empty_language_is_omitted_and_json_headers_are_sent():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"results": []})

    await provider(handler).search("q", language="", limit=1)
    await provider(handler).search("q", language=None, limit=1)
    for request in seen:
        assert "language" not in dict(request.url.params)
        assert request.headers["accept"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"


async def test_missing_or_non_list_results_yield_no_items():
    for payload in ({}, {"results": None}, {"results": {"a": 1}}, {"results": "oops"}, {"results": []}):
        assert await provider(lambda r, p=payload: httpx.Response(200, json=p)).search("q", language=None, limit=5) == []


async def test_entries_with_wrong_types_or_missing_fields_are_skipped():
    def handler(request):
        return httpx.Response(200, json={"results": [
            "мусор", None, 42, [],
            {"url": "https://ok.example/"},  # нет title
            {"title": "no url"},
            {"title": None, "url": "https://ok.example/"},
            {"title": "ok", "url": 123},
            {"title": "Good", "url": "https://ok.example/"},
        ]})

    items = await provider(handler).search("q", language=None, limit=5)
    assert [(i.title, i.url, i.snippet) for i in items] == [("Good", "https://ok.example/", "")]


async def test_title_url_and_snippet_are_truncated_and_non_string_snippet_becomes_empty():
    long_url = "https://ex.example/" + "a" * 3000
    entry = {"title": "t" * 400, "url": long_url, "content": "s" * 1500}
    items = await provider(lambda r: httpx.Response(200, json={"results": [entry]})).search("q", language=None, limit=5)
    (item,) = items
    assert item.title == "t" * 300 and item.url == long_url[:2048] and item.snippet == "s" * 1000

    entry["content"] = 12345
    items = await provider(lambda r: httpx.Response(200, json={"results": [entry]})).search("q", language=None, limit=5)
    assert items[0].snippet == ""


async def test_fewer_results_than_limit_returns_all_of_them():
    payload = {"results": [{"title": f"t{i}", "url": f"https://s{i}.example/"} for i in range(2)]}
    assert len(await provider(lambda r: httpx.Response(200, json=payload)).search("q", language=None, limit=10)) == 2


async def test_a_body_of_exactly_max_response_bytes_is_accepted():
    body = b'{"results": []}' + b" " * (MAX_RESPONSE_BYTES - len(b'{"results": []}'))
    assert len(body) == MAX_RESPONSE_BYTES  # предел срабатывает только строго больше
    assert await provider(lambda r: httpx.Response(200, content=body)).search("q", language=None, limit=5) == []


async def test_a_json_body_split_across_chunks_is_reassembled():
    class Pieces(httpx.AsyncByteStream):
        async def __aiter__(self):
            for part in (b'{"res', b'ults": [{"title": "A", "url": "https://a.example/"', b', "content": "x"}]}'):
                yield part

    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Pieces())))
    items = await SearxngSearch("http://127.0.0.1:8888", client=client).search("q", language=None, limit=5)
    assert [(i.title, i.url, i.snippet) for i in items] == [("A", "https://a.example/", "x")]


async def test_a_redirect_is_an_error_because_redirects_are_not_followed():
    response = httpx.Response(302, headers={"Location": "http://other.example/search"})
    with pytest.raises(RuntimeError, match="search_status_302"):
        await provider(lambda r: response).search("q", language=None, limit=3)


async def test_aclose_closes_the_client():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"results": []})))
    await SearxngSearch("http://127.0.0.1:8888", client=client).aclose()
    assert client.is_closed

    own = SearxngSearch("http://127.0.0.1:9")  # клиент создаётся внутри, сеть не нужна
    await own.aclose()
