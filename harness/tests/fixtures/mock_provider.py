#!/usr/bin/env python3
"""Scripted OpenAI-compatible mock provider for the 0.1.4.5 CLI smoke (W045-17).

Stdlib only, listens on 127.0.0.1 only. Replies to ``POST …/chat/completions``
with the entries of a JSON script, in order; ``GET …/models`` lists one model.

Script entries:
  * a string — returned verbatim as the assistant content (use it for broken JSON
    or plain-text answers);
  * an object — serialized to JSON (a protocol action such as
    ``{"action": "write", "params": {...}}``);
  * ``{"__mock__": {"delay": 1.5, "content": <entry>}}`` — sleep, then reply with
    ``content`` (lets a test keep a worker busy).
After the script runs out, every reply is ``finish`` with ``out of script``.

Every request appends one JSON line to the log: index, number of messages, the
last message (truncated), the first 300 chars of the system prompt and the
sorted keys of the request body. Nothing else (no headers, no auth) is logged.

Usage:
  python -I mock_provider.py --script s.json --log mock.log [--port 0] [--port-file f]

With ``--port 0`` the OS picks a free port; the chosen port is printed as
``PORT <n>`` on stdout (flushed) and, if requested, written to ``--port-file``.
SIGTERM/SIGINT shut the server down cleanly (exit 0).
"""

from __future__ import annotations

import argparse
import http.server
import json
import signal
import sys
import threading
import time
from pathlib import Path

FINISH = {"action": "finish", "params": {"summary": "out of script"}}


def _content_text(message: object) -> str:
    if not isinstance(message, dict):
        return str(message)
    content = message.get("content")
    return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


class MockState:
    def __init__(self, script: list, log_path: Path) -> None:
        self.script = script
        self.log_path = log_path
        self.index = 0
        self.lock = threading.Lock()

    def next_entry(self, body: dict) -> tuple[int, object]:
        messages = body.get("messages") or []
        with self.lock:
            i = self.index
            self.index += 1
            record = {
                "i": i,
                "n_msgs": len(messages),
                "last": _content_text(messages[-1])[:4000] if messages else "",
                "sys": _content_text(messages[0])[:300] if messages else "",
                "keys": sorted(body.keys()),
            }
            with self.log_path.open("a", encoding="utf-8") as log:
                log.write(json.dumps(record, ensure_ascii=False) + "\n")
        return i, self.script[i] if i < len(self.script) else FINISH


def make_handler(state: MockState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:  # keep stderr quiet
            pass

        def _send(self, code: int, obj: dict) -> None:
            payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._send(200, {"object": "list", "data": [{"id": "mock", "object": "model"}]})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                self._send(400, {"error": {"message": "invalid JSON body"}})
                return
            i, entry = state.next_entry(body if isinstance(body, dict) else {})
            if isinstance(entry, dict) and "__mock__" in entry:
                meta = entry["__mock__"]
                time.sleep(float(meta.get("delay", 0)))
                entry = meta.get("content", FINISH)
            content = entry if isinstance(entry, str) else json.dumps(entry, ensure_ascii=False)
            self._send(200, {
                "id": f"mock-{i}", "object": "chat.completion", "model": "mock",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            })

    return Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--script", required=True, type=Path)
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--port-file", type=Path)
    args = parser.parse_args(argv)

    script = json.loads(args.script.read_text(encoding="utf-8"))
    if not isinstance(script, list):
        parser.error("script must be a JSON list")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(MockState(script, args.log)))
    server.daemon_threads = True
    port = server.server_address[1]

    def _stop(signum, frame) -> None:  # noqa: ARG001
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if args.port_file:
        args.port_file.write_text(f"{port}\n", encoding="utf-8")
    print(f"PORT {port}", flush=True)
    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
