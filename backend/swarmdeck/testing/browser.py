"""Детерминированный renderer для синтетических тестов."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from swarmdeck.browser.renderer import RawObservation
from swarmdeck.wire.c13_browser import Locator


class FakeRenderer:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.next_observation = RawObservation(final_url="https://example.com/", text="synthetic page")
        self.raise_after: str | None = None
        self.form_kind: str | None = "content"
        self.input_type: str | None = "text"
        self.handles: dict[str, str] = {}

    def _maybe_fail(self, action: str) -> None:
        if self.raise_after == action:
            raise RuntimeError("synthetic renderer failure")

    async def open_context(self, *, mode: str) -> str:
        self.calls.append("open_context")
        handle = f"synthetic-renderer-{len(self.calls)}"
        self.handles[handle] = mode
        return handle

    async def navigate(
        self,
        handle: str,
        *,
        page_handle: str | None,
        url: str,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation:
        self.calls.append("navigate")
        for target in self.next_observation.redirects:
            await approve_redirect(target)
        self._maybe_fail("navigate")
        return self.next_observation

    async def inspect(self, handle: str, *, page_handle: str, locator: Locator) -> RawObservation:
        self.calls.append("inspect")
        return RawObservation(form_kind=self.form_kind, input_type=self.input_type)

    async def click(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation:
        self.calls.append("click")
        for target in self.next_observation.redirects:
            await approve_redirect(target)
        self._maybe_fail("click")
        return self.next_observation

    async def type_text(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        text: str,
        approve_redirect: Callable[[str], Awaitable[None]],
    ) -> RawObservation:
        self.calls.append("type_text")
        for target in self.next_observation.redirects:
            await approve_redirect(target)
        self._maybe_fail("type")
        return self.next_observation

    async def extract(self, handle: str, *, page_handle: str | None, max_chars: int) -> RawObservation:
        self.calls.append("extract")
        self._maybe_fail("extract")
        return self.next_observation

    async def screenshot(self, handle: str, *, page_handle: str | None, max_bytes: int = 0) -> RawObservation:
        self.calls.append("screenshot")
        self._maybe_fail("screenshot")
        return self.next_observation

    async def download(
        self,
        handle: str,
        *,
        page_handle: str,
        locator: Locator,
        approve_redirect: Callable[[str], Awaitable[None]],
        max_bytes: int = 0,
    ) -> RawObservation:
        self.calls.append("download")
        for target in self.next_observation.redirects:
            await approve_redirect(target)
        self._maybe_fail("download")
        return self.next_observation

    async def close_context(self, handle: str) -> None:
        self.calls.append("close_context")
        self._maybe_fail("close_context")
        self.handles.pop(handle, None)
