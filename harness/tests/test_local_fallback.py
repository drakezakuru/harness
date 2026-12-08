from __future__ import annotations

import io
import json
import subprocess
import sys
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from conftest import act
from sqwidix.cli import main
from sqwidix.config import ConfigError, ModelConfig, parse
from sqwidix.model import FallbackModel, ModelDeadline, ModelError, cost_usd


def response(action: str) -> io.BytesIO:
    return io.BytesIO(json.dumps({
        "choices": [{"message": {"content": action}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }).encode())


def http_error(url: str, status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "fixture", {}, None)


def routes() -> FallbackModel:
    return FallbackModel(ModelConfig(base_url="http://primary/v1", timeout=3),
                         ModelConfig(base_url="http://backup/v1", input_usd_per_mtok=100))


def project_config(tmp_path, profiles: str, *, primary_url: str = "http://primary/v1"):
    config = tmp_path / "harness.toml"
    config.write_text(f"""
[workspace]
root = "{tmp_path / 'work'}"
[session]
dir = "{tmp_path / 'sessions'}"
[model]
base_url = "{primary_url}"
input_usd_per_mtok = 100
{profiles}
""")
    return config


@pytest.mark.parametrize("fields", [
    {},
    {"base_url": "http://user:secret@backup/v1", "model": "backup"},
    {"base_url": "http://backup:invalid/v1", "model": "backup"},
    {"base_url": "http://backup/v1", "model": "backup", "timeout": 0},
    {"base_url": "http://backup/v1", "model": "backup", "output_usd_per_mtok": float("inf")},
])
def test_invalid_fallback_config(fields):
    with pytest.raises(ConfigError, match=r"model\.fallback"):
        parse({"model": {"fallback": fields}})


def test_cli_continues_project_after_provider_fails_mid_task(tmp_path, monkeypatch, capsys):
    config = project_config(tmp_path, """
[model.fallback]
base_url = "http://backup/v1"
model = "backup"
""")
    calls: list[str] = []

    def urlopen(req, *, timeout):
        if req.full_url.endswith("/v1/classify"):
            return io.BytesIO('{"results":[{"scores":{"нет":0}}]}'.encode())
        if req.full_url == "http://primary/v1/models":
            return io.BytesIO(b"{}")
        body = json.loads(req.data)
        host = req.host
        calls.append(host)
        if host == "primary" and len(calls) == 1:
            return response(act("write", path="note.txt", content="test fixture"))
        if host == "primary":
            raise http_error(req.full_url, 503)
        assert host == "backup" and body["model"] == "backup"
        assert "test fixture" in json.dumps(body["messages"])
        if calls.count("backup") == 1:
            return response(act("web_fetch", url="https://example.invalid/"))
        assert "сеть не подключена" in body["messages"][-1]["content"]
        return response(act("finish", summary="Файл готов"))

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    assert main(["run", "--offline", "--mode", "ultra", "--config", str(config), "Создать note.txt"]) == 0
    assert calls == ["primary", "primary", "backup", "backup"]
    assert (tmp_path / "work" / "note.txt").read_text() == "test fixture"
    assert "ответила резервная модель" in capsys.readouterr().out


def test_cli_delegates_project_read_to_mini_with_its_own_price(tmp_path, monkeypatch, capsys):
    config = project_config(tmp_path, """
[model.mini]
base_url = "http://mini/v1"
model = "mini-reader"
input_usd_per_mtok = 20
""")
    calls: list[str] = []

    def urlopen(req, *, timeout):
        if req.full_url.endswith("/v1/classify"):
            return io.BytesIO('{"results":[{"scores":{"нет":0}}]}'.encode())
        if req.full_url == "http://primary/v1/models":
            return io.BytesIO(b"{}")
        body = json.loads(req.data)
        host = req.host
        calls.append(host)
        last_message = body["messages"][-1]["content"]
        if host == "primary":
            if calls.count(host) == 1:
                assert "отдельную модель" in body["messages"][0]["content"]
                return response(act("spawn", role="researcher", goal="Проверить файл"))
            if calls.count(host) == 2:
                return response(act("wait_children"))
            assert "Чтение завершено" in last_message
            return response(act("finish", summary="Проверка завершена"))
        assert host == "mini" and body["model"] == "mini-reader"
        if calls.count(host) == 1:
            return response(act("write", path="denied.txt", content="must not write"))
        assert "Это действие тебе не разрешено." in last_message
        return response(act("finish", summary="Чтение завершено"))

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    assert main(["run", "--offline", "--mode", "ultra", "--config", str(config), "Проверить проект"]) == 0
    assert calls == ["primary", "primary", "mini", "mini", "primary"]
    assert not (tmp_path / "work" / "denied.txt").exists()
    assert "0.0034 USD" in capsys.readouterr().out


@pytest.mark.parametrize(("status", "known_usage", "switches"), [
    (429, True, True),
    (503, True, False),
    (401, False, False),
    (403, False, False),
])
def test_only_eligible_errors_switch_routes(monkeypatch, status, known_usage, switches):
    calls: list[str] = []

    def urlopen(req, *, timeout):
        calls.append(req.host)
        if req.host == "primary":
            raise http_error(req.full_url, status)
        return response(act("finish", summary="ok"))

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    model = routes()
    if switches:
        reply = model.complete_step([], remaining=None, require_known_usage=known_usage)
        assert reply.used_fallback and reply.usage_known
        assert cost_usd(ModelConfig(input_usd_per_mtok=1), reply) == pytest.approx(0.001)
        assert calls == ["primary", "backup"]
    else:
        with pytest.raises(ModelError):
            model.complete_step([], remaining=None, require_known_usage=known_usage)
        assert calls == ["primary"]


def test_fallback_reuses_remaining_deadline_and_reports_uncertain_usage(monkeypatch):
    now = 0.0
    timeouts: list[float] = []

    def urlopen(req, *, timeout):
        nonlocal now
        timeouts.append(timeout)
        if req.host == "primary":
            now += timeout
            raise TimeoutError()
        return response(act("finish", summary="ok"))

    monkeypatch.setattr("sqwidix.model.time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    model = routes()
    with pytest.raises(ModelDeadline):
        model.complete_step([], remaining=2, require_known_usage=False)
    assert timeouts == [2]
    reply = model.complete_step([], remaining=5, require_known_usage=False)
    assert timeouts == [2, 3, 2]
    assert reply.used_fallback and not reply.usage_known


def test_cancel_after_failed_primary_prevents_retry(monkeypatch):
    calls: list[str] = []

    def urlopen(req, *, timeout):
        calls.append(req.host)
        raise http_error(req.full_url, 429)

    monkeypatch.setattr("sqwidix.model.urllib.request.urlopen", urlopen)
    with pytest.raises(ModelError):
        routes().complete_step([], remaining=None, require_known_usage=False, cancelled=lambda: True)
    assert calls == ["primary"]


def test_http_providers_recover_saved_work_after_cli_process_exits(tmp_path):
    calls: list[str] = []
    backup_available = False
    resumed_context: list[dict[str, str]] = []

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/jev/v1/classify":
                payload = '{"results":[{"scores":{"нет":0}}]}'.encode()
            else:
                route = self.path.split("/")[1]
                calls.append(route)
                if calls == ["primary"]:
                    action = act("write", path="note.txt", content="checkpoint marker")
                elif route == "backup" and backup_available:
                    resumed_context.extend(body["messages"])
                    action = act("finish", summary="Задача восстановлена")
                else:
                    self.send_error(503)
                    return
                payload = response(action).getvalue()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        cfg = project_config(tmp_path, f"""
[model.fallback]
base_url = "{base}/backup/v1"
model = "backup"
[jev]
url = "{base}/jev"
""", primary_url=f"{base}/primary/v1")
        cli = [sys.executable, "-m", "sqwidix.cli", "run", "--offline", "--mode", "ultra", "--json", "--wait-window", "0", "--config", str(cfg)]
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            original = subprocess.run([*cli, "Создать note.txt"], capture_output=True, text=True, timeout=10)
            assert original.returncode == 1, original.stderr
            events = [json.loads(line) for line in original.stdout.splitlines()]
            sid = next(event["thread_id"] for event in events if event["type"] == "thread.started")
            assert events[-1]["error"]["message"].startswith("model_error:")

            backup_available = True
            resumed = subprocess.run([*cli, "--resume", sid], capture_output=True, text=True, timeout=10)
            assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        finally:
            server.shutdown()
            thread.join()

    assert calls == ["primary", "primary", "backup", "primary", "backup"]
    assert any("checkpoint marker" in message["content"] for message in resumed_context)
    assert (tmp_path / "work" / "note.txt").read_text() == "checkpoint marker"
