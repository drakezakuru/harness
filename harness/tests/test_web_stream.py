"""Tests for `harness_remote.web_stream` (`W2-WEB-STREAM` / `S138-05`)."""

from __future__ import annotations

import base64
import io
import json
import struct
import threading

import pytest

from harness_remote.web_stream import (
    ALLOWED_WEB_SURFACES,
    WS_OP_CLOSE,
    WS_OP_PING,
    WS_OP_PONG,
    WS_OP_TEXT,
    ReplayRing,
    WebSocketFrameTooLarge,
    WebSocketProtocolError,
    WebStreamBroker,
    WebStreamError,
    WebSurfaceError,
    build_ws_handshake_headers,
    decode_ws_frame,
    decode_ws_frame_with_consumed,
    encode_ws_close,
    encode_ws_frame,
    encode_ws_ping,
    encode_ws_pong,
    encode_ws_text,
    format_cursor,
    format_sse_event,
    format_sse_keepalive,
    format_sse_retry,
    is_allowed_web_surface,
    parse_cursor,
    parse_ws_close,
    validate_steer_payload,
    validate_web_surface,
    validate_web_surfaces,
    ws_accept_key,
)


def test_allowed_web_surfaces_contract() -> None:
    assert ALLOWED_WEB_SURFACES == frozenset({"status", "review", "steer"})
    for surface in ("status", "review", "steer"):
        assert is_allowed_web_surface(surface)
        assert validate_web_surface(surface) == surface
    for forbidden in ("chat", "write", "edit", "exec", "shell", "files", ""):
        assert not is_allowed_web_surface(forbidden)
        with pytest.raises(WebSurfaceError):
            validate_web_surface(forbidden)
    assert validate_web_surfaces(None) == ALLOWED_WEB_SURFACES
    assert validate_web_surfaces(["status", "review"]) == frozenset({"status", "review"})
    with pytest.raises(WebSurfaceError):
        validate_web_surfaces(["status", "chat"])
    with pytest.raises(WebSurfaceError):
        validate_web_surfaces([])


def test_validate_steer_payload_accepts_bounded_lightweight_steer() -> None:
    minimal = validate_steer_payload({"text": "focus on failing unit tests"})
    assert minimal == {
        "surface": "steer",
        "action": "steer",
        "kind": "steer",
        "text": "focus on failing unit tests",
    }

    note = validate_steer_payload({
        "surface": "steer",
        "action": "steer",
        "kind": "note",
        "text": "only *.md",
        "request_id": "req-99",
    })
    assert note["kind"] == "note"
    assert note["request_id"] == "req-99"

    goal = validate_steer_payload({"kind": "goal", "text": "finish verification", "cycle_id": "cy-1"})
    assert goal["kind"] == "goal"
    assert goal["cycle_id"] == "cy-1"


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        {},
        {"text": "   "},
        {"text": "hi\x00there"},
        {"action": "chat", "text": "hello"},
        {"action": "write", "text": "overwrite file"},
        {"action": "exec", "text": "run command"},
        {"action": "edit", "text": "patch file"},
        {"kind": "chat", "text": "hello"},
        {"kind": "write", "text": "edit"},
        {"kind": "exec", "text": "shell"},
        {"surface": "chat", "text": "hello"},
        {"surface": "review", "text": "hello"},
        {"cmd": "exec", "text": "ls"},
        {"text": "ok", "messages": [{"role": "user", "content": "chat"}]},
        {"text": "ok", "command": "pytest"},
        {"text": "x" * 200},
    ],
)
def test_validate_steer_payload_rejects_disallowed_surfaces_and_oversize(bad_payload: object) -> None:
    with pytest.raises(WebSurfaceError):
        validate_steer_payload(bad_payload, max_bytes=100)


def test_replay_ring_monotonic_truncation_and_epoch_resync() -> None:
    ring = ReplayRing(max_events=3, initial_epoch=1)
    assert ring.epoch == 1
    assert ring.seq == 0
    assert ring.truncation_watermark == 0
    assert ring.available_from_seq == 1

    ev1 = ring.publish("status", {"step": 1})
    ev2 = ring.publish("review", {"finding": "ok"})
    ev3 = ring.publish("steer.accepted", {"text": "keep going"})
    assert [(ev1.epoch, ev1.seq), (ev2.epoch, ev2.seq), (ev3.epoch, ev3.seq)] == [(1, 1), (1, 2), (1, 3)]
    assert ring.truncation_watermark == 0
    assert ring.available_from_seq == 1

    ev4 = ring.publish("status", {"step": 2})
    ev5 = ring.publish("status", {"step": 3})
    assert [(ev4.epoch, ev4.seq), (ev5.epoch, ev5.seq)] == [(1, 4), (1, 5)]
    assert len(ring) == 3
    assert ring.truncation_watermark == 2
    assert ring.available_from_seq == 3

    # Exact boundary: after_seq == truncation_watermark has no gap.
    exact = ring.replay(after_epoch=1, after_seq=2)
    assert not exact.truncated
    assert not exact.resync_required
    assert exact.control_event is None
    assert [e.seq for e in exact.events] == [3, 4, 5]

    # Missed seq 2 -> truncated + resync_required control event.
    stale = ring.replay(after_epoch=1, after_seq=1)
    assert stale.truncated is True
    assert stale.resync_required is True
    assert stale.truncation_watermark == 2
    assert stale.available_from_seq == 3
    assert stale.control_event is not None
    assert stale.control_event.kind == "truncated"
    assert stale.control_event.data["epoch"] == 1
    assert stale.control_event.data["seq"] == 5
    assert stale.control_event.data["truncation_watermark"] == 2
    assert stale.control_event.data["available_from_seq"] == 3
    assert [e.seq for e in stale.events] == [3, 4, 5]

    # Surface filter keeps only requested allowed surfaces.
    only_status = ring.replay(after_epoch=1, after_seq=2, surfaces={"status"})
    assert [e.seq for e in only_status.events] == [4, 5]

    # Reject forbidden surface on publish and replay.
    with pytest.raises(WebSurfaceError):
        ring.publish("chat.message", {"text": "hi"})
    with pytest.raises(WebSurfaceError):
        ring.replay(surfaces={"chat"})

    # Bump epoch -> resets seq/watermark and triggers resync_required for old epoch cursors.
    new_epoch = ring.bump_epoch()
    assert new_epoch == 2
    assert ring.seq == 0
    assert ring.truncation_watermark == 0
    ev_e2 = ring.publish("status", {"restarted": True})
    assert (ev_e2.epoch, ev_e2.seq) == (2, 1)

    mismatch = ring.replay(after_epoch=1, after_seq=5)
    assert mismatch.resync_required is True
    assert mismatch.control_event is not None
    assert mismatch.control_event.kind == "resync_required"
    assert mismatch.control_event.data["epoch"] == 2
    assert mismatch.control_event.data["seq"] == 1
    assert mismatch.control_event.data["truncation_watermark"] == 0
    assert mismatch.control_event.data["available_from_seq"] == 1
    assert [e.cursor for e in mismatch.events] == ["2:1"]


def test_replay_ring_thread_safety_subscribers_and_wait() -> None:
    ring = ReplayRing(max_events=64)
    seen_callback: list[str] = []
    unsub = ring.subscribe(lambda ev: seen_callback.append(ev.cursor))

    ready = threading.Event()
    wait_result: list[tuple[int, ...]] = []

    def waiter() -> None:
        ready.set()
        sl = ring.wait_for_events(after_epoch=1, after_seq=0, timeout=2.0)
        wait_result.append(tuple(e.seq for e in sl.events))

    thread = threading.Thread(target=waiter)
    thread.start()
    assert ready.wait(timeout=1.0)
    ring.publish("status", {"n": 1})
    thread.join(timeout=2.0)
    assert wait_result == [(1,)]
    assert seen_callback == ["1:1"]

    assert unsub() is None
    assert ring.unsubscribe(lambda _: None) is False
    ring.publish("status", {"n": 2})
    assert seen_callback == ["1:1"]

    # Concurrent publishers keep monotonic unique seqs.
    def worker(worker_id: int) -> None:
        for i in range(20):
            ring.publish("status", {"w": worker_id, "i": i})

    workers = [threading.Thread(target=worker, args=(w,)) for w in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(timeout=3.0)
    assert ring.seq == 82
    sl = ring.replay(after_epoch=1, after_seq=18)
    assert [e.seq for e in sl.events] == list(range(19, 83))


def test_replay_ring_wait_wakes_on_bump_epoch() -> None:
    ring = ReplayRing(max_events=8)
    ring.publish("status", {"step": 1})
    started = threading.Event()
    results: list[bool] = []

    def waiter() -> None:
        started.set()
        sl = ring.wait_for_events(after_epoch=1, after_seq=1, timeout=2.0)
        results.append(sl.resync_required)

    t = threading.Thread(target=waiter)
    t.start()
    assert started.wait(timeout=1.0)
    ring.bump_epoch()
    t.join(timeout=2.0)
    assert results == [True]


def test_web_stream_broker_integrates_steer_and_surfaces() -> None:
    received: list[dict[str, object]] = []
    broker = WebStreamBroker(max_events=8, max_steer_bytes=256, on_steer=received.append)
    s_ev = broker.publish_status({"phase": "running"})
    r_ev = broker.publish_review({"verdict": "ok"})
    st_ev = broker.submit_steer({"kind": "note", "text": "check docs", "request_id": "r-1"})
    assert [s_ev.surface, r_ev.surface, st_ev.surface] == ["status", "review", "steer"]
    assert received == [{"surface": "steer", "action": "steer", "kind": "note", "text": "check docs", "request_id": "r-1"}]
    with pytest.raises(WebSurfaceError):
        broker.submit_steer({"action": "chat", "text": "hi"})


def test_sse_cursor_and_formatting() -> None:
    assert parse_cursor(None) == (None, 0)
    assert parse_cursor("") == (None, 0)
    assert parse_cursor("42") == (None, 42)
    assert parse_cursor(42) == (None, 42)
    assert parse_cursor("3:17") == (3, 17)
    assert format_cursor(3, 17) == "3:17"

    for bad in ("-1", "0:1", "1:2:3", "abc", "1:abc", True, -5):
        with pytest.raises(WebStreamError):
            parse_cursor(bad)  # type: ignore[arg-type]

    ring = ReplayRing(max_events=8, initial_epoch=2)
    ev = ring.publish("review.note", {"message": "проверка ✓", "count": 3})
    raw = format_sse_event(ev)
    assert isinstance(raw, bytes)
    text = raw.decode("utf-8")
    assert text.startswith("id: 2:1\nevent: review.note\ndata: ")
    assert text.endswith("\n\n")
    data_line = text.splitlines()[2]
    assert data_line.startswith("data: ")
    decoded = json.loads(data_line[6:])
    assert decoded["epoch"] == 2
    assert decoded["seq"] == 1
    assert decoded["cursor"] == "2:1"
    assert decoded["surface"] == "review"
    assert decoded["kind"] == "review.note"
    assert decoded["data"] == {"message": "проверка ✓", "count": 3}

    assert format_sse_keepalive() == b": keepalive\n\n"
    assert format_sse_retry(1500) == b"retry: 1500\n\n"
    with pytest.raises(WebStreamError):
        format_sse_keepalive("bad\ncomment")


def test_ws_accept_key_and_handshake_rfc6455() -> None:
    # Official RFC 6455 Section 1.3 test vector.
    assert ws_accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="

    headers = build_ws_handshake_headers({
        "Host": "127.0.0.1:8080",
        "Upgrade": "websocket",
        "Connection": "keep-alive, Upgrade",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Sec-WebSocket-Version": "13",
    })
    assert headers == {
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Accept": "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
    }

    bad_key = base64.b64encode(b"short").decode("ascii")
    with pytest.raises(WebSocketProtocolError):
        build_ws_handshake_headers({
            "Upgrade": "websocket",
            "Connection": "Upgrade",
            "Sec-WebSocket-Key": bad_key,
            "Sec-WebSocket-Version": "13",
        })


def test_ws_frame_roundtrip_control_and_unmasking() -> None:
    # Unmasked text frame (server -> client)
    raw_text = encode_ws_text("привет status")
    decoded = decode_ws_frame(raw_text)
    assert decoded.opcode == WS_OP_TEXT
    assert decoded.fin is True
    assert decoded.masked is False
    assert decoded.text == "привет status"

    # Masked client frames across small (<126), medium (126..65535), and large (>65535) lengths.
    mask = b"\x37\xfa\x21\x3d"
    for size in (0, 5, 125, 126, 512, 70000):
        payload = ("a" * size).encode("utf-8")
        wire = encode_ws_frame(WS_OP_TEXT, payload, mask_key=mask)
        frame = decode_ws_frame(io.BytesIO(wire), max_payload_bytes=100_000, require_mask=True)
        assert frame.opcode == WS_OP_TEXT
        assert frame.masked is True
        assert frame.payload == payload

    # Control frames: close, ping, pong (including masked client stream).
    close_wire = encode_ws_close(1000, "done", mask_key=mask)
    close_frame = decode_ws_frame(close_wire, require_mask=True)
    assert close_frame.opcode == WS_OP_CLOSE
    assert parse_ws_close(close_frame.payload) == (1000, "done")

    ping_wire = encode_ws_ping(b"hb", mask_key=mask)
    ping_frame = decode_ws_frame(ping_wire, require_mask=True)
    assert ping_frame.opcode == WS_OP_PING
    assert ping_frame.payload == b"hb"

    pong_wire = encode_ws_pong(b"hb")
    pong_frame = decode_ws_frame(pong_wire)
    assert pong_frame.opcode == WS_OP_PONG
    assert pong_frame.payload == b"hb"

    # Multi-frame stream consumption + partial reads.
    class TrickleStream(io.RawIOBase):
        def __init__(self, data: bytes) -> None:
            self._data = data
            self._pos = 0

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            if self._pos >= len(self._data):
                return b""
            step = 1 if size < 0 else min(2, size)
            chunk = self._data[self._pos:self._pos + step]
            self._pos += len(chunk)
            return chunk

    combined = encode_ws_text("first") + encode_ws_text("second")
    f1, consumed = decode_ws_frame_with_consumed(combined)
    f2, consumed2 = decode_ws_frame_with_consumed(combined[consumed:])
    assert (f1.text, f2.text, consumed + consumed2) == ("first", "second", len(combined))

    trickle = TrickleStream(combined)
    assert decode_ws_frame(trickle).text == "first"
    assert decode_ws_frame(trickle).text == "second"


def test_ws_frame_rejects_oversize_and_protocol_violations() -> None:
    oversize_wire = encode_ws_text("x" * 200)
    with pytest.raises(WebSocketFrameTooLarge):
        decode_ws_frame(oversize_wire, max_payload_bytes=100)

    # Header claiming 100 MB payload with no body must reject immediately before reading payload.
    fake_huge_header = struct.pack("!BBQ", 0x81, 127, 100_000_000)
    with pytest.raises(WebSocketFrameTooLarge):
        decode_ws_frame(fake_huge_header, max_payload_bytes=65536)

    # Unmasked frame rejected when require_mask=True.
    with pytest.raises(WebSocketProtocolError):
        decode_ws_frame(encode_ws_text("hi"), require_mask=True)

    # Non-zero RSV bits rejected.
    rsv_frame = bytes([0xC1, 0x02]) + b"hi"
    with pytest.raises(WebSocketProtocolError):
        decode_ws_frame(rsv_frame)

    # Fragmented control frame rejected.
    frag_ping = bytes([0x09, 0x00])
    with pytest.raises(WebSocketProtocolError):
        decode_ws_frame(frag_ping)

    # Oversize control frame (>125 bytes) rejected.
    big_ping = bytes([0x89, 126]) + struct.pack("!H", 126) + b"x" * 126
    with pytest.raises(WebSocketFrameTooLarge):
        decode_ws_frame(big_ping)

    # Invalid UTF-8 text frame rejected.
    bad_utf8 = encode_ws_frame(WS_OP_TEXT, b"\xff\xfe")
    with pytest.raises(WebSocketProtocolError):
        decode_ws_frame(bad_utf8)

    # Invalid 1-byte close frame rejected.
    bad_close = encode_ws_frame(WS_OP_CLOSE, b"\x03")
    with pytest.raises(WebSocketProtocolError):
        decode_ws_frame(bad_close)
