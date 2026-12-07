"""HTTP-клиенты моста и модели против локального loopback-сервера (внешней сети нет)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from sqwidix.config import ModelConfig
from sqwidix.jev import HttpJevBridge
from sqwidix.model import HttpModel, ModelError


def serve(handler_fn):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            code, payload = handler_fn(self.path, body)
            self.send_response(code); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_GET(self):
            self.send_response(200 if self.path == "/v1/models" else 404)
            self.end_headers()
        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def test_bridge_parses_scores_and_labels_and_fails_closed():
    seen = {}
    def fn(path, body):
        seen.update(path=path, body=body)
        mode = body["inputs"][0]
        if "scores" in mode: return 200, {"results": [{"scores": {"да": 0.3, "нет": 0.7}}]}
        if "label" in mode: return 200, {"results": [{"label": "да", "confidence": 0.9}]}
        if "garbage" in mode: return 200, {"results": [{"foo": 1}]}
        return 500, {}
    srv, url = serve(fn)
    b = HttpJevBridge(url, timeout=2)
    assert b.classify("scores").p_no == pytest.approx(0.7)
    assert seen["path"] == "/v1/classify" and seen["body"]["labels"] == ["да", "нет"]
    assert b.classify("label").p_no == pytest.approx(0.1)
    assert b.classify("garbage") is None and b.classify("boom") is None
    assert b.reachable()
    srv.shutdown()
    assert HttpJevBridge(url, timeout=0.5).classify("x") is None and not HttpJevBridge(url, timeout=0.5).reachable()


def test_model_parses_usage_and_raises_model_error(tmp_path):
    def fn(path, body):
        if body["messages"][-1]["content"] == "bad": return 200, {"nope": 1}
        return 200, {"choices": [{"message": {"content": "{}"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
    srv, url = serve(fn)
    m = HttpModel(ModelConfig(base_url=url + "/v1", timeout=2))
    r = m.complete([{"role": "user", "content": "hi"}])
    assert (r.text, r.input_tokens, r.output_tokens) == ("{}", 7, 3)
    with pytest.raises(ModelError):
        m.complete([{"role": "user", "content": "bad"}])
    assert m.check()
    srv.shutdown()
    assert not HttpModel(ModelConfig(base_url=url + "/v1", timeout=0.5)).check()


def test_model_check_distinguishes_server_errors_from_live_endpoint():
    codes = []

    class StatusHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(codes.pop(0))
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), StatusHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = ModelConfig(base_url=f"http://127.0.0.1:{srv.server_port}/v1", timeout=2)
        for code, expected in ((200, True), (302, False), (401, False), (403, False), (404, False),
                               (429, False), (500, False), (503, False)):
            codes.append(code)
            assert HttpModel(cfg).check() is expected, code
    finally:
        srv.shutdown()
        srv.server_close()
