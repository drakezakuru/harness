"""Thin web stream transport, replay ring, SSE formatter, and RFC 6455 WebSocket codec (`S138-05`).

MIT-licensed pure stdlib module for read-mostly web observation (`status`, `review`)
and bounded lightweight steering (`steer`). Chat, arbitrary writes, and command
execution are rejected at the surface boundary.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, BinaryIO

from sqwidix.progress_heartbeat import (
    IDLE_STALLED_SECONDS,
    IDLE_WARN_SECONDS,
    IdleStatus,
    WorkerIdleClassifier,
)

__all__ = [
    "ALLOWED_STEER_ACTIONS",
    "ALLOWED_STEER_KINDS",
    "ALLOWED_WEB_SURFACES",
    "DEFAULT_MAX_STEER_BYTES",
    "DEFAULT_MAX_WS_PAYLOAD_BYTES",
    "DEFAULT_REPLAY_CAPACITY",
    "IDLE_STALLED_SECONDS",
    "IDLE_WARN_SECONDS",
    "IdleStatus",
    "WS_GUID",
    "WS_OP_BINARY",
    "WS_OP_CLOSE",
    "WS_OP_CONTINUATION",
    "WS_OP_PING",
    "WS_OP_PONG",
    "WS_OP_TEXT",
    "ReplayRing",
    "ReplaySlice",
    "StreamEvent",
    "WSFrame",
    "WSOpcode",
    "WebSocketFrameTooLarge",
    "WebSocketProtocolError",
    "WebStreamBroker",
    "WebStreamError",
    "WebSurfaceError",
    "WorkerIdleClassifier",
    "build_ws_handshake_headers",
    "decode_ws_frame",
    "decode_ws_frame_with_consumed",
    "encode_ws_close",
    "encode_ws_frame",
    "encode_ws_ping",
    "encode_ws_pong",
    "encode_ws_text",
    "format_cursor",
    "format_sse_event",
    "format_sse_keepalive",
    "format_sse_retry",
    "is_allowed_web_surface",
    "parse_cursor",
    "parse_ws_close",
    "validate_steer_payload",
    "validate_web_surface",
    "validate_web_surfaces",
    "ws_accept_key",
]

ALLOWED_WEB_SURFACES: frozenset[str] = frozenset({"status", "review", "steer"})
ALLOWED_STEER_KINDS: frozenset[str] = frozenset({"steer", "note", "goal"})
ALLOWED_STEER_ACTIONS: frozenset[str] = frozenset({"steer"})

_ALLOWED_STEER_FIELDS: frozenset[str] = frozenset({
    "surface",
    "action",
    "cmd",
    "kind",
    "text",
    "request_id",
    "session_id",
    "cycle_id",
    "target",
})

DEFAULT_MAX_STEER_BYTES: int = 4096
DEFAULT_REPLAY_CAPACITY: int = 256
DEFAULT_MAX_WS_PAYLOAD_BYTES: int = 65536

WS_GUID: str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

WS_OP_CONTINUATION: int = 0x0
WS_OP_TEXT: int = 0x1
WS_OP_BINARY: int = 0x2
WS_OP_CLOSE: int = 0x8
WS_OP_PING: int = 0x9
WS_OP_PONG: int = 0xA

_ALLOWED_WS_OPCODES: frozenset[int] = frozenset({
    WS_OP_CONTINUATION,
    WS_OP_TEXT,
    WS_OP_BINARY,
    WS_OP_CLOSE,
    WS_OP_PING,
    WS_OP_PONG,
})


class WSOpcode(IntEnum):
    """RFC 6455 WebSocket frame opcodes."""

    CONTINUATION = 0x0
    TEXT = 0x1
    BINARY = 0x2
    CLOSE = 0x8
    PING = 0x9
    PONG = 0xA


class WebStreamError(ValueError):
    """Base error for web stream surface, replay, SSE, or WebSocket framing."""


class WebSurfaceError(WebStreamError):
    """Raised when a caller requests a disallowed surface, action, or steer payload."""


class WebSocketProtocolError(WebStreamError):
    """Raised on invalid RFC 6455 WebSocket handshake or frame syntax."""


class WebSocketFrameTooLarge(WebSocketProtocolError):
    """Raised when an incoming WebSocket frame exceeds `max_payload_bytes`."""


def is_allowed_web_surface(surface: object) -> bool:
    """Return True only for surfaces permitted on the thin web surface."""
    return isinstance(surface, str) and surface in ALLOWED_WEB_SURFACES


def validate_web_surface(surface: object) -> str:
    """Validate that `surface` is one of `status`, `review`, or `steer`."""
    if not isinstance(surface, str) or surface not in ALLOWED_WEB_SURFACES:
        raise WebSurfaceError(f"disallowed web surface: {surface!r}")
    return surface


def validate_web_surfaces(surfaces: Collection[str] | None) -> frozenset[str]:
    """Validate a requested surface filter; `None` selects all allowed surfaces."""
    if surfaces is None:
        return ALLOWED_WEB_SURFACES
    if isinstance(surfaces, (str, bytes)) or not isinstance(surfaces, Collection):
        raise WebSurfaceError("surfaces must be a collection of surface names")
    validated = frozenset(validate_web_surface(item) for item in surfaces)
    if not validated:
        raise WebSurfaceError("at least one allowed web surface must be selected")
    return validated


def _validate_short_id(value: object, field_name: str, *, max_bytes: int = 128) -> str:
    if not isinstance(value, str) or not value:
        raise WebSurfaceError(f"{field_name} must be a non-empty string")
    if len(value.encode("utf-8")) > max_bytes:
        raise WebSurfaceError(f"{field_name} exceeds {max_bytes} bytes")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in value):
        raise WebSurfaceError(f"{field_name} contains disallowed whitespace or control characters")
    return value


def validate_steer_payload(
    payload: Any,
    *,
    max_bytes: int = DEFAULT_MAX_STEER_BYTES,
) -> dict[str, Any]:
    """Validate a bounded lightweight steer request, rejecting chat/write/exec attempts."""
    if type(max_bytes) is not int or max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer")
    if not isinstance(payload, Mapping):
        raise WebSurfaceError("steer payload must be a JSON object")

    unknown = sorted(str(key) for key in payload if key not in _ALLOWED_STEER_FIELDS)
    if unknown:
        raise WebSurfaceError(f"disallowed steer field: {unknown[0]}")

    surface = payload.get("surface")
    if surface is not None and surface != "steer":
        raise WebSurfaceError(f"disallowed steer surface: {surface!r}")

    action = payload.get("action")
    if action is not None:
        if not isinstance(action, str) or action not in ALLOWED_STEER_ACTIONS:
            raise WebSurfaceError(f"disallowed steer action: {action!r}")

    cmd = payload.get("cmd")
    if cmd is not None and cmd != "steer":
        raise WebSurfaceError(f"disallowed steer cmd: {cmd!r}")

    raw_kind = payload.get("kind")
    if raw_kind is None:
        kind = "steer"
    elif isinstance(raw_kind, str) and raw_kind in ALLOWED_STEER_KINDS:
        kind = raw_kind
    else:
        raise WebSurfaceError(f"disallowed steer kind: {raw_kind!r}")

    text = payload.get("text")
    if not isinstance(text, str):
        raise WebSurfaceError("steer text must be a string")
    if "\x00" in text:
        raise WebSurfaceError("steer text must not contain NUL bytes")
    if not text.strip():
        raise WebSurfaceError("steer text must not be empty")
    if len(text.encode("utf-8")) > max_bytes:
        raise WebSurfaceError(f"steer text exceeds max_bytes={max_bytes}")

    normalized: dict[str, Any] = {
        "surface": "steer",
        "action": "steer",
        "kind": kind,
        "text": text,
    }
    for optional_key in ("request_id", "session_id", "cycle_id", "target"):
        val = payload.get(optional_key)
        if val is not None:
            normalized[optional_key] = _validate_short_id(val, optional_key)
    return normalized


def _validate_event_kind(kind: object) -> str:
    if not isinstance(kind, str) or not kind:
        raise WebSurfaceError("event kind must be a non-empty string")
    if any(ch in ("\r", "\n", "\x00") for ch in kind):
        raise WebSurfaceError("event kind must not contain CR, LF, or NUL")
    return kind


def _resolve_publish_surface(kind: str, surface: str | None) -> str:
    prefix = kind.split(".", 1)[0]
    if surface is None:
        return validate_web_surface(prefix)
    validated = validate_web_surface(surface)
    if prefix in ("chat", "write", "edit", "exec", "shell", "run", "delete"):
        raise WebSurfaceError(f"disallowed event kind prefix: {prefix!r}")
    return validated


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Single sequenced stream event with `(epoch, seq)` cursor."""

    epoch: int
    seq: int
    kind: str
    surface: str
    data: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if type(self.epoch) is not int or self.epoch < 1:
            raise ValueError("epoch must be an integer >= 1")
        if type(self.seq) is not int or self.seq < 0:
            raise ValueError("seq must be an integer >= 0")
        _validate_event_kind(self.kind)
        validate_web_surface(self.surface)
        object.__setattr__(self, "data", dict(self.data))

    @property
    def cursor(self) -> str:
        return f"{self.epoch}:{self.seq}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch": self.epoch,
            "seq": self.seq,
            "cursor": self.cursor,
            "surface": self.surface,
            "kind": self.kind,
            "data": dict(self.data),
            "ts": self.ts,
        }


@dataclass(frozen=True, slots=True)
class ReplaySlice:
    """Result of `ReplayRing.replay(...)` with truncation and resync signaling."""

    epoch: int
    seq: int
    events: tuple[StreamEvent, ...]
    truncated: bool
    resync_required: bool
    truncation_watermark: int
    available_from_seq: int
    control_event: StreamEvent | None = None

    @property
    def with_control_events(self) -> tuple[StreamEvent, ...]:
        if self.control_event is not None:
            return (self.control_event, *self.events)
        return self.events


class ReplayRing:
    """Thread-safe bounded replay ring with `(epoch, seq)` cursors and `truncation_watermark`."""

    def __init__(self, max_events: int = DEFAULT_REPLAY_CAPACITY, *, initial_epoch: int = 1) -> None:
        if type(max_events) is not int or max_events < 1:
            raise ValueError("max_events must be an integer >= 1")
        if type(initial_epoch) is not int or initial_epoch < 1:
            raise ValueError("initial_epoch must be an integer >= 1")
        self._max_events = max_events
        self._epoch = initial_epoch
        self._seq = 0
        self._truncation_watermark = 0
        self._events: deque[StreamEvent] = deque()
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._subscribers: list[Callable[[StreamEvent], None]] = []

    @property
    def max_events(self) -> int:
        return self._max_events

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def cursor(self) -> str:
        with self._lock:
            return f"{self._epoch}:{self._seq}"

    @property
    def truncation_watermark(self) -> int:
        with self._lock:
            return self._truncation_watermark

    @property
    def available_from_seq(self) -> int:
        with self._lock:
            return self._available_from_seq_locked()

    def _available_from_seq_locked(self) -> int:
        if self._events:
            return self._events[0].seq
        return self._seq + 1

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)

    def publish(
        self,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        surface: str | None = None,
        ts: float | None = None,
    ) -> StreamEvent:
        """Append a validated event to the ring, evicting oldest if at capacity."""
        clean_kind = _validate_event_kind(kind)
        resolved_surface = _resolve_publish_surface(clean_kind, surface)
        if data is None:
            payload: dict[str, Any] = {}
        elif isinstance(data, Mapping):
            payload = dict(data)
        else:
            raise TypeError("event data must be a mapping or None")
        timestamp = time.time() if ts is None else float(ts)

        with self._lock:
            self._seq += 1
            event = StreamEvent(
                epoch=self._epoch,
                seq=self._seq,
                kind=clean_kind,
                surface=resolved_surface,
                data=payload,
                ts=timestamp,
            )
            if len(self._events) >= self._max_events:
                evicted = self._events.popleft()
                if evicted.seq > self._truncation_watermark:
                    self._truncation_watermark = evicted.seq
            self._events.append(event)
            subscribers = list(self._subscribers)
            self._cond.notify_all()

        for callback in subscribers:
            callback(event)
        return event

    def bump_epoch(self, *, new_epoch: int | None = None) -> int:
        """Advance to a new epoch, reset seq/watermark, clear buffer, and wake waiters."""
        with self._lock:
            if new_epoch is None:
                next_epoch = self._epoch + 1
            else:
                if type(new_epoch) is not int or new_epoch <= self._epoch:
                    raise ValueError("new_epoch must be an integer greater than current epoch")
                next_epoch = new_epoch
            self._epoch = next_epoch
            self._seq = 0
            self._truncation_watermark = 0
            self._events.clear()
            self._cond.notify_all()
            return self._epoch

    def _replay_locked(
        self,
        after_epoch: int | None,
        after_seq: int,
        surfaces: frozenset[str] | None,
    ) -> ReplaySlice:
        epoch_mismatch = after_epoch is not None and after_epoch != self._epoch
        if epoch_mismatch:
            truncated = self._truncation_watermark > 0 or after_epoch < self._epoch
            resync_required = True
            filtered = tuple(
                ev for ev in self._events if surfaces is None or ev.surface in surfaces
            )
        else:
            truncated = after_seq < self._truncation_watermark
            resync_required = truncated
            filtered = tuple(
                ev
                for ev in self._events
                if ev.seq > after_seq and (surfaces is None or ev.surface in surfaces)
            )

        available_from = self._available_from_seq_locked()
        control_event: StreamEvent | None = None
        if resync_required:
            control_kind = "resync_required" if epoch_mismatch else "truncated"
            reason = "epoch_mismatch" if epoch_mismatch else "truncated"
            control_event = StreamEvent(
                epoch=self._epoch,
                seq=self._seq,
                kind=control_kind,
                surface="status",
                data={
                    "reason": reason,
                    "epoch": self._epoch,
                    "seq": self._seq,
                    "truncation_watermark": self._truncation_watermark,
                    "available_from_seq": available_from,
                    "requested_epoch": after_epoch,
                    "requested_seq": after_seq,
                    "truncated": truncated,
                    "resync_required": resync_required,
                },
            )

        return ReplaySlice(
            epoch=self._epoch,
            seq=self._seq,
            events=filtered,
            truncated=truncated,
            resync_required=resync_required,
            truncation_watermark=self._truncation_watermark,
            available_from_seq=available_from,
            control_event=control_event,
        )

    def replay(
        self,
        after_epoch: int | None = None,
        after_seq: int = 0,
        *,
        surfaces: Collection[str] | None = None,
    ) -> ReplaySlice:
        """Return buffered events after `(after_epoch, after_seq)` and detect truncation/epoch miss."""
        if after_epoch is not None and (type(after_epoch) is not int or after_epoch < 1):
            raise WebStreamError("after_epoch must be an integer >= 1 or None")
        if type(after_seq) is not int or after_seq < 0:
            raise WebStreamError("after_seq must be an integer >= 0")
        allowed = validate_web_surfaces(surfaces) if surfaces is not None else None
        with self._lock:
            return self._replay_locked(after_epoch, after_seq, allowed)

    def wait_for_events(
        self,
        *,
        after_epoch: int | None = None,
        after_seq: int = 0,
        timeout: float | None = None,
        surfaces: Collection[str] | None = None,
    ) -> ReplaySlice:
        """Block until new matching events arrive, resync is required, or `timeout` expires."""
        if after_epoch is not None and (type(after_epoch) is not int or after_epoch < 1):
            raise WebStreamError("after_epoch must be an integer >= 1 or None")
        if type(after_seq) is not int or after_seq < 0:
            raise WebStreamError("after_seq must be an integer >= 0")
        if timeout is not None and timeout < 0:
            raise ValueError("timeout must be >= 0 or None")
        allowed = validate_web_surfaces(surfaces) if surfaces is not None else None

        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                result = self._replay_locked(after_epoch, after_seq, allowed)
                if result.resync_required or result.events:
                    return result
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return result
                    self._cond.wait(timeout=remaining)

    def subscribe(self, callback: Callable[[StreamEvent], None]) -> Callable[[], None]:
        """Register a synchronous push subscriber and return an unsubscribe callable."""
        if not callable(callback):
            raise TypeError("subscriber callback must be callable")
        with self._lock:
            self._subscribers.append(callback)

        def _unsubscribe() -> None:
            self.unsubscribe(callback)

        return _unsubscribe

    def unsubscribe(self, callback: Callable[[StreamEvent], None]) -> bool:
        """Remove a registered subscriber; returns True if removed."""
        with self._lock:
            try:
                self._subscribers.remove(callback)
                return True
            except ValueError:
                return False


class WebStreamBroker:
    """Thin web-surface broker combining `ReplayRing`, idle classification, and bounded `steer` intake."""

    def __init__(
        self,
        *,
        max_events: int = DEFAULT_REPLAY_CAPACITY,
        initial_epoch: int = 1,
        max_steer_bytes: int = DEFAULT_MAX_STEER_BYTES,
        on_steer: Callable[[dict[str, Any]], Any] | None = None,
        idle_warn_seconds: float = IDLE_WARN_SECONDS,
        idle_stalled_seconds: float = IDLE_STALLED_SECONDS,
        idle_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ring = ReplayRing(max_events=max_events, initial_epoch=initial_epoch)
        self._max_steer_bytes = max_steer_bytes
        self._on_steer = on_steer
        self._idle_classifier = WorkerIdleClassifier(
            warn_seconds=idle_warn_seconds,
            stalled_seconds=idle_stalled_seconds,
            clock=idle_clock,
        )
        self._idle_lock = threading.Lock()
        self._last_idle_state: str = "active"

    @property
    def ring(self) -> ReplayRing:
        return self._ring

    @property
    def idle_classifier(self) -> WorkerIdleClassifier:
        return self._idle_classifier

    def record_progress(self, *, now: float | None = None) -> IdleStatus:
        """Record worker progress and clear any sticky `stalled` idle status."""
        return self._idle_classifier.record_progress(now=now)

    def idle_status(self, *, now: float | None = None) -> IdleStatus:
        """Return the current deterministic `IdleStatus` for this broker."""
        return self._idle_classifier.classify(now=now)

    def idle_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        """Return a JSON-serializable worker idle snapshot for `sqwidix web`."""
        return dict(self._idle_classifier.snapshot(now=now))

    def check_idle(
        self,
        *,
        now: float | None = None,
        emit_on_change: bool = True,
        force_emit: bool = False,
    ) -> tuple[IdleStatus, StreamEvent | None]:
        """Evaluate idle status and optionally emit a `status.idle` event to the stream.

        Emitting `status.idle` does NOT count as worker progress and never clears sticky `stalled`.
        """
        with self._idle_lock:
            status = self._idle_classifier.classify(now=now)
            changed = status.state != self._last_idle_state
            should_emit = force_emit or (emit_on_change and changed)
            self._last_idle_state = status.state
        if should_emit:
            event = self._ring.publish("status.idle", status.to_dict(), surface="status")
            return status, event
        return status, None

    def publish(
        self,
        kind: str,
        data: Mapping[str, Any] | None = None,
        *,
        surface: str | None = None,
    ) -> StreamEvent:
        event = self._ring.publish(kind, data, surface=surface)
        if kind != "status.idle":
            self._idle_classifier.record_progress()
        return event

    def publish_status(self, data: Mapping[str, Any], *, kind: str = "status") -> StreamEvent:
        event = self._ring.publish(kind, data, surface="status")
        if kind != "status.idle":
            self._idle_classifier.record_progress()
        return event

    def publish_review(self, data: Mapping[str, Any], *, kind: str = "review") -> StreamEvent:
        event = self._ring.publish(kind, data, surface="review")
        self._idle_classifier.record_progress()
        return event

    def submit_steer(self, payload: Any) -> StreamEvent:
        validated = validate_steer_payload(payload, max_bytes=self._max_steer_bytes)
        if self._on_steer is not None:
            self._on_steer(dict(validated))
        event_data: dict[str, Any] = {"kind": validated["kind"], "text": validated["text"]}
        if "request_id" in validated:
            event_data["request_id"] = validated["request_id"]
        return self._ring.publish("steer.accepted", event_data, surface="steer")

    def replay(
        self,
        after_epoch: int | None = None,
        after_seq: int = 0,
        *,
        surfaces: Collection[str] | None = None,
    ) -> ReplaySlice:
        return self._ring.replay(after_epoch=after_epoch, after_seq=after_seq, surfaces=surfaces)

    def wait_for_events(
        self,
        *,
        after_epoch: int | None = None,
        after_seq: int = 0,
        timeout: float | None = None,
        surfaces: Collection[str] | None = None,
    ) -> ReplaySlice:
        return self._ring.wait_for_events(
            after_epoch=after_epoch,
            after_seq=after_seq,
            timeout=timeout,
            surfaces=surfaces,
        )

    def bump_epoch(self, *, new_epoch: int | None = None) -> int:
        return self._ring.bump_epoch(new_epoch=new_epoch)


def _parse_strict_uint(raw: str, *, minimum: int = 0, label: str = "value") -> int:
    if not raw or not raw.isascii() or not raw.isdigit():
        raise WebStreamError(f"invalid {label}: {raw!r}")
    value = int(raw)
    if value < minimum:
        raise WebStreamError(f"{label} must be >= {minimum}, got {value}")
    return value


def parse_cursor(raw: str | int | None) -> tuple[int | None, int]:
    """Parse SSE `Last-Event-ID` or query cursor (`'<epoch>:<seq>'` or integer `seq`)."""
    if raw is None:
        return (None, 0)
    if isinstance(raw, bool):
        raise WebStreamError("cursor must not be a boolean")
    if isinstance(raw, int):
        if raw < 0:
            raise WebStreamError(f"seq must be >= 0, got {raw}")
        return (None, raw)
    if not isinstance(raw, str):
        raise WebStreamError(f"unsupported cursor type: {type(raw).__name__}")
    text = raw.strip()
    if not text:
        return (None, 0)
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            raise WebStreamError(f"invalid cursor format: {raw!r}")
        epoch = _parse_strict_uint(parts[0], minimum=1, label="epoch")
        seq = _parse_strict_uint(parts[1], minimum=0, label="seq")
        return (epoch, seq)
    return (None, _parse_strict_uint(text, minimum=0, label="seq"))


def format_cursor(epoch: int, seq: int) -> str:
    """Format `(epoch, seq)` cursor string."""
    if type(epoch) is not int or epoch < 1:
        raise ValueError("epoch must be an integer >= 1")
    if type(seq) is not int or seq < 0:
        raise ValueError("seq must be an integer >= 0")
    return f"{epoch}:{seq}"


def format_sse_event(event: StreamEvent) -> bytes:
    """Format a `StreamEvent` as a single UTF-8 SSE frame."""
    payload = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"))
    frame = f"id: {event.epoch}:{event.seq}\nevent: {event.kind}\ndata: {payload}\n\n"
    return frame.encode("utf-8")


def format_sse_keepalive(comment: str = "keepalive") -> bytes:
    """Format an SSE comment heartbeat frame as UTF-8 bytes."""
    if not isinstance(comment, str) or any(ch in ("\r", "\n", "\x00") for ch in comment):
        raise WebStreamError("invalid SSE keepalive comment")
    return f": {comment}\n\n".encode("utf-8")


def format_sse_retry(retry_ms: int) -> bytes:
    """Format an SSE `retry:` directive as UTF-8 bytes."""
    if type(retry_ms) is not int or retry_ms < 0:
        raise ValueError("retry_ms must be an integer >= 0")
    return f"retry: {retry_ms}\n\n".encode("utf-8")


def ws_accept_key(client_key: str) -> str:
    """Compute RFC 6455 `Sec-WebSocket-Accept` from `Sec-WebSocket-Key` (SHA-1 + Base64)."""
    if not isinstance(client_key, str):
        raise WebSocketProtocolError("client_key must be a string")
    trimmed = client_key.strip()
    if not trimmed or any(ch in ("\r", "\n", "\x00") for ch in trimmed) or not trimmed.isascii():
        raise WebSocketProtocolError("invalid Sec-WebSocket-Key")
    digest = hashlib.sha1((trimmed + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def build_ws_handshake_headers(request_headers: Mapping[str, str]) -> dict[str, str]:
    """Validate incoming HTTP upgrade headers and return RFC 6455 101 response headers."""
    lowered = {str(k).lower(): str(v).strip() for k, v in request_headers.items()}
    upgrade = lowered.get("upgrade", "").lower()
    if upgrade != "websocket":
        raise WebSocketProtocolError("missing or invalid Upgrade: websocket header")
    connection_tokens = {tok.strip().lower() for tok in lowered.get("connection", "").split(",") if tok.strip()}
    if "upgrade" not in connection_tokens:
        raise WebSocketProtocolError("missing Connection: Upgrade header")
    if lowered.get("sec-websocket-version") != "13":
        raise WebSocketProtocolError("unsupported Sec-WebSocket-Version (expected 13)")
    raw_key = lowered.get("sec-websocket-key", "")
    try:
        decoded = base64.b64decode(raw_key.encode("ascii"), validate=True)
    except Exception as exc:
        raise WebSocketProtocolError("invalid Sec-WebSocket-Key base64") from exc
    if len(decoded) != 16:
        raise WebSocketProtocolError("Sec-WebSocket-Key must decode to 16 bytes")
    return {
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Accept": ws_accept_key(raw_key),
    }


@dataclass(frozen=True, slots=True)
class WSFrame:
    """Decoded RFC 6455 WebSocket frame."""

    opcode: int
    payload: bytes
    fin: bool = True
    masked: bool = False
    rsv: int = 0

    @property
    def text(self) -> str:
        return self.payload.decode("utf-8")


def _xor_mask(data: bytes, mask_key: bytes) -> bytes:
    if not data:
        return b""
    n = len(data)
    repeated = (mask_key * ((n + 3) // 4))[:n]
    masked_int = int.from_bytes(data, "big") ^ int.from_bytes(repeated, "big")
    return masked_int.to_bytes(n, "big")


def encode_ws_frame(
    opcode: int,
    payload: bytes | bytearray | memoryview | str = b"",
    *,
    fin: bool = True,
    mask_key: bytes | None = None,
) -> bytes:
    """Encode an RFC 6455 WebSocket frame (unmasked by default, optionally masked)."""
    op = int(opcode)
    if op not in _ALLOWED_WS_OPCODES:
        raise WebSocketProtocolError(f"unsupported websocket opcode: 0x{op:x}")
    if isinstance(payload, str):
        data = payload.encode("utf-8")
    elif isinstance(payload, (bytes, bytearray, memoryview)):
        data = bytes(payload)
    else:
        raise TypeError("payload must be bytes-like or str")

    if op >= 0x8:
        if not fin:
            raise WebSocketProtocolError("websocket control frames must not be fragmented")
        if len(data) > 125:
            raise WebSocketProtocolError("websocket control frame payload exceeds 125 bytes")

    if mask_key is not None:
        if not isinstance(mask_key, (bytes, bytearray, memoryview)) or len(mask_key) != 4:
            raise WebSocketProtocolError("mask_key must be exactly 4 bytes")
        mask_bytes = bytes(mask_key)
        mask_bit = 0x80
        body = mask_bytes + _xor_mask(data, mask_bytes)
    else:
        mask_bit = 0x00
        body = data

    first_byte = (0x80 if fin else 0x00) | op
    length = len(data)
    if length <= 125:
        header = struct.pack("!BB", first_byte, mask_bit | length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", first_byte, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", first_byte, mask_bit | 127, length)
    return header + body


def encode_ws_text(text: str, *, mask_key: bytes | None = None) -> bytes:
    if not isinstance(text, str):
        raise TypeError("text must be a str")
    return encode_ws_frame(WS_OP_TEXT, text.encode("utf-8"), fin=True, mask_key=mask_key)


def encode_ws_close(code: int = 1000, reason: str = "", *, mask_key: bytes | None = None) -> bytes:
    if type(code) is not int or code < 1000 or code > 4999:
        raise WebSocketProtocolError(f"invalid websocket close code: {code!r}")
    if not isinstance(reason, str):
        raise TypeError("close reason must be a str")
    payload = struct.pack("!H", code) + reason.encode("utf-8")
    return encode_ws_frame(WS_OP_CLOSE, payload, fin=True, mask_key=mask_key)


def encode_ws_ping(payload: bytes | str = b"", *, mask_key: bytes | None = None) -> bytes:
    return encode_ws_frame(WS_OP_PING, payload, fin=True, mask_key=mask_key)


def encode_ws_pong(payload: bytes | str = b"", *, mask_key: bytes | None = None) -> bytes:
    return encode_ws_frame(WS_OP_PONG, payload, fin=True, mask_key=mask_key)


def parse_ws_close(payload: bytes) -> tuple[int | None, str]:
    """Decode RFC 6455 close frame `(status_code, reason)`."""
    if not payload:
        return (None, "")
    if len(payload) == 1:
        raise WebSocketProtocolError("invalid 1-byte close frame payload")
    (code,) = struct.unpack("!H", payload[:2])
    try:
        reason = payload[2:].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebSocketProtocolError("invalid UTF-8 in close reason") from exc
    return (code, reason)


class _BufferReader:
    """Zero-copy cursor over bytes-like buffers for uniform frame decoding."""

    def __init__(self, data: bytes | bytearray | memoryview) -> None:
        self._view = memoryview(data)
        self._pos = 0

    def read_exact(self, n: int) -> bytes:
        end = self._pos + n
        if end > len(self._view):
            raise WebSocketProtocolError("incomplete websocket frame")
        chunk = bytes(self._view[self._pos:end])
        self._pos = end
        return chunk

    @property
    def offset(self) -> int:
        return self._pos


class _StreamReader:
    """Exact-read wrapper over a binary stream tracking consumed byte count."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream
        self._pos = 0

    def read_exact(self, n: int) -> bytes:
        if n == 0:
            return b""
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            part = self._stream.read(remaining)
            if not part:
                raise WebSocketProtocolError("incomplete websocket frame from stream")
            chunks.append(part)
            remaining -= len(part)
        self._pos += n
        return b"".join(chunks)

    @property
    def offset(self) -> int:
        return self._pos


def decode_ws_frame_with_consumed(
    source: bytes | bytearray | memoryview | BinaryIO,
    *,
    max_payload_bytes: int = DEFAULT_MAX_WS_PAYLOAD_BYTES,
    require_mask: bool = False,
) -> tuple[WSFrame, int]:
    """Decode a single RFC 6455 frame and return `(WSFrame, bytes_consumed)`."""
    if type(max_payload_bytes) is not int or max_payload_bytes < 0:
        raise ValueError("max_payload_bytes must be an integer >= 0")

    if isinstance(source, (bytes, bytearray, memoryview)):
        reader: _BufferReader | _StreamReader = _BufferReader(source)
    elif hasattr(source, "read"):
        reader = _StreamReader(source)
    else:
        raise TypeError("source must be bytes-like or a binary stream with .read()")

    b1, b2 = struct.unpack("!BB", reader.read_exact(2))
    fin = bool(b1 & 0x80)
    rsv = (b1 >> 4) & 0x07
    if rsv != 0:
        raise WebSocketProtocolError(f"non-zero RSV bits are unsupported: {rsv}")
    opcode = b1 & 0x0F
    if opcode not in _ALLOWED_WS_OPCODES:
        raise WebSocketProtocolError(f"unsupported websocket opcode: 0x{opcode:x}")

    masked = bool(b2 & 0x80)
    if require_mask and not masked:
        raise WebSocketProtocolError("expected masked client websocket frame")

    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", reader.read_exact(2))
        if length < 126:
            raise WebSocketProtocolError("non-canonical 16-bit websocket payload length")
    elif length == 127:
        (length,) = struct.unpack("!Q", reader.read_exact(8))
        if length >= (1 << 63):
            raise WebSocketProtocolError("invalid 64-bit websocket payload length with MSB set")
        if length <= 0xFFFF:
            raise WebSocketProtocolError("non-canonical 64-bit websocket payload length")

    if opcode >= 0x8:
        if not fin:
            raise WebSocketProtocolError("fragmented websocket control frame")
        if length > 125:
            raise WebSocketFrameTooLarge(f"websocket control frame length {length} exceeds 125 bytes")

    if length > max_payload_bytes:
        raise WebSocketFrameTooLarge(
            f"websocket frame payload {length} bytes exceeds max_payload_bytes={max_payload_bytes}"
        )

    mask_key = reader.read_exact(4) if masked else b""
    raw_payload = reader.read_exact(length)
    payload = _xor_mask(raw_payload, mask_key) if masked else raw_payload

    if opcode == WS_OP_TEXT and fin:
        try:
            payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise WebSocketProtocolError("invalid UTF-8 in websocket text frame") from exc
    elif opcode == WS_OP_CLOSE:
        parse_ws_close(payload)

    return WSFrame(opcode=opcode, payload=payload, fin=fin, masked=masked, rsv=rsv), reader.offset


def decode_ws_frame(
    buffer_or_stream: bytes | bytearray | memoryview | BinaryIO,
    *,
    max_payload_bytes: int = DEFAULT_MAX_WS_PAYLOAD_BYTES,
    require_mask: bool = False,
) -> WSFrame:
    """Decode one RFC 6455 frame from a bytes buffer or binary stream."""
    frame, _ = decode_ws_frame_with_consumed(
        buffer_or_stream,
        max_payload_bytes=max_payload_bytes,
        require_mask=require_mask,
    )
    return frame
