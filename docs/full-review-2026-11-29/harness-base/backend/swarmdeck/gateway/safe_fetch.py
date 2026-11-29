"""Безопасный fetch (→ B38): проверенный IP закрепляется за соединением, редиректы проверяются заново.

Конвейер на каждый переход: строгий разбор URL → один DNS-запрос → проверка ВСЕГО набора адресов →
соединение именно с проверенным IP (Host и SNI сохраняют исходное имя) → автоследование выключено.
Лимиты считаются при чтении (raw и распакованные байты), а общий дедлайн охватывает всё.
"""

from __future__ import annotations

import asyncio
import socket
import zlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urljoin

import httpx

from dontdo.guards import network as net

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DROP_REQUEST_HEADERS = frozenset({"host", "connection", "accept-encoding", "content-length"})


class FetchAborted(Exception):
    """Не нарушение границы, а исход: петля или слишком много переходов."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Resolver(Protocol):
    async def resolve(self, host: str) -> list[str]: ...


class SystemResolver:
    async def resolve(self, host: str) -> list[str]:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        return sorted({str(info[4][0]) for info in infos})


@dataclass(frozen=True)
class FetchPolicy:
    allowed_ports: tuple[int, ...] = (80, 443)
    max_redirects: int = 5
    max_raw_bytes: int = 5 * 1024 * 1024
    max_decompressed_bytes: int = 10 * 1024 * 1024
    deadline_seconds: float = 30.0
    read_timeout_seconds: float = 10.0
    allowed_content_types: tuple[str, ...] = (
        "text/",
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/rss+xml",
        "application/atom+xml",
    )
    extra_denied: tuple[net.IPNetwork, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class FetchResult:
    url: str  # безопасный вид (без userinfo/значений query) последнего перехода
    status: int
    content_type: str | None
    body: bytes
    redirects: tuple[str, ...]
    limitations: tuple[str, ...]
    etag: str | None = None  # валидаторы ответа для условных запросов (If-None-Match / If-Modified-Since)
    last_modified: str | None = None


def _format_ip(ip: net.IPAddress) -> str:
    return f"[{ip.compressed}]" if ip.version == 6 else ip.compressed


def _host_header(target: net.FetchTarget) -> str:
    host = f"[{target.host}]" if ":" in target.host else target.host
    return host if target.port == net.DEFAULT_PORTS[target.scheme] else f"{host}:{target.port}"


async def _resolve(resolver: Resolver, target: net.FetchTarget) -> list[str]:
    if target.is_ip_literal:
        return [target.host]
    try:
        return await resolver.resolve(target.host)
    except OSError as exc:  # ошибка DNS = отказ, а не повтор другим путём
        raise net.deny("DNS не разрешил имя") from exc


@dataclass(frozen=True)
class PinnedRequest:
    """Куда подключаться на самом деле: проверенный IP вместо имени; Host и SNI сохраняют исходное имя."""

    url: str
    host_header: str
    extensions: Mapping[str, str]


async def pin_target(
    target: net.FetchTarget, resolver: Resolver, *, extra_denied: tuple[net.IPNetwork, ...] = ()
) -> PinnedRequest:
    """Один DNS-запрос, проверка ВСЕГО набора адресов, выбор первого: соединение идёт только на проверенный IP."""
    addresses = net.validate_resolution(await _resolve(resolver, target), extra_denied=extra_denied)
    return PinnedRequest(
        url=f"{target.scheme}://{_format_ip(addresses[0])}:{target.port}{target.path_query}",
        host_header=_host_header(target),
        extensions={"sni_hostname": target.host} if target.scheme == "https" else {},
    )


async def pin_url(
    url: str,
    resolver: Resolver,
    *,
    allowed_ports: tuple[int, ...] = (80, 443),
    extra_denied: tuple[net.IPNetwork, ...] = (),
) -> PinnedRequest:
    return await pin_target(
        net.parse_fetch_url(url, allowed_ports=allowed_ports), resolver, extra_denied=extra_denied
    )


def _allowed_mime(mime: str, policy: FetchPolicy) -> bool:
    return any(mime.startswith(p) if p.endswith("/") else mime == p for p in policy.allowed_content_types)


async def _read_body(response: httpx.Response, policy: FetchPolicy) -> tuple[bytes, list[str]]:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    decoder: zlib._Decompress | None
    if encoding in ("", "identity"):
        decoder = None
    elif encoding in ("gzip", "x-gzip"):
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decoder = zlib.decompressobj()
    else:
        return b"", ["unsupported_encoding"]

    limits: list[str] = []
    out = bytearray()
    raw_total = 0
    async for chunk in response.aiter_raw():
        raw_total += len(chunk)
        if raw_total > policy.max_raw_bytes:
            chunk = chunk[: max(0, len(chunk) - (raw_total - policy.max_raw_bytes))]
            limits.append("truncated_raw")
        room = policy.max_decompressed_bytes - len(out)
        if decoder is None:
            data = chunk[: room + 1]
        else:
            try:
                data = decoder.decompress(chunk, room + 1)
            except zlib.error:
                limits.append("decode_error")
                break
        if len(data) > room:
            out += data[:room]
            limits.append("truncated_decompressed")
            break
        out += data
        if limits:
            break
    return bytes(out), limits


async def _run(
    url: str,
    resolver: Resolver,
    policy: FetchPolicy,
    transport: httpx.AsyncBaseTransport,
    headers: Mapping[str, str],
) -> FetchResult:
    base_headers = {k: v for k, v in headers.items() if k.lower() not in _DROP_REQUEST_HEADERS}
    base_headers.setdefault("User-Agent", "swarmdeck-fetch/0.2")
    base_headers["Accept-Encoding"] = "gzip"
    seen: set[tuple[str, str, int, str]] = set()
    trail: list[str] = []
    previous: tuple[str, str, int] | None = None
    current = url

    async with httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(policy.read_timeout_seconds),
    ) as client:
        for _ in range(policy.max_redirects + 1):
            target = net.parse_fetch_url(current, allowed_ports=policy.allowed_ports)
            key = (target.scheme, target.host, target.port, target.path_query)
            if key in seen:
                raise FetchAborted("redirect_loop")
            seen.add(key)
            if previous is not None:
                base_headers = net.strip_cross_origin_credentials(base_headers, previous, target.origin)
                base_headers["Accept-Encoding"] = "gzip"

            pinned = await pin_target(target, resolver, extra_denied=policy.extra_denied)
            async with client.stream(
                "GET",
                pinned.url,
                headers={**base_headers, "Host": pinned.host_header},
                extensions=dict(pinned.extensions),
            ) as response:
                location = response.headers.get("location")
                if response.status_code in REDIRECT_STATUSES and location:
                    trail.append(net.safe_audit_url(current))
                    previous = target.origin
                    current = urljoin(current, location)
                    continue
                mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if not _allowed_mime(mime, policy):
                    body, limits = b"", ["content_type_not_allowed"]
                else:
                    body, limits = await _read_body(response, policy)
                return FetchResult(
                    url=net.safe_audit_url(current),
                    status=response.status_code,
                    content_type=mime or None,
                    body=body,
                    redirects=tuple(trail),
                    limitations=tuple(limits),
                    etag=response.headers.get("etag"),
                    last_modified=response.headers.get("last-modified"),
                )
    raise FetchAborted("too_many_redirects")


async def safe_fetch(
    url: str,
    *,
    resolver: Resolver,
    policy: FetchPolicy | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    headers: Mapping[str, str] | None = None,
) -> FetchResult:
    """GET публичного адреса. Нарушение границы — `GuardViolation` (B38); дедлайн — `TimeoutError`."""
    policy = policy or FetchPolicy()
    transport = transport or httpx.AsyncHTTPTransport(retries=0)
    async with asyncio.timeout(policy.deadline_seconds):
        return await _run(url, resolver, policy, transport, headers or {})
