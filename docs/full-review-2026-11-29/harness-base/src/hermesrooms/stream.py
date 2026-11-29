"""Sync-callback to async-delivery stream bridge: STREAM-1..4 of the verified spec."""

from __future__ import annotations

import asyncio
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

DONE = object()
NEW_SEGMENT = object()
COMMENTARY = object()
TOOL_PROGRESS = object()
FINAL_TEXT = object()
FLUSH = object()
APPROVAL_BOUNDARY = object()

_MEDIA_TAG = re.compile(r"MEDIA:\s*\S+")
_SILENCE_MARKER = re.compile(r"^(NO_REPLY|\[SILENT\])$", re.IGNORECASE)


@dataclass
class StreamConfig:
    edit_interval: float = 0.0
    buffer_threshold: int = 1_000_000
    cursor: str = ""
    buffer_only: bool = False
    flood_strikes_limit: int = 3
    poll_interval: float = 0.001


@dataclass
class SendResult:
    success: bool
    message_id: Optional[str] = None
    error: Optional[str] = None


@dataclass
class _Tick:
    got_done: bool = False
    got_segment: bool = False
    flush_event: Any = None
    commentary: Optional[str] = None
    final_text: Optional[str] = None


@dataclass
class StreamConsumer:
    adapter: Any
    chat_id: str
    config: StreamConfig = field(default_factory=StreamConfig)

    def __post_init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._accumulated = ""
        self._stream_ledger = ""
        self._message_id: Optional[str] = None
        self._last_sent_text = ""
        self._edit_supported = True
        self._flood_strikes = 0
        self._last_edit_time = time.monotonic()
        self._current_edit_interval = self.config.edit_interval
        self._delivered_commentary: list[str] = []
        self._delivered_segments: list[str] = []
        self._delivered_final_text: Optional[str] = None
        self._turn_split = False
        self._delivery_ambiguous = False
        self._already_sent = False
        self._tool_progress: list[str] = []
        self.finished = False

    @staticmethod
    def clean_for_display(text: str) -> str:
        cleaned = _MEDIA_TAG.sub("", text or "")
        return cleaned.replace("[[audio_as_voice]]", "").strip()

    def on_delta(self, text: Optional[str]) -> None:
        if text:
            self._queue.put(text)
        elif text is None:
            self.on_segment_break()

    def on_segment_break(self) -> None:
        self._queue.put(NEW_SEGMENT)

    def on_commentary(self, text: str) -> None:
        if text:
            self._queue.put((COMMENTARY, text))

    def on_tool_progress(self, line: str) -> None:
        if line:
            self._queue.put((TOOL_PROGRESS, line))

    def finish(self, final_text: Optional[str] = None) -> None:
        if final_text is not None:
            self._queue.put((FINAL_TEXT, final_text))
        self._queue.put(DONE)

    def flush_pending_sync(self, timeout: float = 5.0) -> bool:
        event = threading.Event()
        self._queue.put((FLUSH, event))
        return event.wait(timeout=max(0.0, float(timeout)))

    @property
    def edit_supported(self) -> bool:
        return self._edit_supported

    @property
    def flood_strikes(self) -> int:
        return self._flood_strikes

    def _drain(self) -> _Tick:
        tick = _Tick()
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return tick
            if item is DONE:
                tick.got_done = True
                return tick
            if item is NEW_SEGMENT:
                tick.got_segment = True
                return tick
            if isinstance(item, tuple) and item:
                kind = item[0]
                if kind is FINAL_TEXT:
                    tick.final_text = item[1]
                elif kind is TOOL_PROGRESS:
                    self._tool_progress.append(str(item[1]))
                elif kind is COMMENTARY:
                    tick.commentary = item[1]
                    return tick
                elif kind is FLUSH:
                    tick.flush_event = item[1]
                    return tick
                else:
                    self._accumulate(str(item))
            else:
                self._accumulate(str(item))

    def _accumulate(self, text: str) -> None:
        if not text:
            return
        self._accumulated += text
        self._stream_ledger += text

    def _adopt_final_text(self, final_raw: str) -> None:
        if not (self._accumulated or self._message_id or self._last_sent_text):
            return
        if not self._turn_split:
            payload = self.clean_for_display(final_raw)
            if payload and payload != self.clean_for_display(self._accumulated):
                self._accumulated = final_raw
                self._stream_ledger = final_raw
            return
        if self._stream_ledger and final_raw.startswith(self._stream_ledger):
            suffix = final_raw[len(self._stream_ledger):]
            self._accumulated += suffix
            self._stream_ledger = final_raw

    def _should_edit(self, *, finalizing: bool) -> bool:
        if finalizing:
            return True
        if self.config.buffer_only:
            return False
        if not self._accumulated:
            return False
        if _SILENCE_MARKER.fullmatch(self.clean_for_display(self._accumulated)):
            return False
        if len(self._accumulated) >= self.config.buffer_threshold and self._flood_strikes == 0:
            return True
        return time.monotonic() - self._last_edit_time >= self._current_edit_interval

    async def run(self) -> None:
        while not self.finished:
            tick = self._drain()
            await self._process(tick)
            if tick.flush_event is not None:
                tick.flush_event.set()
            if self.finished:
                return
            await asyncio.sleep(self.config.poll_interval)

    async def _process(self, tick: _Tick) -> None:
        if tick.final_text is not None:
            self._adopt_final_text(tick.final_text)
        if tick.commentary is not None:
            result = await self.adapter.send(self.chat_id, tick.commentary, kind="commentary")
            if result.success:
                delivered = self.clean_for_display(tick.commentary)
                self._delivered_commentary.append(delivered)
                self._already_sent = True
        finalizing = tick.got_done or tick.got_segment
        if self._accumulated and self._should_edit(finalizing=finalizing):
            display = self.clean_for_display(self._accumulated)
            if not finalizing:
                display += self.config.cursor
            await self._send_or_edit(display, finalize=finalizing)
        if tick.got_done:
            payload = tick.final_text if tick.final_text is not None else self._accumulated
            final_text = self.clean_for_display(payload if payload is not None else "")
            if final_text or self._message_id is not None or self._already_sent:
                result = await self._send_or_edit(final_text, finalize=True, record=True)
                if result.success and not final_text:
                    self._delivery_ambiguous = True
            self.finished = True
        elif tick.got_segment:
            finalized = self.clean_for_display(self._last_sent_text)
            if finalized:
                self._delivered_segments.append(finalized)
            self._message_id = None
            self._accumulated = ""
            self._stream_ledger = ""
            self._last_sent_text = ""
            self._delivered_final_text = None

    async def _send_or_edit(self, text: str, *, finalize: bool, record: bool = False) -> SendResult:
        if self._message_id is not None and self._edit_supported:
            result = await self.adapter.edit(self.chat_id, self._message_id, text, finalize=finalize)
            if result.success:
                self._flood_strikes = 0
                self._current_edit_interval = self.config.edit_interval
                self._last_sent_text = text
                self._last_edit_time = time.monotonic()
                if record:
                    self._mark_final(text)
                return result
            self._flood_strikes += 1
            self._current_edit_interval = min(self._current_edit_interval, 0.01)
            if self._flood_strikes >= self.config.flood_strikes_limit:
                self._edit_supported = False
            if not finalize:
                return result
        result = await self.adapter.send(self.chat_id, text, finalize=finalize)
        if result.success:
            self._already_sent = True
            self._message_id = result.message_id or self._message_id
            self._last_sent_text = text
            self._flood_strikes = 0
            self._last_edit_time = time.monotonic()
            if record:
                self._mark_final(text)
        return result

    def _mark_final(self, text: str) -> None:
        self._delivered_final_text = self.clean_for_display(text)

    def has_delivered_text(self, text: str) -> bool:
        target = self.clean_for_display(text)
        visible = [self.clean_for_display(self._last_sent_text), *self._delivered_commentary, *self._delivered_segments]
        return bool(target) and any(item == target for item in visible)

    def delivered_final_matches(self, final_text: str) -> Optional[bool]:
        """Tri-state content reconciliation: True / False / None (legacy or ambiguous)."""
        target = self.clean_for_display(final_text)
        if not target:
            return None
        if self._delivered_final_text is not None:
            return self._delivered_final_text == target or self.has_delivered_text(final_text)
        if self._turn_split:
            return False
        if self._already_sent and self.has_delivered_text(final_text):
            return True
        return None if self._delivery_ambiguous else False
