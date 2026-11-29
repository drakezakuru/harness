"""Минимальный интерфейс renderer; handles остаются внутри брокера."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from swarmdeck.browser.cdp import RendererError
from swarmdeck.wire.c13_browser import Locator


class RendererRefused(RendererError):
    """Рендерер отказал по существу запроса (схема, предел страниц, нет страницы); это не сбой самого рендерера."""


@dataclass(frozen=True)
class RawPage:
    handle: str
    final_url: str
    redirects: tuple[str, ...] = ()


@dataclass(frozen=True)
class RawObservation:
    final_url: str | None = None
    text: str | None = None
    links: tuple[str, ...] = ()
    form_kind: str | None = None
    input_type: str | None = None
    artifact: bytes | None = None
    mime_type: str | None = None
    redirects: tuple[str, ...] = ()
    page_handle: str | None = None
    new_pages: tuple[RawPage, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


class Renderer(Protocol):
    async def open_context(self, *, mode: str) -> str: ...

    async def navigate(
        self,
        handle: str,
        *,
        page_handle: str | None,
        url: str,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation: ...

    async def inspect(self, handle: str, *, page_handle: str, locator: Locator) -> RawObservation: ...

    async def click(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation: ...

    async def type_text(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        text: str,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation: ...

    async def extract(self, handle: str, *, page_handle: str | None, max_chars: int) -> RawObservation: ...

    async def screenshot(self, handle: str, *, page_handle: str | None, max_bytes: int) -> RawObservation: ...
    """`max_bytes`: рендерер не должен буферизовать больше (иначе отказ), сервис проверяет предел и после."""

    async def download(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        approve_redirect: Callable[[str], Awaitable[None]],
        max_bytes: int,
    ) -> RawObservation: ...

    async def close_context(self, handle: str) -> None: ...
