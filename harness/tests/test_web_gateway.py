"""Integration tests for `harness_remote.web_gateway` and `sqwidix web` (`S138-05` + `S138-06`)."""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import socket
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from harness_remote import web_gateway as web_gateway_module
from harness_remote.web_auth import WebAuthConfigError
from harness_remote.web_gateway import WEB_CAPABILITIES, WebGatewayServer, build_web_gateway
from harness_remote.web_stream import (
    WS_OP_CLOSE,
    WS_OP_PING,
    WS_OP_PONG,
    WS_OP_TEXT,
    WebStreamBroker,
    decode_ws_frame_with_consumed,
    encode_ws_close,
    encode_ws_ping,
    encode_ws_text,
    parse_ws_close,
    ws_accept_key,
)
from sqwidix import cli
import sqwidix.safety as safety_module
from sqwidix.steer_store import LocalSteerTransport, SteerStore
from sqwidix.summary_cards import SUMMARY_CARD_FILENAME, card_to_json

CORE_SRC = Path(__file__).resolve().parents[1] / "src"
REMOTE_SRC = Path(__file__).resolve().parents[2] / "harness-remote" / "src"
_FAKE_SECRET_MARKER = "".join(("sk", "-", "abcdefghijklmnop123456"))


def _cookie_value_from_headers(headers: Any, name: str = "sqwidix_web_session") -> tuple[str, str]:
    raw_headers = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else []
    assert raw_headers, "missing Set-Cookie header"
    for raw in raw_headers:
        jar = SimpleCookie()
        jar.load(raw)
        if name in jar:
            return jar[name].value, raw
    raise AssertionError(f"cookie {name!r} not found in {raw_headers!r}")


def _http_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, Any, bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, resp.headers, data
    finally:
        conn.close()


def _bootstrap_cookie(gw: WebGatewayServer, *, extra_headers: dict[str, str] | None = None) -> tuple[str, str]:
    token = gw.issue_bootstrap_token()
    req_headers = {"Host": f"{gw.bind_host}:{gw.port}"}
    if extra_headers:
        req_headers.update(extra_headers)
    status, headers, _ = _http_request(
        gw.bind_host,
        gw.port,
        "GET",
        f"/?token={token}",
        headers=req_headers,
    )
    assert status == 302
    assert headers.get("Location") == "/"
    assert headers.get("Cache-Control") == "no-store"
    cookie_val, raw_set_cookie = _cookie_value_from_headers(headers)
    assert "HttpOnly" in raw_set_cookie
    assert "SameSite=Lax" in raw_set_cookie
    return cookie_val, raw_set_cookie


def _read_sse_events(resp: http.client.HTTPResponse, count: int) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    cur_id: str | None = None
    cur_event: str | None = None
    data_lines: list[str] = []

    while len(events) < count:
        raw_line = resp.fp.readline()
        if not raw_line:
            break
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if line == "":
            if data_lines:
                payload = json.loads("\n".join(data_lines))
                events.append({
                    "id": cur_id,
                    "event": cur_event,
                    "data": payload,
                })
                cur_id = None
                cur_event = None
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return events


class _RawWSClient:
    """Minimal raw TCP RFC 6455 client for end-to-end socket verification."""

    def __init__(self, host: str, port: int, path: str, headers: dict[str, str]) -> None:
        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.buf = bytearray()
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host}:{port}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        for k, v in headers.items():
            req_lines.append(f"{k}: {v}")
        req_lines.extend(["", ""])
        self.sock.sendall("\r\n".join(req_lines).encode("ascii"))

        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AssertionError("connection closed before handshake completed")
            self.buf.extend(chunk)
        head_end = self.buf.index(b"\r\n\r\n")
        raw_head = bytes(self.buf[:head_end]).decode("iso-8859-1")
        del self.buf[: head_end + 4]
        lines = raw_head.split("\r\n")
        self.status_line = lines[0]
        self.response_headers: dict[str, str] = {}
        for line in lines[1:]:
            k, _, v = line.partition(":")
            self.response_headers[k.strip().lower()] = v.strip()
        self.expected_accept = ws_accept_key(ws_key)

    def recv_frame(self):
        while True:
            if self.buf:
                try:
                    frame, consumed = decode_ws_frame_with_consumed(bytes(self.buf))
                    del self.buf[:consumed]
                    return frame
                except Exception:
                    pass
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError("websocket closed by peer")
            self.buf.extend(chunk)

    def send_text(self, text: str) -> None:
        self.sock.sendall(encode_ws_text(text, mask_key=os.urandom(4)))

    def send_ping(self, payload: bytes = b"ping") -> None:
        self.sock.sendall(encode_ws_ping(payload, mask_key=os.urandom(4)))

    def send_close(self, code: int = 1000, reason: str = "bye") -> None:
        self.sock.sendall(encode_ws_close(code, reason, mask_key=os.urandom(4)))

    def close(self) -> None:
        self.sock.close()


def test_wildcard_bind_rejected_before_opening_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    bind_calls: list[Any] = []
    orig_bind = socket.socket.bind

    def _spy_bind(self, address):
        bind_calls.append(address)
        return orig_bind(self, address)

    monkeypatch.setattr(socket.socket, "bind", _spy_bind)

    for bad_host in ("0.0.0.0", "::", "[::]", "*"):
        with pytest.raises(WebAuthConfigError):
            build_web_gateway(host=bad_host, allow_non_loopback=True)

    with pytest.raises(WebAuthConfigError):
        build_web_gateway(host="192.168.10.20", allow_non_loopback=False)

    assert bind_calls == []


def test_auth_bootstrap_cookie_csp_and_https_secure_flag(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions" / "s-web-1"
    session_dir.mkdir(parents=True)
    card_json = card_to_json({
        "version": 1,
        "session": "s-web-1",
        "status": "finish",
        "summary": "Check <script>alert(1)</script> escaping",
        "changes": ["updated module.py"],
        "evidence": ["pytest ok"],
        "limitations": [],
        "assumptions": [],
        "kpis": [],
    })
    (session_dir / SUMMARY_CARD_FILENAME).write_text(card_json, encoding="utf-8")

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-web-1",
        session_dir=session_dir,
        trusted_proxies=("127.0.0.1",),
        signing_key=os.urandom(32),
    ) as gw:
        host_hdr = f"{gw.bind_host}:{gw.port}"
        origin_hdr = f"http://{host_hdr}"

        # Unauthenticated requests must receive 401.
        for method, path, hdrs in (
            ("GET", "/", {"Host": host_hdr}),
            ("GET", "/api/status", {"Host": host_hdr}),
            ("GET", "/api/review", {"Host": host_hdr}),
            ("GET", "/api/stream", {"Host": host_hdr}),
            ("POST", "/api/steer", {"Host": host_hdr, "Origin": origin_hdr}),
            ("POST", "/api/pair/create", {"Host": host_hdr, "Origin": origin_hdr}),
        ):
            status, _, _ = _http_request(gw.bind_host, gw.port, method, path, headers=hdrs)
            assert status == 401, (method, path, status)

        # Exchange bootstrap token once -> 302 redirect scrubbing URL + signed HttpOnly cookie.
        tok = gw.issue_bootstrap_token()
        st, hdrs, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            f"/?token={tok}",
            headers={"Host": host_hdr},
        )
        assert st == 302
        assert hdrs.get("Location") == "/"
        assert hdrs.get("Cache-Control") == "no-store"
        cookie_val, raw_set_cookie = _cookie_value_from_headers(hdrs)
        assert "HttpOnly" in raw_set_cookie
        assert "SameSite=Lax" in raw_set_cookie
        assert "Secure" not in raw_set_cookie

        # Bootstrap token cannot be reused.
        st_reuse, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            f"/?token={tok}",
            headers={"Host": host_hdr},
        )
        assert st_reuse == 401

        # Trusted proxy X-Forwarded-Proto: https adds Secure flag on cookie.
        _, secure_raw_cookie = _bootstrap_cookie(gw, extra_headers={"X-Forwarded-Proto": "https"})
        assert "Secure" in secure_raw_cookie
        assert "HttpOnly" in secure_raw_cookie
        assert "SameSite=Lax" in secure_raw_cookie

        # GET / returns passive CSP HTML with escaped summary card and no scripts.
        st_home, hdrs_home, body_home = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/",
            headers={"Host": host_hdr, "Cookie": f"sqwidix_web_session={cookie_val}"},
        )
        assert st_home == 200
        csp = hdrs_home.get("Content-Security-Policy", "")
        assert "default-src 'none'" in csp
        assert "script-src 'none'" in csp
        assert hdrs_home.get("Cache-Control") == "no-store"
        html_text = body_home.decode("utf-8")
        assert "<script>" not in html_text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text

        # GET /api/status returns epoch, seq, watermark, and allowed capabilities.
        st_status, _, body_status = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/status",
            headers={"Host": host_hdr, "Cookie": f"sqwidix_web_session={cookie_val}"},
        )
        assert st_status == 200
        status_json = json.loads(body_status.decode("utf-8"))
        assert status_json["session_id"] == "s-web-1"
        assert status_json["epoch"] == 1
        assert status_json["seq"] == 0
        assert status_json["truncation_watermark"] == 0
        assert status_json["capabilities"] == list(WEB_CAPABILITIES)

        # GET /api/review returns summary card JSON.
        st_rev, _, body_rev = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/review",
            headers={"Host": host_hdr, "Cookie": f"sqwidix_web_session={cookie_val}"},
        )
        assert st_rev == 200
        rev_json = json.loads(body_rev.decode("utf-8"))
        assert rev_json["summary_card"]["session"] == "s-web-1"
        assert rev_json["summary_card"]["changes"] == ["updated module.py"]


def test_pairing_second_browser_and_rate_limit(tmp_path: Path) -> None:
    pairing_file = tmp_path / "pairing.json"
    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        pairing_storage_path=pairing_file,
        pairing_max_attempts=3,
        pairing_lockout_seconds=30.0,
    ) as gw:
        host_hdr = f"{gw.bind_host}:{gw.port}"
        origin_hdr = f"http://{host_hdr}"
        cookie1, _ = _bootstrap_cookie(gw)

        # Browser 1 creates a pairing code.
        st_create, _, body_create = _http_request(
            gw.bind_host,
            gw.port,
            "POST",
            "/api/pair/create",
            headers={
                "Host": host_hdr,
                "Origin": origin_hdr,
                "Cookie": f"sqwidix_web_session={cookie1}",
                "Content-Type": "application/json",
            },
            body=json.dumps({"label": "tablet"}).encode("utf-8"),
        )
        assert st_create == 200
        code = json.loads(body_create.decode("utf-8"))["code"]
        assert pairing_file.is_file()
        assert (pairing_file.stat().st_mode & 0o777) == 0o600

        # Browser 2 redeems pairing code and receives its own signed cookie.
        st_redeem, hdrs_redeem, body_redeem = _http_request(
            gw.bind_host,
            gw.port,
            "POST",
            "/api/pair/redeem",
            headers={
                "Host": host_hdr,
                "Origin": origin_hdr,
                "Content-Type": "application/json",
            },
            body=json.dumps({"code": code}).encode("utf-8"),
        )
        assert st_redeem == 200
        assert hdrs_redeem.get("Cache-Control") == "no-store"
        assert json.loads(body_redeem.decode("utf-8"))["subject"] == "paired_browser"
        cookie2, raw2 = _cookie_value_from_headers(hdrs_redeem)
        assert cookie2 != cookie1
        assert "HttpOnly" in raw2
        assert "SameSite=Lax" in raw2

        # Browser 2 can authenticate using its paired cookie.
        st2, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/status",
            headers={"Host": host_hdr, "Cookie": f"sqwidix_web_session={cookie2}"},
        )
        assert st2 == 200

        # Repeated wrong codes trigger rate_limited (429).
        statuses: list[int] = []
        for _ in range(3):
            st_bad, _, _ = _http_request(
                gw.bind_host,
                gw.port,
                "POST",
                "/api/pair/redeem",
                headers={
                    "Host": host_hdr,
                    "Origin": origin_hdr,
                    "Content-Type": "application/json",
                },
                body=json.dumps({"code": "WRNG-CODE"}).encode("utf-8"),
            )
            statuses.append(st_bad)
        assert statuses == [401, 401, 429]


def test_host_origin_fence_and_forbidden_surfaces(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions" / "s-fence"
    store = SteerStore(session_dir)
    transport = LocalSteerTransport(store)

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-fence",
        steer_handler=transport,
    ) as gw:
        host_hdr = f"{gw.bind_host}:{gw.port}"
        origin_hdr = f"http://{host_hdr}"
        cookie_val, _ = _bootstrap_cookie(gw)
        auth_headers = {
            "Host": host_hdr,
            "Origin": origin_hdr,
            "Cookie": f"sqwidix_web_session={cookie_val}",
            "Content-Type": "application/json",
        }

        # Foreign Host header -> 403.
        st_bad_host, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/status",
            headers={"Host": f"evil.invalid:{gw.port}", "Cookie": f"sqwidix_web_session={cookie_val}"},
        )
        assert st_bad_host == 403

        # Foreign Origin or Origin: null -> 403.
        for bad_origin in ("null", f"http://evil.invalid:{gw.port}", "https://evil.invalid"):
            st_bad_origin, _, _ = _http_request(
                gw.bind_host,
                gw.port,
                "POST",
                "/api/steer",
                headers={
                    "Host": host_hdr,
                    "Origin": bad_origin,
                    "Cookie": f"sqwidix_web_session={cookie_val}",
                    "Content-Type": "application/json",
                },
                body=json.dumps({"text": "focus tests"}).encode("utf-8"),
            )
            assert st_bad_origin == 403

        # Missing Origin on POST -> 403.
        st_no_origin, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "POST",
            "/api/steer",
            headers={
                "Host": host_hdr,
                "Cookie": f"sqwidix_web_session={cookie_val}",
                "Content-Type": "application/json",
            },
            body=json.dumps({"text": "focus tests"}).encode("utf-8"),
        )
        assert st_no_origin == 403

        # Chat / write / exec routes are blocked with 403/404.
        for forbidden_path in ("/api/chat", "/api/write", "/api/exec", "/api/files/write"):
            st_forb, _, _ = _http_request(
                gw.bind_host,
                gw.port,
                "POST",
                forbidden_path,
                headers=auth_headers,
                body=b"{}",
            )
            assert st_forb in (403, 404)

        # Chat / write / exec payloads on /api/steer are rejected with 400/403.
        for bad_payload in (
            {"action": "chat", "text": "hello"},
            {"action": "write", "text": "overwrite"},
            {"cmd": "exec", "text": "uname -a"},
        ):
            st_bad_steer, _, _ = _http_request(
                gw.bind_host,
                gw.port,
                "POST",
                "/api/steer",
                headers=auth_headers,
                body=json.dumps(bad_payload).encode("utf-8"),
            )
            assert st_bad_steer in (400, 403)

        # Valid lightweight steer is accepted, stored in SteerStore, and published on broker.
        st_ok, _, body_ok = _http_request(
            gw.bind_host,
            gw.port,
            "POST",
            "/api/steer",
            headers=auth_headers,
            body=json.dumps({"kind": "note", "text": "prioritize unit tests", "request_id": "st-1"}).encode("utf-8"),
        )
        assert st_ok == 200
        steer_resp = json.loads(body_ok.decode("utf-8"))
        assert steer_resp["accepted"] is True
        assert steer_resp["cursor"] == "1:1"
        pending = store.pending()
        assert len(pending) == 1
        assert pending[0].override_id == "st-1"
        assert pending[0].text == "prioritize unit tests"


def test_sse_live_stream_replay_truncation_and_epoch_resync() -> None:
    broker = WebStreamBroker(max_events=3)
    with build_web_gateway(host="127.0.0.1", port=0, broker=broker, sse_keepalive_seconds=1.0) as gw:
        host_hdr = f"{gw.bind_host}:{gw.port}"
        cookie_val, _ = _bootstrap_cookie(gw)
        base_headers = {"Host": host_hdr, "Cookie": f"sqwidix_web_session={cookie_val}"}

        broker.publish_status({"step": 1})
        broker.publish_review({"verdict": "ok"})

        # 1. Read initial replay + 1 live event.
        conn = http.client.HTTPConnection(gw.bind_host, gw.port, timeout=5.0)
        try:
            conn.request("GET", "/api/stream", headers=base_headers)
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in resp.headers.get("Content-Type", "")

            initial = _read_sse_events(resp, 2)
            assert [ev["id"] for ev in initial] == ["1:1", "1:2"]
            assert [ev["event"] for ev in initial] == ["status", "review"]

            broker.publish_status({"step": 2})
            live = _read_sse_events(resp, 1)
            assert len(live) == 1
            assert live[0]["id"] == "1:3"
            assert live[0]["data"]["data"] == {"step": 2}
        finally:
            conn.close()

        # 2. Reconnect with Last-Event-ID: 1:1 -> replay only 1:2, 1:3.
        conn2 = http.client.HTTPConnection(gw.bind_host, gw.port, timeout=5.0)
        try:
            conn2.request("GET", "/api/stream", headers={**base_headers, "Last-Event-ID": "1:1"})
            resp2 = conn2.getresponse()
            assert resp2.status == 200
            replayed = _read_sse_events(resp2, 2)
            assert [ev["id"] for ev in replayed] == ["1:2", "1:3"]
        finally:
            conn2.close()

        # 3. Evict older events so Last-Event-ID: 1:1 triggers truncated/resync_required.
        broker.publish_status({"step": 3})
        broker.publish_status({"step": 4})  # ring capacity 3 -> evicts 1:1 and 1:2; watermark = 2
        conn3 = http.client.HTTPConnection(gw.bind_host, gw.port, timeout=5.0)
        try:
            conn3.request("GET", "/api/stream", headers={**base_headers, "Last-Event-ID": "1:1"})
            resp3 = conn3.getresponse()
            assert resp3.status == 200
            evs3 = _read_sse_events(resp3, 4)
            assert evs3[0]["event"] == "truncated"
            assert evs3[0]["data"]["data"]["truncated"] is True
            assert evs3[0]["data"]["data"]["resync_required"] is True
            assert [ev["id"] for ev in evs3[1:]] == ["1:3", "1:4", "1:5"]
        finally:
            conn3.close()

        # 4. Epoch bump triggers explicit resync_required.
        broker.bump_epoch()
        broker.publish_status({"restarted": True})
        conn4 = http.client.HTTPConnection(gw.bind_host, gw.port, timeout=5.0)
        try:
            conn4.request("GET", "/api/stream", headers={**base_headers, "Last-Event-ID": "1:5"})
            resp4 = conn4.getresponse()
            assert resp4.status == 200
            evs4 = _read_sse_events(resp4, 2)
            assert evs4[0]["event"] == "resync_required"
            assert evs4[0]["data"]["data"]["resync_required"] is True
            assert evs4[1]["id"] == "2:1"
        finally:
            conn4.close()


def test_websocket_rfc6455_replay_live_steer_and_rejections(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions" / "s-ws"
    store = SteerStore(session_dir)
    broker = WebStreamBroker(max_events=16)

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-ws",
        broker=broker,
        steer_handler=LocalSteerTransport(store),
    ) as gw:
        host_hdr = f"{gw.bind_host}:{gw.port}"
        origin_hdr = f"http://{host_hdr}"
        cookie_val, _ = _bootstrap_cookie(gw)

        # Origin: null on WebSocket upgrade must be rejected with 403.
        st_bad_ws, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/ws",
            headers={
                "Host": host_hdr,
                "Origin": "null",
                "Cookie": f"sqwidix_web_session={cookie_val}",
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode("ascii"),
                "Sec-WebSocket-Version": "13",
            },
        )
        assert st_bad_ws == 403

        broker.publish_status({"step": 1})
        broker.publish_review({"summary": "clean"})

        ws = _RawWSClient(
            gw.bind_host,
            gw.port,
            "/api/ws?after=1:1",
            headers={
                "Origin": origin_hdr,
                "Cookie": f"sqwidix_web_session={cookie_val}",
            },
        )
        try:
            assert ws.status_line.startswith("HTTP/1.1 101")
            assert ws.response_headers.get("upgrade", "").lower() == "websocket"
            assert ws.response_headers.get("sec-websocket-accept") == ws.expected_accept

            # Initial replay after 1:1 -> 1:2 review event.
            f_replay = ws.recv_frame()
            assert f_replay.opcode == WS_OP_TEXT
            replay_obj = json.loads(f_replay.text)
            assert replay_obj["cursor"] == "1:2"
            assert replay_obj["surface"] == "review"

            # Live event pushed over WS.
            broker.publish_status({"step": 2})
            f_live = ws.recv_frame()
            assert f_live.opcode == WS_OP_TEXT
            live_obj = json.loads(f_live.text)
            assert live_obj["cursor"] == "1:3"
            assert live_obj["data"] == {"step": 2}

            # Ping -> Pong.
            ws.send_ping(b"hb-check")
            f_pong = ws.recv_frame()
            assert f_pong.opcode == WS_OP_PONG
            assert f_pong.payload == b"hb-check"

            # Valid steer -> confirmation ack + delivered to SteerStore.
            ws.send_text(json.dumps({"kind": "goal", "text": "verify ws steer", "request_id": "ws-1"}))
            f_ack = ws.recv_frame()
            assert f_ack.opcode == WS_OP_TEXT
            ack_obj = json.loads(f_ack.text)
            assert ack_obj["ok"] is True
            assert ack_obj["accepted"] is True
            assert ack_obj["cursor"] == "1:4"
            assert store.pending()[0].override_id == "ws-1"

            # Disallowed chat/write over WS -> error frame, not accepted.
            for forbidden in ({"action": "chat", "text": "hi"}, {"action": "write", "text": "edit"}):
                ws.send_text(json.dumps(forbidden))
                f_err = ws.recv_frame()
                err_obj = json.loads(f_err.text)
                assert err_obj["ok"] is False
                assert err_obj["accepted"] is False
                assert err_obj["code"] == "disallowed_surface"

            # Clean close handshake.
            ws.send_close(1000, "done")
            f_close = ws.recv_frame()
            assert f_close.opcode == WS_OP_CLOSE
            assert parse_ws_close(f_close.payload)[0] == 1000
        finally:
            ws.close()


def test_cli_web_refuses_wildcard_and_supports_once_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bind_calls: list[Any] = []
    orig_bind = socket.socket.bind

    def _spy_bind(self, address):
        bind_calls.append(address)
        return orig_bind(self, address)

    monkeypatch.setattr(socket.socket, "bind", _spy_bind)

    out_bad, err_bad = io.StringIO(), io.StringIO()
    rc_bad = cli.main(["web", "--host", "0.0.0.0", "--json"], stdout=out_bad, stderr=err_bad, environ={})
    assert rc_bad != 0
    assert bind_calls == []
    assert "wildcard" in err_bad.getvalue().lower() or "forbidden" in err_bad.getvalue().lower()
    err_payload = json.loads(out_bad.getvalue())
    assert err_payload["type"] == "error"

    pairing_path = tmp_path / "cli-pairing.json"
    out_ok, err_ok = io.StringIO(), io.StringIO()
    rc_ok = cli.main(
        [
            "web",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--pairing-store",
            str(pairing_path),
            "--once-info",
            "--json",
        ],
        stdout=out_ok,
        stderr=err_ok,
        environ={},
    )
    assert rc_ok == 0, err_ok.getvalue()
    info = json.loads(out_ok.getvalue())
    assert info["type"] == "web.gateway"
    assert info["host"] == "127.0.0.1"
    assert info["port"] > 0
    assert info["capabilities"] == list(WEB_CAPABILITIES)
    assert info["once"] is True
    parsed_boot = urlsplit(info["bootstrap_url"])
    assert "token" in parse_qs(parsed_boot.query)

    # Also verify subprocess entrypoint with --host 0.0.0.0 fails cleanly without hanging.
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{CORE_SRC}{os.pathsep}{REMOTE_SRC}"
    env.pop("PYTHONHOME", None)
    proc = subprocess.run(
        [sys.executable, "-m", "sqwidix.cli", "web", "--host", "0.0.0.0"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode != 0


def _status_get(
    gw: WebGatewayServer,
    cookie_val: str,
    query: str = "",
    *,
    method: str = "GET",
) -> tuple[int, Any, bytes]:
    path = "/api/status" + query
    return _http_request(
        gw.bind_host,
        gw.port,
        method,
        path,
        headers={
            "Host": f"{gw.bind_host}:{gw.port}",
            "Cookie": f"sqwidix_web_session={cookie_val}",
        },
    )


def _assert_utc_iso(value: Any) -> datetime:
    assert isinstance(value, str) and value.endswith("Z"), value
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    assert parsed.tzinfo is not None
    return parsed


def test_status_observed_view_is_additive_and_legacy_default_unchanged(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions" / "s-observed"
    session_dir.mkdir(parents=True)
    handoff = {
        "schema_version": 1,
        "status": "finished",
        "outcome": "completed",
        "stop_reason": "finish",
        "steps": 4,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    (session_dir / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-observed",
        session_dir=session_dir,
    ) as gw:
        # Existing auth guard still precedes status-view handling.
        st_unauth, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/status?view=observed",
            headers={"Host": f"{gw.bind_host}:{gw.port}"},
        )
        assert st_unauth == 401
        st_bad_host, _, _ = _http_request(
            gw.bind_host,
            gw.port,
            "GET",
            "/api/status?view=observed",
            headers={"Host": f"evil.invalid:{gw.port}"},
        )
        assert st_bad_host == 403

        cookie_val, _ = _bootstrap_cookie(gw)
        st_legacy, _, body_legacy = _status_get(gw, cookie_val)
        assert st_legacy == 200
        legacy = json.loads(body_legacy.decode("utf-8"))
        assert legacy["session_id"] == "s-observed"
        assert legacy["state"] == "finished"
        assert legacy["stop_reason"] == "finish"
        assert legacy["steps"] == 4
        assert legacy["capabilities"] == list(WEB_CAPABILITIES)
        additive = {"schema", "observed_at", "freshness", "observation", "error"}
        assert not additive.intersection(legacy)

        st_obs, _, body_obs = _status_get(gw, cookie_val, "?view=observed")
        assert st_obs == 200
        observed = json.loads(body_obs.decode("utf-8"))
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["schema"] == "sqwidix.web.status.observed.v1"
        _assert_utc_iso(observed["observed_at"])
        assert observed["freshness"] == "fresh"
        assert observed["error"] is None
        detail = observed["observation"]
        assert detail["source"] == "handoff.json"
        assert detail["status"] == "observed"
        assert detail["state_observed"] is True
        assert detail["timestamp_source"] == "created_at"
        assert detail["freshness_reason"] == "within_freshness_window"
        assert detail["stale_after_seconds"] == 600.0
        assert isinstance(detail["age_seconds"], int | float)
        assert 0 <= detail["age_seconds"] < 600
        _assert_utc_iso(detail["artifact_mtime"])

        # Invalid/repeated/empty view values use the existing typed HTTP error envelope.
        for query in (
            "?view=bogus",
            "?view=",
            "?view=observed&view=observed",
            f"?view={_FAKE_SECRET_MARKER}",
        ):
            st_bad, _, body_bad = _status_get(gw, cookie_val, query)
            assert st_bad == 400
            assert _FAKE_SECRET_MARKER.encode("utf-8") not in body_bad
            assert json.loads(body_bad.decode("utf-8")) == {
                "ok": False,
                "error": "status view must be 'observed'",
                "code": "invalid_view",
            }

        st_head, _, body_head = _status_get(gw, cookie_val, "?view=observed", method="HEAD")
        assert st_head == 200
        assert body_head == b""


def test_status_observed_missing_invalid_unreadable_and_stale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    additive = {"schema", "observed_at", "freshness", "observation", "error"}
    # No session_dir configured: legacy idle remains, observation says unknown.
    with build_web_gateway(host="127.0.0.1", port=0, session_id="s-none") as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        _, _, legacy_body = _status_get(gw, cookie_val)
        _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "idle"
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["observation"]["status"] == "unknown"
        assert observed["error"]["type"] == "error"
        assert observed["error"]["code"] == "status_source_unconfigured"
        assert observed["error"]["category"] == "unknown"
        assert 0 < len(observed["error"]["message"]) <= 240

    # Missing artifacts (existing directory, no files) do not masquerade as healthy idle.
    empty_dir = tmp_path / "empty-session"
    empty_dir.mkdir()
    with build_web_gateway(
        host="127.0.0.1", port=0, session_id="s-empty", session_dir=empty_dir
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        st_missing, _, body_missing = _status_get(gw, cookie_val, "?view=observed")
        assert st_missing == 200
        missing = json.loads(body_missing.decode("utf-8"))
        assert missing["state"] == "idle"
        assert missing["freshness"] == "unknown"
        assert missing["observation"]["state_observed"] is False
        assert missing["observation"]["status"] == "unknown"
        assert missing["error"]["code"] == "status_artifact_missing"
        assert missing["error"]["category"] == "unknown"
        assert str(empty_dir) not in body_missing.decode("utf-8")

    # Wrong JSON types and wrong field types are explicit invalid/unreadable errors.
    cases = [
        ("handoff-list.json", "handoff.json", "[1, 2]", "invalid_type"),
        (
            "handoff-fields.json",
            "handoff.json",
            json.dumps({"status": ["finished"], "created_at": 123}),
            "invalid_type",
        ),
        ("handoff-broken.json", "handoff.json", "{", "invalid_json"),
        ("handoff-symlink.json", "handoff.json", None, "symlink"),
        ("checkpoint-bad-step.json", "checkpoint.json", json.dumps({"version": 3, "step": "9"}), "invalid_type"),
        ("checkpoint-list.json", "checkpoint.json", "[]", "invalid_type"),
    ]
    for index, (case_name, filename, content, expected_suffix) in enumerate(cases):
        case_dir = tmp_path / case_name
        case_dir.mkdir()
        if expected_suffix == "symlink":
            target = tmp_path / f"symlink-target-{index}.json"
            target.write_text(json.dumps({"status": "finished"}), encoding="utf-8")
            (case_dir / filename).symlink_to(target)
        else:
            (case_dir / filename).write_text(content or "", encoding="utf-8")
        with build_web_gateway(
            host="127.0.0.1",
            port=0,
            session_id=f"s-{index}",
            session_dir=case_dir,
        ) as gw:
            cookie_val, _ = _bootstrap_cookie(gw)
            _, _, legacy_body = _status_get(gw, cookie_val)
            _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
            legacy = json.loads(legacy_body.decode("utf-8"))
            observed = json.loads(observed_body.decode("utf-8"))
            assert {k: v for k, v in observed.items() if k not in additive} == legacy, case_name
            assert observed["freshness"] == "unknown", case_name
            assert observed["observation"]["state_observed"] is False, case_name
            assert observed["observation"]["status"] == "unreadable", case_name
            assert observed["error"]["code"].endswith(expected_suffix), (case_name, observed["error"])
            assert observed["error"]["type"] == "error"
            assert 0 < len(observed["error"]["message"]) <= 240
            assert str(case_dir) not in observed_body.decode("utf-8")

    # Permission failure: monkeypatch the existing artifact open path to raise.
    unreadable_dir = tmp_path / "unreadable-session"
    unreadable_dir.mkdir()
    (unreadable_dir / "handoff.json").write_text(
        json.dumps({"status": "finished", "created_at": datetime.now(UTC).isoformat()}),
        encoding="utf-8",
    )
    real_open = os.open

    def _deny_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith("handoff.json"):
            raise PermissionError(f"denied {_FAKE_SECRET_MARKER} /private/path")
        return real_open(path, flags, *args, **kwargs)

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-unreadable",
        session_dir=unreadable_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(web_gateway_module.os, "open", _deny_open)
            st_unreadable, _, body_unreadable = _status_get(gw, cookie_val, "?view=observed")
        assert st_unreadable == 200
        unreadable = json.loads(body_unreadable.decode("utf-8"))
        assert unreadable["freshness"] == "unknown"
        assert unreadable["observation"]["status"] == "unreadable"
        assert unreadable["observation"]["state_observed"] is False
        assert unreadable["error"]["code"] == "status_artifact_unreadable"
        assert unreadable["error"]["category"] == "unreadable"
        assert len(unreadable["error"]["message"]) <= 240
        assert _FAKE_SECRET_MARKER.encode("utf-8") not in body_unreadable
        assert b"/private/path" not in body_unreadable

    # Stale checkpoint mtime is reported as stale, not fresh/healthy.
    stale_dir = tmp_path / "stale-checkpoint"
    stale_dir.mkdir()
    checkpoint = stale_dir / "checkpoint.json"
    checkpoint.write_text(
        json.dumps({"version": 3, "step": 7, "stage": {"id": "build"}, "role": "root", "finished": False}),
        encoding="utf-8",
    )
    old = (datetime.now(UTC) - timedelta(seconds=700)).timestamp()
    os.utime(checkpoint, (old, old))
    with build_web_gateway(
        host="127.0.0.1", port=0, session_id="s-stale", session_dir=stale_dir
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        _, _, legacy_body = _status_get(gw, cookie_val)
        _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["freshness"] == "stale"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "stale"
        assert observed["observation"]["timestamp_source"] == "mtime"
        assert observed["observation"]["state_observed"] is True
        assert observed["observation"]["age_seconds"] >= 600
        assert observed["error"]["code"] == "status_observation_stale"
        assert observed["error"]["category"] == "stale"
        assert "600" in observed["error"]["message"]

    # Handoff created_at is semantic: old created_at is stale even with fresh mtime.
    stale_handoff_dir = tmp_path / "stale-handoff"
    stale_handoff_dir.mkdir()
    old_created = (datetime.now(UTC) - timedelta(seconds=700)).isoformat().replace("+00:00", "Z")
    (stale_handoff_dir / "handoff.json").write_text(
        json.dumps({"status": "finished", "outcome": "completed", "created_at": old_created}),
        encoding="utf-8",
    )
    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-stale-handoff",
        session_dir=stale_handoff_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        observed = json.loads(observed_body.decode("utf-8"))
        assert observed["freshness"] == "stale"
        assert observed["observation"]["source"] == "handoff.json"
        assert observed["observation"]["timestamp_source"] == "created_at"
        assert observed["error"]["code"] == "status_observation_stale"


def test_status_observed_provider_snapshot_is_redacted_and_freshness_unknown() -> None:
    additive = {"schema", "observed_at", "freshness", "observation", "error"}
    calls: list[int] = []

    def _provider() -> dict[str, Any]:
        calls.append(1)
        return {"state": "active", "note": _FAKE_SECRET_MARKER}

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-provider",
        status_provider=_provider,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        assert len(calls) == 2
        assert _FAKE_SECRET_MARKER.encode("utf-8") not in legacy_body
        assert _FAKE_SECRET_MARKER.encode("utf-8") not in observed_body
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["source"] == "status_provider"
        assert observed["observation"]["freshness_reason"] == "provider_has_no_artifact_timestamp"
        assert observed["error"] is None


def test_status_observed_redaction_failure_fails_closed_and_bounds_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = _FAKE_SECRET_MARKER
    session_dir = tmp_path / "s-obs-redact"
    session_dir.mkdir(parents=True)
    handoff = {
        "status": marker,
        "outcome": "completed",
        "stop_reason": "a" * 1000,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    (session_dir / "handoff.json").write_text(json.dumps(handoff), encoding="utf-8")

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-redact",
        session_dir=session_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        # Normal redaction still hides the marker; observed view bounds long text.
        _, _, legacy_body = _status_get(gw, cookie_val)
        _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert marker.encode("utf-8") not in legacy_body
        assert marker.encode("utf-8") not in observed_body
        observed_ok = json.loads(observed_body.decode("utf-8"))
        assert observed_ok["state"] == "[секрет вырезан]"
        assert len(observed_ok["stop_reason"]) <= 240
        assert observed_ok["freshness"] == "fresh"
        assert observed_ok["error"] is None
        legacy_decoded = json.loads(legacy_body.decode("utf-8"))
        assert len(legacy_decoded["stop_reason"]) == 1000
        assert legacy_decoded["stop_reason"] == "a" * 1000

        # Substitute redactor raising: fail closed on both legacy and observed routes.
        def _raising_redact(_value: str) -> str:
            raise RuntimeError(f"redactor failed {marker}")

        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(safety_module, "redact", _raising_redact)
            _, _, failed_legacy_body = _status_get(gw, cookie_val)
            _, _, failed_obs_body = _status_get(gw, cookie_val, "?view=observed")
        for body in (failed_legacy_body, failed_obs_body):
            text = body.decode("utf-8")
            assert marker not in text
            assert "[redaction unavailable]" in text
        failed_legacy = json.loads(failed_legacy_body.decode("utf-8"))
        assert set(failed_legacy) == set(json.loads(legacy_body.decode("utf-8")))
        failed_obs = json.loads(failed_obs_body.decode("utf-8"))
        assert failed_obs["freshness"] == "unknown"
        assert failed_obs["observation"]["status"] == "unknown"
        assert failed_obs["observation"]["state_observed"] is False
        assert failed_obs["observation"]["freshness_reason"] == "redaction_unavailable"
        assert failed_obs["error"]["type"] == "error"
        assert failed_obs["error"]["code"] == "status_redaction_unavailable"
        assert failed_obs["error"]["category"] == "unreadable"
        assert len(failed_obs["error"]["message"]) <= 240

        # Substitute passthrough redactor returning the original marker must not leak.
        with monkeypatch.context() as patch_ctx:
            patch_ctx.setattr(safety_module, "redact", lambda value: value)
            _, _, passthrough_body = _status_get(gw, cookie_val, "?view=observed")
        assert marker.encode("utf-8") not in passthrough_body
        assert b"[redaction unavailable]" in passthrough_body
        passthrough = json.loads(passthrough_body.decode("utf-8"))
        assert passthrough["freshness"] == "unknown"
        assert passthrough["error"]["code"] == "status_redaction_unavailable"


def _deep_nested_dict(depth: int) -> dict[str, Any]:
    root: dict[str, Any] = {}
    current = root
    for _ in range(depth):
        nxt: dict[str, Any] = {}
        current["a"] = nxt
        current = nxt
    return root


def test_status_provider_invalid_values_are_total_typed_and_log_safe(
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = _FAKE_SECRET_MARKER
    holder: dict[str, Any] = {}

    class _ExplodingMapping(Mapping):
        def __getitem__(self, key: Any) -> Any:
            raise RuntimeError(f"mapping exploded {marker}")

        def __iter__(self):
            raise RuntimeError(f"mapping exploded {marker}")

        def __len__(self) -> int:
            return 1

        def items(self):
            raise RuntimeError(f"mapping exploded {marker}")

    def _provider() -> Any:
        return holder["fn"]()

    cyclic_map: dict[str, Any] = {}
    cyclic_map["self"] = cyclic_map
    cyclic_list: list[Any] = []
    cyclic_list.append(cyclic_list)

    cases: list[tuple[str, Any, str, str, str]] = [
        (
            "raising",
            lambda: (_ for _ in ()).throw(RuntimeError(f"provider exploded {marker}")),
            "status_provider_unavailable",
            "unreadable",
            "provider_unavailable",
        ),
        ("none", lambda: None, "status_provider_invalid", "invalid", "provider_invalid"),
        ("string", lambda: "abc", "status_provider_invalid", "invalid", "provider_invalid"),
        ("int", lambda: 42, "status_provider_invalid", "invalid", "provider_invalid"),
        ("empty_list", lambda: [], "status_provider_invalid", "invalid", "provider_invalid"),
        (
            "iterable_pairs",
            lambda: [("state", "active")],
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        ("bytes", lambda: b"abc", "status_provider_invalid", "invalid", "provider_invalid"),
        ("object", lambda: object(), "status_provider_invalid", "invalid", "provider_invalid"),
        (
            "bytes_value",
            lambda: {"blob": b"abc"},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "object_value",
            lambda: {"obj": object()},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "nan",
            lambda: {"n": float("nan")},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "positive_infinity",
            lambda: {"n": float("inf")},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "negative_infinity",
            lambda: {"n": float("-inf")},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "cyclic_mapping",
            lambda: cyclic_map,
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "cyclic_list",
            lambda: {"cycle": cyclic_list},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "deep_provider_value",
            lambda: {"deep": _deep_nested_dict(1000)},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "non_string_key",
            lambda: {1: "x"},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "exploding_mapping",
            lambda: _ExplodingMapping(),
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
        (
            "invalid_unicode",
            lambda: {"state": "\ud800"},
            "status_provider_invalid",
            "invalid",
            "provider_invalid",
        ),
    ]

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-provider-errors",
        status_provider=_provider,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        for label, fn, expected_code, expected_category, expected_reason in cases:
            holder["fn"] = fn
            st_legacy, _, legacy_body = _status_get(gw, cookie_val)
            st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
            assert st_legacy == 200, label
            assert st_observed == 200, label
            marker_bytes = marker.encode("utf-8")
            assert marker_bytes not in legacy_body, label
            assert marker_bytes not in observed_body, label
            assert b"provider exploded" not in legacy_body, label
            assert b"provider exploded" not in observed_body, label
            legacy = json.loads(legacy_body.decode("utf-8"))
            observed = json.loads(observed_body.decode("utf-8"))
            assert legacy["ok"] is True, label
            assert legacy["state"] == "unknown", label
            assert legacy["error"]["type"] == "error", label
            assert legacy["error"]["code"] == expected_code, (label, legacy)
            assert legacy["error"]["category"] == expected_category, label
            assert 0 < len(legacy["error"]["message"]) <= 240, label
            assert observed["ok"] is True, label
            assert observed["schema"] == "sqwidix.web.status.observed.v1", label
            _assert_utc_iso(observed["observed_at"])
            assert observed["freshness"] == "unknown", label
            assert observed["observation"]["source"] == "status_provider", label
            assert observed["observation"]["status"] == "unknown", label
            assert observed["observation"]["state_observed"] is False, label
            assert observed["observation"]["freshness_reason"] == expected_reason, label
            assert observed["error"]["type"] == "error", label
            assert observed["error"]["code"] == expected_code, (label, observed)
            assert observed["error"]["category"] == expected_category, label
            assert 0 < len(observed["error"]["message"]) <= 240, label

    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert marker not in combined
    assert "provider exploded" not in combined
    assert "mapping exploded" not in combined
    assert "RuntimeError" not in combined
    assert "Traceback" not in captured.err


def test_status_reserved_fields_redaction_keys_and_collisions(
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = _FAKE_SECRET_MARKER
    holder: dict[str, Any] = {}

    def _provider() -> Any:
        return holder["fn"]()

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-reserved",
        status_provider=_provider,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)

        # Provider data must not override trusted envelope/reserved fields.
        holder["fn"] = lambda: {
            "ok": False,
            "schema": "bogus.schema",
            "observed_at": "not-a-time",
            "freshness": "fresh",
            "observation": {"source": "evil", "state_observed": True},
            "error": {"code": "evil"},
            "state": "active",
            "capabilities": ["evil"],
        }
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert legacy["state"] == "active"
        assert legacy["capabilities"] == list(WEB_CAPABILITIES)
        assert observed["ok"] is True
        assert observed["schema"] == "sqwidix.web.status.observed.v1"
        _assert_utc_iso(observed["observed_at"])
        assert observed["freshness"] == "unknown"
        assert observed["error"] is None
        assert observed["observation"]["source"] == "status_provider"
        assert observed["observation"]["status"] == "observed"
        assert observed["observation"]["state_observed"] is True
        assert observed["observation"]["freshness_reason"] == "provider_has_no_artifact_timestamp"
        assert observed["state"] == "active"
        assert observed["capabilities"] == list(WEB_CAPABILITIES)

        # Two secret-bearing provider keys collapse after redaction: typed failure, no overwrite.
        holder["fn"] = lambda: {marker + "a": "value-a", marker + "b": "value-b"}
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        assert marker.encode("utf-8") not in legacy_body
        assert marker.encode("utf-8") not in observed_body
        assert b"value-a" not in legacy_body and b"value-b" not in legacy_body
        assert b"value-a" not in observed_body and b"value-b" not in observed_body
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert legacy["error"]["code"] == "status_redaction_collision"
        assert legacy["error"]["category"] == "invalid"
        assert observed["ok"] is True
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["status"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["observation"]["freshness_reason"] == "redaction_collision"
        assert observed["error"]["code"] == "status_redaction_collision"
        assert observed["error"]["category"] == "invalid"
        assert 0 < len(observed["error"]["message"]) <= 240

        # Two long provider keys collapse after 64-char key truncation on the observed view.
        long_a = "k" * 65 + "a"
        long_b = "k" * 65 + "b"
        holder["fn"] = lambda: {long_a: "first-value", long_b: "second-value"}
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert "error" not in legacy
        assert long_a in legacy and long_b in legacy
        assert observed["ok"] is True
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_redaction_collision"
        assert b"first-value" not in observed_body and b"second-value" not in observed_body

        # Legacy provider route must redact secret-bearing mapping keys and values.
        holder["fn"] = lambda: {marker: "legacy-value", "note": marker, "state": "active"}
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        assert marker.encode("utf-8") not in legacy_body
        assert marker.encode("utf-8") not in observed_body
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert legacy["state"] == "active"
        assert legacy["[секрет вырезан]"] == "legacy-value"
        assert legacy["note"] == "[секрет вырезан]"
        assert observed["ok"] is True
        assert observed["state"] == "active"
        assert observed["note"] == "[секрет вырезан]"
        assert observed["error"] is None

    captured = capsys.readouterr()
    assert marker not in (captured.out + captured.err)
    assert "Traceback" not in captured.err


def test_status_observed_deep_artifact_and_redaction_collision_fail_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    marker = _FAKE_SECRET_MARKER
    additive = {"schema", "observed_at", "freshness", "observation", "error"}

    deep_dir = tmp_path / "deep-artifact"
    deep_dir.mkdir()
    deep_checkpoint = {"version": 3, "step": 1, "stage": _deep_nested_dict(1000)}
    deep_path = deep_dir / "checkpoint.json"
    deep_path.write_text(json.dumps(deep_checkpoint), encoding="utf-8")
    assert deep_path.stat().st_size < 65536
    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-deep",
        session_dir=deep_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert legacy["state"] == "idle"
        assert "stage" not in legacy
        assert observed["ok"] is True
        assert observed["schema"] == "sqwidix.web.status.observed.v1"
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "unreadable"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["type"] == "error"
        assert observed["error"]["code"] == "status_artifact_invalid_type"
        assert observed["error"]["category"] == "invalid"
        assert 0 < len(observed["error"]["message"]) <= 240
        assert {k: v for k, v in observed.items() if k not in additive} == legacy

    collision_dir = tmp_path / "collision-artifact"
    collision_dir.mkdir()
    collision_checkpoint = {
        "version": 3,
        "step": 1,
        "stage": {marker + "a": "first-value", marker + "b": "second-value"},
    }
    collision_path = collision_dir / "checkpoint.json"
    collision_path.write_text(json.dumps(collision_checkpoint), encoding="utf-8")
    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-collision",
        session_dir=collision_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        assert marker.encode("utf-8") not in legacy_body
        assert marker.encode("utf-8") not in observed_body
        assert b"first-value" not in legacy_body and b"second-value" not in legacy_body
        assert b"first-value" not in observed_body and b"second-value" not in observed_body
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["ok"] is True
        assert legacy["state"] == "active"
        assert legacy["stage"] == "[redaction unavailable]"
        assert observed["ok"] is True
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["status"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["observation"]["freshness_reason"] == "redaction_collision"
        assert observed["error"]["code"] == "status_redaction_collision"
        assert observed["error"]["category"] == "invalid"
        assert {k: v for k, v in observed.items() if k not in additive} == legacy

    captured = capsys.readouterr()
    assert marker not in (captured.out + captured.err)
    assert "RecursionError" not in captured.err
    assert "Traceback" not in captured.err


def test_status_checkpoint_finished_fallback_both_views(tmp_path: Path) -> None:
    additivity = {"schema", "observed_at", "freshness", "observation", "error"}
    session_dir = tmp_path / "finished-checkpoint"
    session_dir.mkdir()
    checkpoint_path = session_dir / "checkpoint.json"
    finished_checkpoint = {
        "version": 3,
        "step": 5,
        "stage": {"id": "build"},
        "role": "root",
        "finished": True,
    }
    checkpoint_path.write_text(json.dumps(finished_checkpoint), encoding="utf-8")
    original_bytes = checkpoint_path.read_bytes()

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-checkpoint-finished",
        session_dir=session_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)

        # Fresh handoff-less finished:true checkpoint is finished on both status routes.
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "finished"
        assert legacy["step"] == 5
        assert legacy["role"] == "root"
        assert observed["state"] == "finished"
        assert {k: v for k, v in observed.items() if k not in additivity} == legacy
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "observed"
        assert observed["observation"]["state_observed"] is True
        assert observed["error"] is None
        assert checkpoint_path.read_bytes() == original_bytes

        # Existing handoff terminal outcome takes precedence over checkpoint finished.
        handoff_path = session_dir / "handoff.json"
        now_z = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        handoff_path.write_text(
            json.dumps(
                {
                    "status": "failed",
                    "outcome": "failed",
                    "stop_reason": "crash",
                    "steps": 5,
                    "created_at": now_z,
                }
            ),
            encoding="utf-8",
        )
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "failed"
        assert legacy["stop_reason"] == "crash"
        assert observed["state"] == "failed"
        assert observed["stop_reason"] == "crash"
        assert observed["observation"]["source"] == "handoff.json"
        assert observed["freshness"] == "fresh"
        assert observed["error"] is None
        handoff_path.unlink()

        # An unfinished checkpoint remains active on both routes.
        unfinished_checkpoint = {**finished_checkpoint, "finished": False}
        checkpoint_path.write_text(json.dumps(unfinished_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert observed["state"] == "active"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["error"] is None

        # Invalid checkpoint fields keep the existing active/unreadable failure behavior.
        invalid_checkpoint = {**finished_checkpoint, "step": "9"}
        checkpoint_path.write_text(json.dumps(invalid_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert {k: v for k, v in observed.items() if k not in additivity} == legacy
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "unreadable"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_artifact_invalid_type"


def test_status_handoff_receipt_superseded_by_newer_checkpoint_attempt(tmp_path: Path) -> None:
    additive = {"schema", "observed_at", "freshness", "observation", "error"}
    session_dir = tmp_path / "supersession"
    session_dir.mkdir()
    handoff_path = session_dir / "handoff.json"
    checkpoint_path = session_dir / "checkpoint.json"
    now_z = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    old_failed_receipt = {
        "schema_version": 1,
        "receipt_id": "attempt-old-failed",
        "session_id": "s-supersession",
        "agent_id": "root",
        "status": "failed",
        "outcome": "failed",
        "stop_reason": "crash",
        "summary": "stale terminal receipt",
        "steps": 2,
        "usd": 0.0,
        "cause": "agent_loop",
        "created_at": now_z,
        "continuation": {},
        "evidence": {},
    }
    new_active_checkpoint = {
        "version": 3,
        "step": 7,
        "stage": {"id": "build"},
        "role": "root",
        "finished": False,
        "handoff_attempt_id": "attempt-new-active",
    }
    handoff_path.write_text(json.dumps(old_failed_receipt), encoding="utf-8")
    checkpoint_path.write_text(json.dumps(new_active_checkpoint), encoding="utf-8")
    checkpoint_bytes = checkpoint_path.read_bytes()

    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-supersession",
        session_dir=session_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)

        # Definite attempt mismatch: the newer active checkpoint wins over the stale failure.
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert legacy["step"] == 7
        assert legacy["stage"] == {"id": "build"}
        assert legacy["role"] == "root"
        assert "stop_reason" not in legacy
        assert "steps" not in legacy
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["state"] == "active"
        assert observed["step"] == 7
        assert observed["stage"] == {"id": "build"}
        assert observed["role"] == "root"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "observed"
        assert observed["observation"]["state_observed"] is True
        assert observed["observation"]["timestamp_source"] == "mtime"
        assert observed["observation"]["freshness_reason"] == "within_freshness_window"
        assert observed["error"] is None
        assert checkpoint_path.read_bytes() == checkpoint_bytes

        # Matching current-attempt IDs: the delivered terminal receipt still wins.
        matching_receipt = {**old_failed_receipt, "receipt_id": "attempt-current"}
        matching_checkpoint = {
            **new_active_checkpoint,
            "finished": True,
            "handoff_attempt_id": "attempt-current",
        }
        handoff_path.write_text(json.dumps(matching_receipt), encoding="utf-8")
        checkpoint_path.write_text(json.dumps(matching_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "failed"
        assert legacy["stop_reason"] == "crash"
        assert legacy["steps"] == 2
        assert "step" not in legacy
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["state"] == "failed"
        assert observed["stop_reason"] == "crash"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "handoff.json"
        assert observed["observation"]["status"] == "observed"
        assert observed["error"] is None

        # Missing/untyped/ambiguous identities keep the historical handoff precedence.
        legacy_handoff_cases = [
            ({**old_failed_receipt, "receipt_id": None}, new_active_checkpoint),
            ({k: v for k, v in old_failed_receipt.items() if k != "receipt_id"}, new_active_checkpoint),
            (old_failed_receipt, {k: v for k, v in new_active_checkpoint.items() if k != "handoff_attempt_id"}),
            ({**old_failed_receipt, "receipt_id": 123}, new_active_checkpoint),
            (old_failed_receipt, {**new_active_checkpoint, "handoff_attempt_id": ["attempt-new-active"]}),
            ({**old_failed_receipt, "receipt_id": ""}, new_active_checkpoint),
            ({**old_failed_receipt, "receipt_id": "   "}, new_active_checkpoint),
            (old_failed_receipt, {**new_active_checkpoint, "handoff_attempt_id": "   "}),
        ]
        for index, (handoff_case, checkpoint_case) in enumerate(legacy_handoff_cases):
            handoff_path.write_text(json.dumps(handoff_case), encoding="utf-8")
            checkpoint_path.write_text(json.dumps(checkpoint_case), encoding="utf-8")
            st_legacy, _, legacy_body = _status_get(gw, cookie_val)
            st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
            assert st_legacy == 200 and st_observed == 200, index
            legacy = json.loads(legacy_body.decode("utf-8"))
            observed = json.loads(observed_body.decode("utf-8"))
            assert legacy["state"] == "failed", index
            assert {k: v for k, v in observed.items() if k not in additive} == legacy, index
            assert observed["observation"]["source"] == "handoff.json", index
            assert observed["freshness"] == "fresh", index
            assert observed["error"] is None, index

        # Unreadable checkpoint cannot prove mismatch; the readable handoff still wins.
        target = tmp_path / "checkpoint-target.json"
        target.write_text(json.dumps(new_active_checkpoint), encoding="utf-8")
        handoff_path.write_text(json.dumps(old_failed_receipt), encoding="utf-8")
        checkpoint_path.unlink()
        checkpoint_path.symlink_to(target)
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "failed"
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["observation"]["source"] == "handoff.json"
        assert observed["freshness"] == "fresh"
        assert observed["error"] is None
        checkpoint_path.unlink()

        # Mismatched invalid checkpoint fields stay active/unreadable, never finished.
        invalid_checkpoint = {
            "version": 3,
            "step": "9",
            "stage": {"id": "build"},
            "role": "root",
            "finished": True,
            "handoff_attempt_id": "attempt-new-invalid",
        }
        checkpoint_path.write_text(json.dumps(invalid_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert legacy["step"] == "9"
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["state"] == "active"
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "unreadable"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_artifact_invalid_type"
        assert observed["error"]["category"] == "invalid"

        # Mismatched genuinely finished checkpoint: valid finished:true still wins.
        finished_checkpoint = {
            "version": 3,
            "step": 8,
            "stage": {"id": "verify"},
            "role": "root",
            "finished": True,
            "handoff_attempt_id": "attempt-new-finished",
        }
        checkpoint_path.write_text(json.dumps(finished_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "finished"
        assert legacy["step"] == 8
        assert legacy["stage"] == {"id": "verify"}
        assert legacy["role"] == "root"
        assert "stop_reason" not in legacy
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["state"] == "finished"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["observation"]["status"] == "observed"
        assert observed["error"] is None

        # Baseline active checkpoint without a handoff stays active on both routes.
        handoff_path.unlink()
        checkpoint_path.write_text(json.dumps(new_active_checkpoint), encoding="utf-8")
        st_legacy, _, legacy_body = _status_get(gw, cookie_val)
        st_observed, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        assert st_legacy == 200 and st_observed == 200
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "active"
        assert legacy["step"] == 7
        assert {k: v for k, v in observed.items() if k not in additive} == legacy
        assert observed["state"] == "active"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["source"] == "checkpoint.json"
        assert observed["error"] is None


def test_status_artifact_bound_and_timestamp_semantics_preserved(tmp_path: Path) -> None:
    session_dir = tmp_path / "bound-session"
    session_dir.mkdir()
    path = session_dir / "handoff.json"
    with build_web_gateway(
        host="127.0.0.1",
        port=0,
        session_id="s-bound",
        session_dir=session_dir,
    ) as gw:
        cookie_val, _ = _bootstrap_cookie(gw)

        future = (datetime.now(UTC) + timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
        path.write_text(
            json.dumps({"status": "finished", "outcome": "completed", "created_at": future}),
            encoding="utf-8",
        )
        _, _, body = _status_get(gw, cookie_val, "?view=observed")
        observed = json.loads(body.decode("utf-8"))
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_observation_clock_skew"
        assert observed["error"]["category"] == "unknown"

        now_z = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        base = json.dumps(
            {"status": "finished", "outcome": "completed", "stop_reason": "finish", "created_at": now_z},
            separators=(",", ":"),
        ).encode("utf-8")
        exact = base + b" " * (65536 - len(base))
        path.write_bytes(exact)
        assert path.stat().st_size == 65536
        _, _, legacy_body = _status_get(gw, cookie_val)
        _, _, observed_body = _status_get(gw, cookie_val, "?view=observed")
        legacy = json.loads(legacy_body.decode("utf-8"))
        observed = json.loads(observed_body.decode("utf-8"))
        assert legacy["state"] == "finished"
        assert observed["freshness"] == "fresh"
        assert observed["observation"]["state_observed"] is True
        assert observed["error"] is None

        path.write_bytes(base + b" " * (65537 - len(base)))
        assert path.stat().st_size == 65537
        _, _, body = _status_get(gw, cookie_val, "?view=observed")
        observed = json.loads(body.decode("utf-8"))
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_artifact_too_large"

        path.write_bytes(b"\xff\xfe")
        _, _, body = _status_get(gw, cookie_val, "?view=observed")
        observed = json.loads(body.decode("utf-8"))
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["error"]["code"] == "status_artifact_invalid_encoding"

        path.unlink()
        path.mkdir()
        _, _, body = _status_get(gw, cookie_val, "?view=observed")
        observed = json.loads(body.decode("utf-8"))
        assert observed["freshness"] == "unknown"
        assert observed["observation"]["state_observed"] is False
        assert observed["observation"]["status"] == "unreadable"
        assert observed["error"]["code"] == "status_artifact_not_regular"
        path.rmdir()
