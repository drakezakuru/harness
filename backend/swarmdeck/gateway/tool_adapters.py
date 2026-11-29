"""Адаптеры инструментов реестра: Parallel Search, TinyFish (веб-агент), X API v2 (недавний поиск).

Сеть — только по адресу из реестра: DNS разрешается и проверяется до отправки (`pin_target`, порт 443), соединение идёт на
проверенный IP с исходным Host/SNI, редиректы не выполняются. Ключ уходит лишь в заголовок и нигде не логируется; ответ ограничен
по размеру и времени, ошибки наружу — только коды без тела провайдера.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from dontdo.guards import network as net
from swarmdeck.gateway.safe_fetch import PinnedRequest, Resolver, pin_target

MAX_RESPONSE_BYTES = 1024 * 1024
MAX_ITEMS = 20
SNIPPET_CHARS = 1000


class ProviderRejected(Exception):
    """Провайдер ответил ошибкой: запрос дошёл, ответ однозначный (стоимость при этом неизвестна)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OutcomeUnknown(Exception):
    """Таймаут или обрыв после отправки: исход неизвестен, слепой повтор запрещён (→ B30)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ToolInput:
    query: str
    limit: int = 5
    language: str | None = None
    url: str | None = None
    precise: bool = False


@dataclass(frozen=True)
class ToolItem:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class HttpCall:
    method: str
    path: str
    params: dict[str, Any] | None = None
    json_body: dict[str, Any] | None = None


class Adapter:
    name = ""
    default_kind = "other"
    default_auth = "bearer"
    deadline_seconds = 30.0

    def build(self, data: ToolInput) -> HttpCall:
        raise NotImplementedError

    def parse(self, payload: Any, data: ToolInput) -> list[ToolItem]:
        raise NotImplementedError

    def validate(self, data: ToolInput) -> None:
        if not data.query.strip():
            raise ValueError("query")

    def reserve_units(self, data: ToolInput) -> int:
        """Сколько единиц цены (запрос / шаг / пост) резервируется до вызова — верхняя граница расхода."""
        return 1

    def settled_units(self, payload: Any, data: ToolInput) -> int:
        """Сколько единиц реально списано по ответу; не больше резерва."""
        return self.reserve_units(data)


class ParallelSearch(Adapter):
    name = "parallel_search"
    default_kind = "search"
    default_auth = "x_api_key"
    deadline_seconds = 30.0
    PRECISE_UNITS = 5  # точный режим ($0.005) дороже быстрого ($0.001) в 5 раз

    def reserve_units(self, data: ToolInput) -> int:
        return self.PRECISE_UNITS if data.precise else 1

    def build(self, data: ToolInput) -> HttpCall:
        body: dict[str, Any] = {
            "search_queries": [data.query], "objective": data.query, "mode": "advanced" if data.precise else "fast",
            "max_chars_total": 8000,
            "advanced_settings": {"max_results": max(1, min(data.limit, MAX_ITEMS))},
        }
        return HttpCall("POST", "/v1/search", json_body=body)

    def parse(self, payload: Any, data: ToolInput) -> list[ToolItem]:
        results = payload.get("results") if isinstance(payload, dict) else None
        items: list[ToolItem] = []
        for entry in results if isinstance(results, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("url"), str):
                continue
            excerpts = entry.get("excerpts")
            snippet = " ".join(e for e in excerpts if isinstance(e, str)) if isinstance(excerpts, list) else ""
            title = entry["title"] if isinstance(entry.get("title"), str) else entry["url"]
            items.append(ToolItem(title[:300], entry["url"][:2048], snippet[:SNIPPET_CHARS]))
        return items[: data.limit]


class TinyFish(Adapter):
    name = "tinyfish"
    default_kind = "web_agent"
    default_auth = "x_api_key"
    deadline_seconds = 120.0
    MAX_DURATION = 100
    MAX_STEPS = 30

    def reserve_units(self, data: ToolInput) -> int:
        return self.MAX_STEPS

    def settled_units(self, payload: Any, data: ToolInput) -> int:
        steps = payload.get("num_of_steps") if isinstance(payload, dict) else None
        if isinstance(steps, int) and not isinstance(steps, bool) and 0 <= steps <= self.MAX_STEPS:
            return steps
        return self.MAX_STEPS

    def validate(self, data: ToolInput) -> None:
        super().validate(data)
        try:
            target = net.parse_fetch_url(data.url or "", allowed_ports=(80, 443))
            net.registry_host(f"https://{target.host}")  # веб-агенту не отдаём адреса внутренней сети и IP-литералы
        except net.GuardViolation:
            raise ValueError("url") from None

    def build(self, data: ToolInput) -> HttpCall:
        body = {
            "url": data.url, "goal": data.query, "browser_profile": "lite",
            "agent_config": {"max_duration_seconds": self.MAX_DURATION, "max_steps": self.MAX_STEPS},
        }
        return HttpCall("POST", "/v1/automation/run", json_body=body)

    def parse(self, payload: Any, data: ToolInput) -> list[ToolItem]:
        if not isinstance(payload, dict):
            raise ProviderRejected("tinyfish_bad_response")
        if payload.get("status") != "COMPLETED":
            raise ProviderRejected("tinyfish_run_failed")
        result = payload.get("result")
        rendered = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return [ToolItem("Результат веб-агента", (data.url or "")[:2048], rendered[:4000])]


class XRecentSearch(Adapter):
    name = "x_recent_search"
    default_kind = "social_api"
    default_auth = "bearer"
    deadline_seconds = 20.0
    MAX_POSTS = 50  # потолок владельца за вызов; API принимает не меньше 10

    def validate(self, data: ToolInput) -> None:
        super().validate(data)
        if len(data.query) > 512:
            raise ValueError("query")

    def reserve_units(self, data: ToolInput) -> int:
        return max(10, min(data.limit, self.MAX_POSTS))

    def settled_units(self, payload: Any, data: ToolInput) -> int:
        posts = payload.get("data") if isinstance(payload, dict) else None
        return min(len(posts), self.reserve_units(data)) if isinstance(posts, list) else self.reserve_units(data)

    def build(self, data: ToolInput) -> HttpCall:
        return HttpCall("GET", "/2/tweets/search/recent", params={"query": data.query, "max_results": self.reserve_units(data)})

    def parse(self, payload: Any, data: ToolInput) -> list[ToolItem]:
        posts = payload.get("data") if isinstance(payload, dict) else None
        items: list[ToolItem] = []
        for post in posts if isinstance(posts, list) else []:
            if not isinstance(post, dict) or not isinstance(post.get("id"), str) or not isinstance(post.get("text"), str):
                continue
            if not post["id"].isdigit():
                continue
            text = post["text"]
            items.append(ToolItem(text[:80], f"https://x.com/i/web/status/{post['id']}", text[:SNIPPET_CHARS]))
        return items[: data.limit]


ADAPTERS: dict[str, Adapter] = {a.name: a for a in (ParallelSearch(), TinyFish(), XRecentSearch())}


def _headers(auth_scheme: str, adapter: Adapter, secret: str) -> dict[str, str]:
    headers = {"Accept": "application/json", "Accept-Encoding": "identity", "User-Agent": "swarmdeck/1"}
    if auth_scheme == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    else:
        headers["X-API-Key" if adapter.name == "tinyfish" else "x-api-key"] = secret
    return headers


def _full_url(base_url: str, adapter: Adapter) -> str:
    return base_url.rstrip("/") + adapter.build(ToolInput("x", url="https://example.com")).path


async def pin_tool(base_url: str, adapter: Adapter, resolver: Resolver) -> PinnedRequest:
    """До отправки: адрес реестра (https:443) проходит SSRF-проверку DNS; отказ означает «ничего не отправлено»."""
    net.registry_host(base_url)
    return await pin_target(net.parse_fetch_url(_full_url(base_url, adapter), allowed_ports=(443,)), resolver)


async def execute(
    adapter: Adapter, *, base_url: str, auth_scheme: str, secret: str, data: ToolInput, pinned: PinnedRequest,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[ToolItem]:
    return (await execute_priced(
        adapter, base_url=base_url, auth_scheme=auth_scheme, secret=secret, data=data, pinned=pinned, transport=transport
    ))[0]


async def execute_priced(
    adapter: Adapter, *, base_url: str, auth_scheme: str, secret: str, data: ToolInput, pinned: PinnedRequest,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[list[ToolItem], int]:
    """Один HTTP-вызов без повторов. `ProviderRejected` — ответ с ошибкой; `OutcomeUnknown` — обрыв/таймаут/мусор после отправки."""
    call = adapter.build(data)
    split = urlsplit(pinned.url)
    url = f"{split.scheme}://{split.netloc}{urlsplit(base_url).path.rstrip('/')}{call.path}"
    headers = {**_headers(auth_scheme, adapter, secret), "Host": pinned.host_header}
    client = httpx.AsyncClient(transport=transport, timeout=adapter.deadline_seconds, follow_redirects=False, trust_env=False)
    body = bytearray()
    try:
        async with asyncio.timeout(adapter.deadline_seconds):
            async with client.stream(
                call.method, url, params=call.params, json=call.json_body, headers=headers, extensions=dict(pinned.extensions)
            ) as response:
                status = response.status_code
                async for chunk in response.aiter_bytes():
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise OutcomeUnknown("response_too_large")
    except TimeoutError:
        raise OutcomeUnknown("timeout") from None
    except httpx.HTTPError:
        raise OutcomeUnknown("transport_error") from None
    finally:
        await client.aclose()
    if status == 429:
        raise ProviderRejected("rate_limited")
    if status in (401, 403):
        raise ProviderRejected("auth_rejected")
    if not 200 <= status < 300:
        raise ProviderRejected(f"status_{status}")
    try:
        payload = json.loads(bytes(body))
    except ValueError:
        raise OutcomeUnknown("bad_json") from None
    return adapter.parse(payload, data), adapter.settled_units(payload, data)
