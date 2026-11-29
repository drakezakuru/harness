"""Безопасный fetch: подставные DNS и транспорт, настоящих обращений к сети нет (→ B38, регрессия К1)."""

import asyncio
import gzip
import socket

import httpx
import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.gateway.safe_fetch import FetchAborted, FetchPolicy, safe_fetch

PUBLIC = "93.184.216.34"


class FakeResolver:
    """Ответы по очереди (для имитации смены DNS); последний ответ повторяется; Exception — ошибка DNS."""

    def __init__(self, table):
        self.table = {host: list(answers) for host, answers in table.items()}
        self.calls: list[str] = []

    async def resolve(self, host):
        self.calls.append(host)
        answers = self.table[host]
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return list(answer)


class Scripted(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.handler, self.requests = handler, []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return await self.handler(request)


class Chunks(httpx.AsyncByteStream):
    """Потоковое тело, как у настоящего транспорта (content= у httpx считается уже прочитанным)."""

    def __init__(self, data: bytes, size: int = 65536):
        self.data, self.size = data, size

    async def __aiter__(self):
        for i in range(0, len(self.data), self.size):
            yield self.data[i : i + self.size]

    async def aclose(self):
        pass


def ok(body=b"<html>ok</html>", **headers):
    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/html", **headers}, stream=Chunks(body))

    return handler


def redirect(location, status=302):
    async def handler(_request):
        return httpx.Response(status, headers={"location": location})

    return handler


def routes(table):
    """host-заголовок + путь → готовый ответ."""

    async def handler(request):
        return await table[(request.headers["host"], request.url.path)](request)

    return handler


async def fetch(url, resolver, handler, **kw):
    transport = Scripted(handler)
    result = await safe_fetch(url, resolver=resolver, transport=transport, **kw)
    return result, transport


async def test_connection_is_pinned_to_the_validated_ip_with_original_host_and_sni():
    resolver = FakeResolver({"example.com": [[PUBLIC]]})
    result, transport = await fetch("https://example.com/page?x=1", resolver, ok())
    request = transport.requests[0]
    assert request.url.host == PUBLIC and request.url.scheme == "https" and request.url.query == b"x=1"
    assert request.headers["host"] == "example.com" and request.extensions["sni_hostname"] == "example.com"
    assert resolver.calls == ["example.com"]  # второго неконтролируемого resolve нет
    assert (result.status, result.body, result.limitations) == (200, b"<html>ok</html>", ())
    assert result.url == "https://example.com/page?…"


async def test_http_has_no_sni_and_non_default_port_goes_into_host_header():
    resolver = FakeResolver({"example.com": [[PUBLIC]]})
    _, transport = await fetch(
        "http://example.com:8080/", resolver, ok(), policy=FetchPolicy(allowed_ports=(80, 8080))
    )
    request = transport.requests[0]
    assert request.headers["host"] == "example.com:8080" and "sni_hostname" not in request.extensions


async def test_ipv6_literal_is_pinned_in_brackets():
    _, transport = await fetch("https://[2606:4700:4700::1111]/", FakeResolver({}), ok())
    assert transport.requests[0].url.host == "2606:4700:4700::1111"
    assert transport.requests[0].headers["host"] == "[2606:4700:4700::1111]"


async def test_callers_host_header_cannot_override_the_pinned_one():
    resolver = FakeResolver({"example.com": [[PUBLIC]]})
    _, transport = await fetch("https://example.com/", resolver, ok(), headers={"Host": "evil.example"})
    assert transport.requests[0].headers["host"] == "example.com"


@pytest.mark.parametrize(
    "url, addresses",
    [
        ("http://localhost/", ["127.0.0.1"]),
        ("http://metadata.internal/", ["169.254.169.254"]),
        ("http://mixed.example/", [PUBLIC, "10.0.0.1"]),
        ("http://mixed6.example/", [PUBLIC, "::1"]),
        ("http://mapped.example/", ["::ffff:127.0.0.1"]),
        ("http://nat64.example/", ["64:ff9b::7f00:1"]),
        ("http://empty.example/", []),
        ("http://garbage.example/", ["not-an-address"]),
    ],
)
async def test_any_forbidden_or_uncertain_resolution_denies_before_any_request(url, addresses):
    host = url.split("//")[1].rstrip("/")
    resolver = FakeResolver({host: [addresses]})
    transport = Scripted(ok())
    with pytest.raises(GuardViolation) as caught:
        await safe_fetch(url, resolver=resolver, transport=transport)
    assert caught.value.rule == "B38" and transport.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/", "http://[::1]/", "http://0.0.0.0/", "http://[::ffff:127.0.0.1]/",
        "http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/",
        "http://user:pw@example.com/", "http://2130706433/", "http://0x7f.0.0.1/", "http://127.1/",
        "file:///etc/passwd", "gopher://example.com/", "http://example.com:22/",
    ],
)
async def test_literal_and_malformed_targets_are_denied_without_dns_or_requests(url):
    resolver, transport = FakeResolver({"example.com": [[PUBLIC]]}), Scripted(ok())
    with pytest.raises(GuardViolation):
        await safe_fetch(url, resolver=resolver, transport=transport)
    assert resolver.calls == [] and transport.requests == []


async def test_dns_errors_are_a_denial_not_a_fallback():
    resolver = FakeResolver({"down.example": [socket.gaierror("нет имени")]})
    with pytest.raises(GuardViolation):
        await safe_fetch("http://down.example/", resolver=resolver, transport=Scripted(ok()))


async def test_redirect_to_private_address_is_denied_at_the_second_hop():
    resolver = FakeResolver({"a.example": [[PUBLIC]], "internal.example": [["10.0.0.5"]]})
    transport = Scripted(redirect("http://internal.example/admin"))
    with pytest.raises(GuardViolation):
        await safe_fetch("http://a.example/", resolver=resolver, transport=transport)
    assert len(transport.requests) == 1  # к внутреннему адресу запрос не ушёл


async def test_rebinding_between_hops_is_caught_because_every_hop_resolves_afresh():
    resolver = FakeResolver({"a.example": [[PUBLIC], ["127.0.0.1"]]})
    transport = Scripted(redirect("http://a.example/again"))
    with pytest.raises(GuardViolation):
        await safe_fetch("http://a.example/", resolver=resolver, transport=transport)
    assert resolver.calls == ["a.example", "a.example"] and len(transport.requests) == 1


async def test_redirects_are_followed_manually_and_credentials_leave_with_the_origin():
    resolver = FakeResolver({"a.example": [[PUBLIC]], "b.example": [["8.8.8.8"]]})
    handler = routes(
        {
            ("a.example", "/start"): redirect("/next"),
            ("a.example", "/next"): redirect("https://b.example/final"),
            ("b.example", "/final"): ok(b"done"),
        }
    )
    result, transport = await fetch(
        "https://a.example/start", resolver, handler,
        headers={"Authorization": "Bearer x", "Cookie": "s=1", "X-Trace": "t"},
    )
    first, second, third = transport.requests
    assert first.headers["authorization"] == second.headers["authorization"] == "Bearer x"
    assert "authorization" not in third.headers and "cookie" not in third.headers
    assert third.headers["x-trace"] == "t" and third.url.host == "8.8.8.8"
    assert result.body == b"done" and result.redirects == ("https://a.example/start", "https://a.example/next")
    assert result.url == "https://b.example/final"


async def test_redirect_loop_and_too_many_redirects_abort():
    loop_resolver = FakeResolver({"a.example": [[PUBLIC]]})
    loop = routes({("a.example", "/a"): redirect("/b"), ("a.example", "/b"): redirect("/a")})
    with pytest.raises(FetchAborted) as caught:
        await safe_fetch("http://a.example/a", resolver=loop_resolver, transport=Scripted(loop))
    assert caught.value.reason == "redirect_loop"

    async def chain(request):
        n = int(request.url.path.removeprefix("/hop") or 0)
        return await redirect(f"/hop{n + 1}")(request)

    with pytest.raises(FetchAborted) as caught:
        await safe_fetch(
            "http://a.example/hop0", resolver=loop_resolver, transport=Scripted(chain),
            policy=FetchPolicy(max_redirects=3),
        )
    assert caught.value.reason == "too_many_redirects"


async def test_non_http_redirect_target_is_denied():
    resolver = FakeResolver({"a.example": [[PUBLIC]]})
    with pytest.raises(GuardViolation):
        await safe_fetch("http://a.example/", resolver=resolver, transport=Scripted(redirect("file:///etc/passwd")))


class Endless(httpx.AsyncByteStream):
    async def __aiter__(self):
        while True:
            yield b"a" * 65536

    async def aclose(self):
        pass


async def test_endless_body_is_cut_at_the_raw_limit_with_a_mark():
    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=Endless())

    result, _ = await fetch(
        "http://a.example/", FakeResolver({"a.example": [[PUBLIC]]}), handler,
        policy=FetchPolicy(max_raw_bytes=100_000),
    )
    assert len(result.body) == 100_000 and result.limitations == ("truncated_raw",)


async def test_gzip_bomb_is_cut_at_the_decompressed_limit_while_raw_stays_small():
    bomb = gzip.compress(b"\0" * (20 * 1024 * 1024))
    assert len(bomb) < 100_000
    result, _ = await fetch(
        "http://a.example/", FakeResolver({"a.example": [[PUBLIC]]}),
        ok(bomb, **{"content-encoding": "gzip"}),
        policy=FetchPolicy(max_decompressed_bytes=1024 * 1024),
    )
    assert len(result.body) == 1024 * 1024 and result.limitations == ("truncated_decompressed",)


async def test_gzip_body_is_decoded_and_unknown_or_broken_encodings_are_limited():
    resolver = FakeResolver({"a.example": [[PUBLIC]]})
    good, _ = await fetch("http://a.example/", resolver, ok(gzip.compress(b"hello"), **{"content-encoding": "gzip"}))
    assert good.body == b"hello" and good.limitations == ()
    brotli, _ = await fetch("http://a.example/", resolver, ok(b"x", **{"content-encoding": "br"}))
    assert brotli.body == b"" and brotli.limitations == ("unsupported_encoding",)
    broken, _ = await fetch("http://a.example/", resolver, ok(b"not gzip at all", **{"content-encoding": "gzip"}))
    assert broken.limitations == ("decode_error",)


async def test_unlisted_content_type_returns_no_body():
    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"\x89PNG")

    result, _ = await fetch("http://a.example/", FakeResolver({"a.example": [[PUBLIC]]}), handler)
    assert result.body == b"" and result.limitations == ("content_type_not_allowed",) and result.status == 200


async def test_http_errors_are_results_not_exceptions():
    async def handler(_request):
        return httpx.Response(404, headers={"content-type": "text/plain"}, stream=Chunks("нет".encode()))

    result, _ = await fetch("http://a.example/", FakeResolver({"a.example": [[PUBLIC]]}), handler)
    assert result.status == 404 and result.body == "нет".encode()


async def test_slow_response_hits_the_overall_deadline():
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(5)
            yield b"late"

        async def aclose(self):
            pass

    async def handler(_request):
        return httpx.Response(200, headers={"content-type": "text/plain"}, stream=Slow())

    with pytest.raises(TimeoutError):
        await fetch(
            "http://a.example/", FakeResolver({"a.example": [[PUBLIC]]}), handler,
            policy=FetchPolicy(deadline_seconds=0.3),
        )
