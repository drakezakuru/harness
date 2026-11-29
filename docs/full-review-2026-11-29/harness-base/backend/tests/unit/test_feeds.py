"""Источники информации: канонизация адресов, угадывание платформы, разбор RSS/Atom, блокировки, URL Reddit (без БД и сети)."""

import pytest

from swarmdeck.gateway.safe_fetch import FetchResult
from swarmdeck.services import feed_readers as readers
from swarmdeck.services import feeds
from swarmdeck.wire.c19_feeds import FeedHealth, FeedPlatform
from swarmdeck.wire.errors import ErrorCode, SwarmError

P = FeedPlatform


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://t.me/Some_Channel", P.telegram), ("@chan", P.telegram), ("t.me/s/abcd", P.telegram),
        ("https://www.reddit.com/r/FreeGameFindings/", P.reddit), ("r/freegames", P.reddit),
        ("https://x.com/user", P.x), ("https://twitter.com/user", P.x), ("https://discord.gg/abc", P.discord),
        ("https://example.com/feed.xml", P.rss), ("https://example.com/blog/rss", P.rss), ("https://example.com/news", P.web),
        ("lolz:9", P.lolz), ("just text", P.other),
    ],
)
def test_platform_is_guessed_from_the_address(value, expected):
    assert feeds.guess_platform(value) is expected


def test_canonical_forms_are_stable_and_lowercase_where_the_platform_is_case_insensitive():
    assert feeds.canonical_handle(P.telegram, "https://t.me/s/Some_Channel") == "@some_channel"
    assert feeds.canonical_handle(P.telegram, "@Some_Channel") == "@some_channel"
    assert feeds.canonical_handle(P.reddit, "https://old.reddit.com/r/FreeGameFindings/new") == "r/freegamefindings"
    assert feeds.canonical_handle(P.x, "https://twitter.com/Bob") == "@bob"
    assert feeds.canonical_handle(P.discord, "https://discord.com/invite/AbC-1") == "https://discord.gg/AbC-1"
    assert feeds.canonical_handle(P.rss, "HTTPS://Example.COM:443/a?utm_source=x&b=1#frag") == "https://example.com/a?b=1"
    assert feeds.canonical_handle(P.rss, "http://example.com:80/a") == "http://example.com/a"


@pytest.mark.parametrize(
    ("platform", "value"),
    [
        (P.rss, "https://user:pw@example.com/feed"), (P.rss, "https://example.com/feed?token=abc"), (P.web, "https://example.com/?api_key=1"),
        (P.rss, "ftp://example.com/feed"), (P.rss, "https://127.0.0.1/feed"), (P.rss, "https://10.0.0.1/feed"), (P.web, "https://example.com:22/"),
        (P.telegram, "ab"), (P.telegram, "https://example.com/abcd"), (P.reddit, "r/!"), (P.x, "@bad-name"), (P.discord, "https://example.com/x"),
        (P.lolz, "lolz:abc"), (P.rss, ""),
    ],
)
def test_bad_or_secret_bearing_addresses_are_rejected(platform, value):
    with pytest.raises(SwarmError) as caught:
        feeds.canonical_handle(platform, value)
    assert caught.value.code is ErrorCode.validation_error


def test_lolz_allows_any_numeric_section():
    # канон 2026-10-15: группа C снята целиком (включая C16) — любой раздел форума штатный
    assert feeds.canonical_handle(P.lolz, "lolz:9") == "lolz:9"
    assert feeds.canonical_handle(P.lolz, "lolz:21") == "lolz:21"
    assert feeds.canonical_handle(P.lolz, "https://lolz.live/forums/897/") == "lolz:897"


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Free &lt;b&gt;credits&lt;/b&gt;</title><link>https://e.com/1</link><guid>g1</guid>
<description>&lt;p&gt;Get $5&lt;/p&gt;</description><pubDate>Tue, 13 Oct 2026 10:00:00 GMT</pubDate></item>
<item><title>No guid</title><link>https://e.com/2</link></item></channel></rss>"""
ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>t</title>
<entry><title>Post</title><id>tag:1</id><link rel="alternate" href="https://e.com/p"/><updated>2026-10-13T10:00:00Z</updated>
<content type="html">&lt;p&gt;Body text&lt;/p&gt;</content></entry></feed>"""


def test_rss_and_atom_are_parsed():
    items = readers.parse_feed(RSS)
    assert [i.external_id for i in items] == ["g1", "https://e.com/2"]
    assert items[0].title == "Free credits" and "Get $5" in items[0].text and items[0].published_at.year == 2026
    atom = readers.parse_feed(ATOM)
    assert atom[0].external_id == "tag:1" and atom[0].url == "https://e.com/p" and "Body text" in atom[0].text
    assert atom[0].published_at is not None


@pytest.mark.parametrize(
    "body",
    [
        b'<?xml version="1.0"?><!DOCTYPE rss [<!ENTITY x "y">]><rss version="2.0"><channel/></rss>',
        b"<!doctype rss><rss/>", b"<rss><!ENTITY a 'b'></rss>", b"not xml", b"<html><body/></html>",
        b"<rss>" + b"a" * (readers.MAX_XML_BYTES + 1) + b"</rss>",
    ],
)
def test_dangerous_or_oversized_documents_are_refused(body):
    with pytest.raises(readers.FeedParseError):
        readers.parse_feed(body)


def test_secrets_in_entries_are_scrubbed():
    body = b"<rss><channel><item><title>k</title><description>key sk-" b"proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD</description></item></channel></rss>"
    assert "sk-" + "proj-abcdefghijklmnopqrstuvwxyz0123456789ABCD" not in readers.parse_feed(body)[0].text


def result(status=200, body=b"", ctype="text/html"):
    return FetchResult(url="https://e.com/", status=status, content_type=ctype, body=body, redirects=(), limitations=())


def test_reddit_rss_url_is_built_from_the_handle():
    assert readers.reddit_rss_url("r/FreeGameFindings") == "https://www.reddit.com/r/FreeGameFindings/new/.rss"
    with pytest.raises(readers.FeedParseError):
        readers.reddit_rss_url("r/a/../b")


@pytest.mark.parametrize("status", [401, 403, 429])
def test_blocking_statuses_mark_the_feed_blocked_without_any_bypass(status):
    assert readers.read_web_page("https://e.com/", result(status)).health is FeedHealth.blocked
    assert readers.read_rss_result(result(status)).health is FeedHealth.blocked


def test_captcha_and_login_pages_are_blocked_but_real_pages_are_read():
    captcha = b"<html><title>Just a moment...</title><body>Verify you are human</body></html>"
    assert readers.read_web_page("https://e.com/", result(body=captcha)).health is FeedHealth.blocked
    page = b"<html><title>News</title><body><p>" + b"Real article text. " * 300 + b"</p></body></html>"
    out = readers.read_web_page("https://e.com/", result(body=page))
    assert out.health is FeedHealth.ok and out.entries[0].title == "News"


async def test_reader_dispatch_uses_user_agent_and_rate_limit_and_reports_hints():
    seen = []

    async def fetch(url, headers):
        seen.append((url, dict(headers)))
        return result(body=RSS, ctype="application/rss+xml")

    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    clock = iter([0.0, 1.0, 1.0, 1.0]).__next__
    throttle = readers.HostThrottle(clock=clock, sleep=sleep)
    first = await readers.read_feed("reddit", "r/test", fetch=fetch, throttle=throttle)
    await readers.read_feed("reddit", "r/test", fetch=fetch, throttle=throttle)
    assert first.health is FeedHealth.ok and seen[0][0] == "https://www.reddit.com/r/test/new/.rss"
    assert seen[0][1]["User-Agent"] == readers.USER_AGENT and waits == [9.0]
    for platform in ("x", "discord"):
        out = await readers.read_feed(platform, "@x", fetch=fetch)
        assert out.health is FeedHealth.session_missing and out.detail
    assert len(seen) == 2
    out = await readers.read_feed("telegram", "@x", fetch=fetch)
    assert out.detail == "собирается штатным ридером" and len(seen) == 2


def test_second_pass_sends_validators_and_a_304_means_nothing_changed():
    import asyncio

    from swarmdeck.gateway.safe_fetch import FetchResult
    from swarmdeck.services import feed_readers as fr

    fr._VALIDATORS.clear()
    sent = []
    rss = b'<rss version="2.0"><channel><item><title>A</title><link>https://e.com/a</link><guid>a</guid></item></channel></rss>'

    async def fetch(url, headers):
        sent.append(dict(headers))
        if "If-None-Match" in headers:
            return FetchResult(url=url, status=304, content_type=None, body=b"", redirects=(), limitations=())
        return FetchResult(url=url, status=200, content_type="application/rss+xml", body=rss, redirects=(), limitations=(),
                           etag='"v1"', last_modified="Wed, 14 Oct 2026 10:00:00 GMT")

    first = asyncio.run(fr.read_feed("rss", "https://e.com/feed.xml", fetch=fetch))
    second = asyncio.run(fr.read_feed("rss", "https://e.com/feed.xml", fetch=fetch))
    assert first.entries and "If-None-Match" not in sent[0]
    assert sent[1]["If-None-Match"] == '"v1"' and sent[1]["If-Modified-Since"].startswith("Wed")
    assert second.health.value == "ok" and second.entries == [] and "не изменилось" in second.detail
