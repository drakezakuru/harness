"""Поиск через SearXNG (JSON API) — провайдер поиска, который владелец поднимает сам (`SWARMDECK_SEARCH_URL`).

Выбор провайдера — решение владельца; этот адаптер его не принимает, а лишь даёт вариант без чужого ключа. Запрос идёт с сервера
(не из песочницы агента), адрес задаёт владелец, поэтому он может быть локальным; результаты — только ссылки для `fetch` (сами
страницы агент читает через безопасный fetch). Ответ ограничен по размеру, ссылки очищаются: только http(s), без учётных данных."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

import httpx

from swarmdeck.services.tools import SearchItem

MAX_RESPONSE_BYTES = 512 * 1024


def _safe(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username and not parts.password


class SearxngSearch:
    def __init__(
        self, base_url: str, *, client: httpx.AsyncClient | None = None, timeout: float = 15.0, deadline: float = 30.0
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("base_url")
        self._url = base_url.rstrip("/") + "/search"
        self._deadline = deadline  # на весь ответ: таймаут httpx считается на каждое чтение, и редкие байты держали бы запрос долго
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False)

    async def search(self, query: str, *, language: str | None, limit: int) -> list[SearchItem]:
        params = {"q": query, "format": "json", **({"language": language} if language else {})}
        data = bytearray()
        try:
            async with asyncio.timeout(self._deadline):
                async with self._client.stream("GET", self._url, params=params, headers={"Accept": "application/json", "Accept-Encoding": "identity"}) as response:  # без сжатия: предел размера считается по тому, что реально получено
                    if response.status_code != 200:
                        raise RuntimeError(f"search_status_{response.status_code}")
                    async for chunk in response.aiter_bytes():
                        data += chunk
                        if len(data) > MAX_RESPONSE_BYTES:
                            raise RuntimeError("search_response_too_large")
        except TimeoutError:
            raise RuntimeError("search_timeout") from None
        try:
            results = httpx.Response(200, content=bytes(data)).json().get("results", [])
        except ValueError:
            raise RuntimeError("search_bad_json") from None
        items: list[SearchItem] = []
        for entry in results if isinstance(results, list) else []:
            if not isinstance(entry, dict):
                continue
            url, title = entry.get("url"), entry.get("title")
            if not isinstance(url, str) or not isinstance(title, str) or not _safe(url):
                continue  # адрес с учётными данными и не-http(s) не отдаём
            snippet = entry.get("content")
            items.append(SearchItem(title=title[:300], url=url[:2048], snippet=snippet[:1000] if isinstance(snippet, str) else ""))
            if len(items) >= limit:
                break
        return items

    async def aclose(self) -> None:
        await self._client.aclose()
