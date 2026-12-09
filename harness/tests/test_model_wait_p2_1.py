"""Tests for P2-1: bounded wait-and-retry when both primary and fallback models fail."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix.config import ModelConfig
from sqwidix.model import FallbackModel, ModelError, ModelReply, ModelUnavailable


def _cfg(name: str) -> ModelConfig:
    return ModelConfig(base_url=f"http://127.0.0.1:9999/{name}", model=name, key_file=None)


def test_wait_window_recovers_when_both_routes_temporarily_down(monkeypatch: pytest.MonkeyPatch):
    now = {"t": 0.0}
    calls = {"a": 0, "b": 0}

    def fake_sleep(dt: float) -> None:
        now["t"] += dt

    fm = FallbackModel(
        _cfg("a"), _cfg("b"),
        wait_window_s=10.0, retry_delay_s=2.0, sleep=fake_sleep, clock=lambda: now["t"],
    )

    def comp_a(msgs, *args):
        calls["a"] += 1
        raise ModelUnavailable(usage_uncertain=False)

    def comp_b(msgs, *args):
        calls["b"] += 1
        if calls["b"] < 3:
            raise ModelUnavailable(usage_uncertain=False)
        return ModelReply(text='{"action":"finish","params":{"summary":"ok"}}')

    monkeypatch.setattr(fm._routes[0][0], "complete", comp_a)
    monkeypatch.setattr(fm._routes[1][0], "complete", comp_b)

    reply = fm.complete_step([{"role": "user", "content": "hi"}], remaining=None, require_known_usage=False)
    assert "finish" in reply.text
    assert reply.used_fallback is True
    assert calls["b"] == 3


def test_wait_window_stops_on_auth_error_cancel_and_strict_budget(monkeypatch: pytest.MonkeyPatch):
    now = {"t": 0.0}
    fm = FallbackModel(
        _cfg("a"), _cfg("b"),
        wait_window_s=10.0, retry_delay_s=2.0, sleep=lambda dt: now.__setitem__("t", now["t"] + dt), clock=lambda: now["t"],
    )

    # 1. Auth error (ModelError 401/403) does not retry
    monkeypatch.setattr(fm._routes[0][0], "complete", lambda *a: (_ for _ in ()).throw(ModelError("HTTP 401")))
    with pytest.raises(ModelError, match="401"):
        fm.complete_step([], remaining=None, require_known_usage=False)

    # 2. usage_uncertain under strict budget stops immediately
    monkeypatch.setattr(fm._routes[0][0], "complete", lambda *a: (_ for _ in ()).throw(ModelUnavailable(usage_uncertain=True)))
    with pytest.raises(ModelUnavailable):
        fm.complete_step([], remaining=None, require_known_usage=True)

    # 3. Cancelled during pause stops wait_until_ready
    monkeypatch.setattr(fm._routes[0][0], "check", lambda: False)
    monkeypatch.setattr(fm._routes[1][0], "check", lambda: False)
    assert fm.wait_until_ready(cancelled=lambda: True) is False


def test_cli_wait_window_flag_recovers_when_both_http_routes_recover(tmp_path):
    import json
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = {"primary": 0, "backup": 0}

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/jev/v1/classify":
                payload = b'{"results":[{"scores":{"\xd0\xbd\xd0\xb5\xd1\x82":0}}]}'
            else:
                route = self.path.split("/")[1]
                calls[route] += 1
                if route == "primary" or calls["backup"] < 2:
                    self.send_error(503)
                    return
                content = json.dumps({"action": "finish", "params": {"summary": "recovered in wait window"}})
                payload = json.dumps({
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        work = tmp_path / "work"
        work.mkdir()
        cfg = tmp_path / "harness.toml"
        cfg.write_text(
            f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path / "sessions"}"\n'
            f'[model]\nbase_url = "{base}/primary/v1"\nmodel = "primary"\n'
            f'[model.fallback]\nbase_url = "{base}/backup/v1"\nmodel = "backup"\n'
            f'[jev]\nurl = "{base}/jev"\n',
            encoding="utf-8",
        )
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "sqwidix.cli", "run", "--offline", "--mode", "ultra",
                 "--wait-window", "4.0", "--json", "--config", str(cfg), "test recovery"],
                capture_output=True, text=True, timeout=15,
            )
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            assert calls["backup"] >= 2
        finally:
            server.shutdown()
            t.join()


def test_single_model_wait_window_recovers_emits_event_and_stops_on_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqwidix.model import HttpModel

    now = {"t": 0.0}
    waits: list[tuple[int, float, str]] = []
    calls = {"n": 0}

    hm = HttpModel(
        _cfg("single"),
        wait_window_s=8.0,
        retry_delay_s=2.0,
        sleep=lambda dt: now.__setitem__("t", now["t"] + dt),
        clock=lambda: now["t"],
        on_wait=lambda a, d, r: waits.append((a, d, r)),
    )

    def comp(msgs, *args):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ModelUnavailable(usage_uncertain=False)
        return ModelReply(text='{"action":"finish","params":{"summary":"single ok"}}')

    monkeypatch.setattr(hm, "complete", comp)
    reply = hm.complete_step([{"role": "user", "content": "hi"}], remaining=None, require_known_usage=False)
    assert "single ok" in reply.text
    assert len(waits) == 2 and all(r == "model_unavailable" for _, _, r in waits)

    # Auth 401/403 must stop immediately without waiting
    waits.clear()
    monkeypatch.setattr(hm, "complete", lambda *a: (_ for _ in ()).throw(ModelError("HTTP 403")))
    with pytest.raises(ModelError, match="403"):
        hm.complete_step([], remaining=None, require_known_usage=False)
    assert waits == []

    # usage_uncertain under strict budget stops immediately
    monkeypatch.setattr(hm, "complete", lambda *a: (_ for _ in ()).throw(ModelUnavailable(usage_uncertain=True)))
    with pytest.raises(ModelUnavailable):
        hm.complete_step([], remaining=None, require_known_usage=True)
    assert waits == []


def test_config_wait_window_s_parsed_and_validated() -> None:
    from sqwidix.config import ConfigError, parse

    cfg = parse({"model": {"wait_window_s": 12.5}})
    assert cfg.model_wait_window_s == 12.5
    assert parse({}).model_wait_window_s is None
    assert parse({"model": {"wait_window_s": 0}}).model_wait_window_s == 0.0
    for bad in (-1, True, float("inf"), None):
        with pytest.raises(ConfigError, match="wait_window_s"):
            parse({"model": {"wait_window_s": bad}})


def test_cli_single_model_config_wait_window_and_startup_cancel(tmp_path: Path) -> None:
    import io
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from conftest import FakeBridge, make_deps
    from sqwidix.cli import EXIT_USAGE, main as cli_main
    from sqwidix.config import ModelConfig
    from sqwidix.model import HttpModel

    calls = {"get": 0, "post": 0}

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls["get"] += 1
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/jev/v1/classify":
                payload = b'{"results":[{"scores":{"\xd0\xbd\xd0\xb5\xd1\x82":0}}]}'
            else:
                calls["post"] += 1
                if calls["post"] < 2:
                    self.send_error(503)
                    return
                content = json.dumps({"action": "finish", "params": {"summary": "single config ok"}})
                payload = json.dumps({
                    "choices": [{"message": {"content": content}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                }).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        work = tmp_path / "work"
        work.mkdir()
        sess = tmp_path / "sessions"
        cfg = tmp_path / "harness.toml"
        cfg.write_text(
            f'[workspace]\nroot = "{work}"\n[session]\ndir = "{sess}"\n'
            f'[model]\nbase_url = "{base}/v1"\nmodel = "single"\nwait_window_s = 3.5\n'
            f'[jev]\nurl = "{base}/jev"\n',
            encoding="utf-8",
        )
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            out, err = io.StringIO(), io.StringIO()
            rc = cli_main(["run", "--offline", "--mode", "ultra", "--json", "--config", str(cfg), "test single"], stdout=out, stderr=err)
            assert rc == 0, (out.getvalue(), err.getvalue())
            events = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
            assert any(e.get("type") == "progress" and e.get("phase") == "waiting_model" for e in events)
            assert calls["post"] >= 2
        finally:
            server.shutdown()
            t.join()

    # Startup cancel via should_stop cancels wait_until_ready immediately without sleeping 30s
    slept: list[float] = []
    hm = HttpModel(
        ModelConfig(base_url="http://127.0.0.1:1/v1", model="down"),
        wait_window_s=30.0,
        retry_delay_s=5.0,
        sleep=slept.append,
    )
    hm.check = lambda: False  # type: ignore[method-assign]
    deps, _ = make_deps(hm, FakeBridge())
    from dataclasses import replace as dc_replace
    deps = dc_replace(deps, should_stop=lambda: True)
    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = cli_main(["run", "--offline", "--mode", "ultra", "--config", str(cfg), "x"], deps=deps, stdout=out2, stderr=err2)
    assert rc2 == EXIT_USAGE
    assert slept == []


def test_wait_window_recovery_writes_file_once_in_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from conftest import FakeBridge, make_config
    from sqwidix.loop import Deps, run_task
    from sqwidix.model import HttpModel

    cfg = make_config(tmp_path / "idem")
    work = Path(cfg.workspace.root)
    work.mkdir(parents=True, exist_ok=True)
    now = {"t": 0.0}
    step = {"n": 0}

    hm = HttpModel(
        _cfg("single"),
        wait_window_s=10.0,
        retry_delay_s=1.0,
        sleep=lambda dt: now.__setitem__("t", now["t"] + dt),
        clock=lambda: now["t"],
    )

    def comp(msgs, *args):
        step["n"] += 1
        if step["n"] == 1:
            return ModelReply(text=json.dumps({"action": "write", "params": {"path": "a.txt", "content": "hello\n"}}))
        if step["n"] == 2:
            raise ModelUnavailable(usage_uncertain=False)
        return ModelReply(text=json.dumps({"action": "finish", "params": {"summary": "done"}}))

    monkeypatch.setattr(hm, "complete", comp)
    report = run_task(cfg, Deps(model=hm, bridge=FakeBridge(), out=lambda _: None, approval_mode="ultra"), "write once", "idem-1")
    assert report.stop_reason == "finish"
    assert (work / "a.txt").read_text(encoding="utf-8") == "hello\n"
    journal = (Path(cfg.session.dir) / "idem-1" / "session.jsonl").read_text(encoding="utf-8").splitlines()
    write_records = [json.loads(line) for line in journal if json.loads(line).get("tool") == "write"]
    assert len(write_records) == 1


def test_http_503_strict_budget_explains_reason_in_cli_json_and_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import json
    import urllib.error
    from conftest import FakeBridge
    from sqwidix.cli import main as cli_main
    from sqwidix.config import Limits, ModelConfig
    from sqwidix.loop import Deps
    from sqwidix.model import HttpModel

    calls = {"n": 0}

    def fake_open(req, timeout):
        if req.get_method() == "GET":
            return io.BytesIO(b'{"data":[{"id":"m"}]}')
        calls["n"] += 1
        raise urllib.error.HTTPError("https://model.invalid/chat/completions", 503, "Service Unavailable", {}, None)

    cfg_file = tmp_path / "sqwidix.toml"
    cfg_file.write_text(
        f'[workspace]\nroot = "{tmp_path / "ws"}"\n[session]\ndir = "{tmp_path / "sess"}"\n'
        '[limits]\nusd = 1.0\n[model]\nbase_url = "https://model.invalid"\nmodel = "m"\n',
        encoding="utf-8",
    )
    (tmp_path / "ws").mkdir()
    hm = HttpModel(ModelConfig(base_url="https://model.invalid", model="m"), wait_window_s=30.0, retry_delay_s=0.1)
    monkeypatch.setattr(hm, "_open", fake_open)
    deps = Deps(model=hm, bridge=FakeBridge(), out=lambda _: None)

    out_json, err_json = io.StringIO(), io.StringIO()
    rc_json = cli_main(["run", "--offline", "--mode", "ultra", "--json", "--config", str(cfg_file), "x"],
                       deps=deps, stdout=out_json, stderr=err_json)
    assert rc_json != 0
    assert calls["n"] == 1
    events = [json.loads(line) for line in out_json.getvalue().splitlines() if line.strip()]
    failed = [ev for ev in events if ev.get("type") == "turn.failed"]
    assert failed
    msg = failed[-1]["error"]["message"]
    assert "503" in msg and "usage_uncertain" in msg

    out_txt, err_txt = io.StringIO(), io.StringIO()
    rc_txt = cli_main(["run", "--offline", "--mode", "ultra", "--config", str(cfg_file), "x"],
                      deps=deps, stdout=out_txt, stderr=err_txt)
    assert rc_txt != 0
    assert calls["n"] == 2  # 1 запрос на прогон, без retry
    assert "503" in out_txt.getvalue() and "usage_uncertain" in out_txt.getvalue()
