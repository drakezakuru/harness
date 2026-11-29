"""Реестр служб и мостов одного сервера (M1): белый список адресов health в файле владельца и опрос их состояния.

Опрашиваются только loopback-адреса из файла (никаких адресов от запроса), без заголовков авторизации и без редиректов. В ответ идут
только проверенные поля `/health` (флаг, короткий статус, счётчики пула ключей) — ни идентификаторов ключей, ни тел ответов."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

MAX_SERVICES = 30
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_COUNTERS = ("alive", "cooldown", "dead", "parked", "total")
_TEXT = ("status", "upstream")
MAX_BODY = 64 * 1024


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class ServiceEntry:
    name: str
    title: str
    health_url: str


def _loopback(host: str | None) -> bool:
    if host is None:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_registry(raw: Any) -> list[ServiceEntry]:
    if not isinstance(raw, list) or len(raw) > MAX_SERVICES:
        raise RegistryError("реестр служб: нужен список не длиннее 30")
    entries: list[ServiceEntry] = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"name", "title", "health_url"}:
            raise RegistryError("реестр служб: у записи только name, title, health_url")
        name, title, url = item.get("name"), item.get("title"), item.get("health_url")
        if not isinstance(name, str) or not _NAME.fullmatch(name) or any(e.name == name for e in entries):
            raise RegistryError("реестр служб: имя — латиница, цифры, _ и -, без повторов")
        if not isinstance(title, str) or not 1 <= len(title) <= 80:
            raise RegistryError("реестр служб: подпись 1–80 символов")
        parts = urlsplit(url) if isinstance(url, str) else None
        if parts is None or parts.scheme != "http" or not _loopback(parts.hostname) or parts.username or parts.password or parts.fragment:
            raise RegistryError("реестр служб: health_url — http и только loopback")
        entries.append(ServiceEntry(name, title, url))
    return entries


def load_registry(path: str | Path) -> list[ServiceEntry]:
    try:
        return parse_registry(json.loads(Path(path).read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise RegistryError("реестр служб: файл не читается или не JSON") from exc


def _clean(body: bytes) -> dict[str, Any]:
    """Только известные поля нужного типа; всё остальное (включая любые идентификаторы) отбрасывается."""
    try:
        data = json.loads(body[:MAX_BODY])
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _COUNTERS:
        if type(data.get(key)) is int and 0 <= data[key] <= 10**9:
            out[key] = data[key]
    for key in _TEXT:
        if isinstance(data.get(key), str) and len(data[key]) <= 60 and data[key].isprintable():
            out[key] = data[key]
    for key in ("ok", "authenticated"):
        if isinstance(data.get(key), bool):
            out[key] = data[key]
    return out


async def probe(client: httpx.AsyncClient, entry: ServiceEntry) -> dict[str, Any]:
    started = time.monotonic()
    item: dict[str, Any] = {"name": entry.name, "title": entry.title, "state": "down", "latency_ms": None, "details": {}}
    try:
        async with client.stream("GET", entry.health_url) as response:
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_BODY:
                    break
        item["latency_ms"] = int((time.monotonic() - started) * 1000)
        if 200 <= response.status_code < 300:
            details = _clean(body)
            item["details"] = details
            unhealthy = details.get("ok") is False or details.get("status") not in (None, "ok") or details.get("authenticated") is False
            item["state"] = "degraded" if unhealthy else "ok"
        else:
            item["http_status"] = response.status_code
    except (httpx.HTTPError, OSError):
        pass
    return item


async def probe_all(entries: list[ServiceEntry], *, limit_seconds: float = 2.0) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=limit_seconds, follow_redirects=False, trust_env=False) as client:
        return list(await asyncio.gather(*(probe(client, entry) for entry in entries)))
