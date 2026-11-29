"""Читатели источников информации: только чтение публичных страниц и лент (→ п. B38, C10, C11).

Сеть — через `safe_fetch` (SSRF-граница). Обход лимитов, капчи, входа и платной стены не делается: такой ответ — `blocked`.
XML разбирается стандартным `xml.etree` с предварительным отказом от DOCTYPE/ENTITY и потолком размера (stdlib_guard).
Тексты записей проходят редактор секретов до записи (→ п. B2, B6)."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import redact_text
from swarmdeck.gateway.safe_fetch import (
    FetchAborted,
    FetchPolicy,
    FetchResult,
    Resolver,
    safe_fetch,
)
from swarmdeck.services.page_text import html_to_text
from swarmdeck.wire.c19_feeds import FeedHealth, FeedPlatform

USER_AGENT = "swarmdeck-feeds/1.0 (read-only reader; owner's personal use)"
MAX_XML_BYTES = 2 * 1024 * 1024
MAX_ITEMS_PER_RUN = 50
MAX_TITLE = 300
MAX_TEXT = 4000
HOST_INTERVAL = 3.0
HOST_INTERVALS = {"www.reddit.com": 10.0, "reddit.com": 10.0}
REDDIT_NAME = re.compile(r"[A-Za-z0-9_]{2,21}")
_DOCTYPE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_TITLE = re.compile(r"(?is)<title[^>]*>(.*?)</title>")
_BLOCK_MARKERS = (
    "just a moment", "verify you are human", "captcha", "are you a robot", "access denied", "enable javascript and cookies",
    "subscribe to continue", "subscribe to read", "paywall", "log in to continue", "sign in to continue", "войдите", "подтвердите, что вы не робот",
)
_BLOCK_STATUS = {401: "нужен вход", 402: "платная стена", 403: "доступ закрыт", 429: "лимит запросов площадки", 451: "закрыто по закону"}
MAX_BLOCK_TEXT = 3000

Fetcher = Callable[[str, Mapping[str, str]], Awaitable[FetchResult]]
HINTS = {
    FeedPlatform.x: "Для X нужен API-ключ (появится в следующей фазе): читать пока нечем.",
    FeedPlatform.discord: "Discord пока только в реестре: сбор потребует бота владельца, позже.",
}


class FeedParseError(Exception):
    """Лента не разобрана или нарушает границу (DOCTYPE, размер)."""


@dataclass(frozen=True)
class FeedEntry:
    external_id: str
    url: str | None
    title: str
    text: str
    published_at: datetime | None = None


@dataclass(frozen=True)
class ReadOutcome:
    health: FeedHealth
    detail: str | None = None
    entries: list[FeedEntry] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None


_VALIDATORS: dict[str, tuple[str | None, str | None]] = {}  # url → (ETag, Last-Modified): в памяти процесса, после рестарта читаем целиком
_VALIDATORS_MAX = 500


def _remember(url: str, etag: str | None, last_modified: str | None) -> None:
    if len(_VALIDATORS) >= _VALIDATORS_MAX and url not in _VALIDATORS:
        _VALIDATORS.pop(next(iter(_VALIDATORS)))
    _VALIDATORS[url] = (etag, last_modified)


class HostThrottle:
    """Минимальный интервал между запросами к одному хосту (в пределах процесса)."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._clock, self._sleep = clock, sleep
        self._next: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, host: str) -> None:
        async with self._lock:
            now = self._clock()
            ready = self._next.get(host, 0.0)
            if ready > now:
                await self._sleep(ready - now)
                now = ready
            self._next[host] = now + HOST_INTERVALS.get(host, HOST_INTERVAL)


def reddit_rss_url(handle: str) -> str:
    """`r/<имя>` → адрес RSS-ленты новых записей сабреддита."""
    name = handle.removeprefix("r/")
    if REDDIT_NAME.fullmatch(name) is None:
        raise FeedParseError("имя сабреддита")
    return f"https://www.reddit.com/r/{name}/new/.rss"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(node: ET.Element, *names: str) -> str:
    for child in node:
        if _local(child.tag) in names and (child.text or "").strip():
            return child.text.strip()
    return ""


def _when(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _link(node: ET.Element) -> str | None:
    for child in node:
        if _local(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        if href and child.attrib.get("rel", "alternate") == "alternate":
            return href.strip()
        if child.text and child.text.strip():
            return child.text.strip()
    return None


def _clean(value: str, limit: int) -> str:
    return redact_text(value)[0][:limit]


def parse_feed(body: bytes) -> list[FeedEntry]:
    """RSS 2.0 и Atom. DOCTYPE/ENTITY и слишком большой документ — отказ."""
    if len(body) > MAX_XML_BYTES:
        raise FeedParseError("лента слишком большая")
    if _DOCTYPE.search(body):
        raise FeedParseError("DOCTYPE и ENTITY в ленте запрещены")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise FeedParseError("лента не разобрана") from exc
    kind = _local(root.tag)
    if kind not in {"rss", "feed", "rdf"}:
        raise FeedParseError("это не RSS и не Atom")
    entries: list[FeedEntry] = []
    for node in root.iter():
        if _local(node.tag) not in {"item", "entry"}:
            continue
        link = _link(node)
        title = _clean(html_to_text(_child_text(node, "title")), MAX_TITLE)
        raw_body = _child_text(node, "encoded", "content", "description", "summary")
        text = _clean(html_to_text(raw_body, base_url=link) if raw_body else "", MAX_TEXT)
        ident = _child_text(node, "guid", "id") or link or hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()
        if not title and not text:
            continue
        published = _when(_child_text(node, "pubdate", "published", "updated", "date"))
        entries.append(FeedEntry(ident[:512], link, title, text, published))
        if len(entries) >= MAX_ITEMS_PER_RUN:
            break
    return entries


def looks_blocked(text: str) -> bool:
    lowered = text.lower()
    return len(text) < MAX_BLOCK_TEXT and any(marker in lowered for marker in _BLOCK_MARKERS)


def read_web_page(url: str, result: FetchResult) -> ReadOutcome:
    if result.status in _BLOCK_STATUS:
        return ReadOutcome(FeedHealth.blocked, f"{_BLOCK_STATUS[result.status]} (ответ {result.status}); обход не делается")
    if result.status != 200:
        return ReadOutcome(FeedHealth.error, f"ответ {result.status}")
    html = result.body.decode("utf-8", errors="replace")
    text = html_to_text(html, base_url=url)
    if looks_blocked(text):
        return ReadOutcome(FeedHealth.blocked, "страница просит вход, капчу или оплату; обход не делается")
    found = _TITLE.search(html)
    title = _clean(html_to_text(found.group(1)) if found else url, MAX_TITLE) or url
    digest = hashlib.sha256(text.encode()).hexdigest()
    return ReadOutcome(FeedHealth.ok, None, [FeedEntry(digest, url, title, _clean(text, MAX_TEXT), None)])


def read_rss_result(result: FetchResult) -> ReadOutcome:
    if result.status in _BLOCK_STATUS:
        return ReadOutcome(FeedHealth.blocked, f"{_BLOCK_STATUS[result.status]} (ответ {result.status}); обход не делается")
    if result.status != 200:
        return ReadOutcome(FeedHealth.error, f"ответ {result.status}")
    try:
        return ReadOutcome(FeedHealth.ok, None, parse_feed(result.body))
    except FeedParseError as exc:
        return ReadOutcome(FeedHealth.error, str(exc))


def make_fetcher(resolver: Resolver, *, transport=None, policy: FetchPolicy | None = None) -> Fetcher:
    async def fetch(url: str, headers: Mapping[str, str]) -> FetchResult:
        return await safe_fetch(url, resolver=resolver, policy=policy, transport=transport, headers=headers)

    return fetch


async def read_feed(
    platform: str,
    handle: str,
    *,
    fetch: Fetcher,
    throttle: HostThrottle | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
) -> ReadOutcome:
    """Один проход по источнику. Платформы без читателя возвращают подсказку, сети не трогают."""
    kind = FeedPlatform(platform)
    if kind in HINTS:
        return ReadOutcome(FeedHealth.session_missing, HINTS[kind])
    if kind in {FeedPlatform.telegram, FeedPlatform.lolz}:
        return ReadOutcome(FeedHealth.unknown, "собирается штатным ридером")
    if kind is FeedPlatform.other and not handle.startswith("http"):
        return ReadOutcome(FeedHealth.unknown, "для этого источника нет читателя")
    try:
        url = reddit_rss_url(handle) if kind is FeedPlatform.reddit else handle
    except FeedParseError as exc:
        return ReadOutcome(FeedHealth.error, str(exc))
    if throttle is not None:
        await throttle.wait((urlsplit(url).hostname or "").lower())
    accept = "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"
    request_headers = {"User-Agent": USER_AGENT, "Accept": accept if kind is not FeedPlatform.web else "text/html, */*;q=0.5"}
    known = (etag, last_modified) if (etag or last_modified) else _VALIDATORS.get(url)
    if known is not None:  # источник не менялся — сервер ответит 304 без тела
        request_headers.update({k: v for k, v in (("If-None-Match", known[0]), ("If-Modified-Since", known[1])) if v})
    try:
        result = await fetch(url, request_headers)
    except GuardViolation:
        return ReadOutcome(FeedHealth.error, "адрес не разрешён границей сети")
    except (FetchAborted, TimeoutError, OSError):
        return ReadOutcome(FeedHealth.error, "источник не ответил")
    if result.status == 304:
        return ReadOutcome(
            FeedHealth.ok,
            "не изменилось с прошлого обхода",
            etag=result.etag or (known[0] if known else None),
            last_modified=result.last_modified or (known[1] if known else None),
        )
    outcome = read_web_page(url, result) if kind is FeedPlatform.web or kind is FeedPlatform.other else read_rss_result(result)
    if outcome.health is FeedHealth.ok and (result.etag or result.last_modified):
        _remember(url, result.etag, result.last_modified)
        outcome = ReadOutcome(
            outcome.health,
            outcome.detail,
            outcome.entries,
            etag=result.etag or (known[0] if known else None),
            last_modified=result.last_modified or (known[1] if known else None),
        )
    return outcome
