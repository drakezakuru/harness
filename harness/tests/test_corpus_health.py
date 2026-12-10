"""`corpus.py health` against a local mock provider: no network, no keys."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from checks.corpus import check_health, main


class _State:
    status = 200
    body: dict | None = None
    delay = 0.0
    seen_auth: list[str] = []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - http.server API
        _State.seen_auth.append(self.headers.get("Authorization", ""))
        if _State.delay:
            time.sleep(_State.delay)
        payload = json.dumps(_State.body or {}).encode()
        self.send_response(_State.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args: object) -> None:  # keep the test output quiet
        return


@contextlib.contextmanager
def _server():
    _State.status, _State.body, _State.delay, _State.seen_auth = 200, None, 0.0, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def _profile(tmp_path: Path, port: int, *, key: str = "test-key", bare: bool = False) -> Path:
    key_file = tmp_path / "key"
    key_file.write_text((key if bare else f"SQWIDIX_API_KEY={key}") + "\n", encoding="utf-8")
    path = tmp_path / "profile.toml"
    path.write_text(
        f'[model]\nbase_url = "http://127.0.0.1:{port}/v1"\nmodel = "test/model"\n'
        f'key_file = "{key_file}"\n', encoding="utf-8")
    return path


def test_health_reports_ok_and_model_listed(tmp_path):
    with _server() as port:
        _State.body = {"data": [{"id": "other/model"}, {"id": "test/model"}]}
        result = check_health(_profile(tmp_path, port))
    assert result["ok"] is True
    assert result["model_listed"] is True
    assert result["http_status"] == 200
    assert _State.seen_auth == ["Bearer test-key"]


def test_health_reports_ok_without_the_model_in_the_catalog(tmp_path):
    with _server() as port:
        _State.body = {"data": [{"id": "other/model"}]}
        result = check_health(_profile(tmp_path, port))
    assert result["ok"] is True
    assert result["model_listed"] is False


def test_health_reports_http_error(tmp_path):
    with _server() as port:
        _State.status = 500
        result = check_health(_profile(tmp_path, port))
    assert result["ok"] is False
    assert result["http_status"] == 500
    assert "HTTP 500" in result["error"]


def test_health_reports_a_timeout(tmp_path):
    with _server() as port:
        _State.delay = 1.0
        result = check_health(_profile(tmp_path, port), timeout=0.2)
    assert result["ok"] is False
    assert result["error"] and ("timed out" in result["error"] or "Timeout" in result["error"])


def test_health_exit_codes(tmp_path, capsys):
    with _server() as port:
        profile = _profile(tmp_path, port)
        _State.body = {"data": [{"id": "test/model"}]}
        assert main(["health", "--config", str(profile), "--json"]) == 0
        _State.status = 503
        assert main(["health", "--config", str(profile), "--json"]) == 1
    broken = tmp_path / "broken.toml"
    broken.write_text("[workspace]\nroot = 'x'\n", encoding="utf-8")
    assert main(["health", "--config", str(broken), "--json"]) == 2
    assert "no [model] section" in capsys.readouterr().err


def test_health_exit_2_when_the_key_file_is_missing(tmp_path):
    profile = tmp_path / "profile.toml"
    profile.write_text(
        '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\nkey_file = "%s"\n'
        % (tmp_path / "absent.key"), encoding="utf-8")
    assert main(["health", "--config", str(profile)]) == 2


@pytest.mark.parametrize("profile_text", [
    '[model]\nmodel = "m"\nkey_file = "k"\n',
    '[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\n',
])
def test_health_rejects_incomplete_profiles(tmp_path, profile_text):
    profile = tmp_path / "profile.toml"
    profile.write_text(profile_text, encoding="utf-8")
    with pytest.raises(ValueError):
        check_health(profile)


def test_health_reads_key_value_and_bare_key_files(tmp_path):
    with _server() as port:
        _State.body = {"data": [{"id": "test/model"}]}
        assert check_health(_profile(tmp_path, port))["ok"] is True
        assert _State.seen_auth[-1] == "Bearer test-key"
        bare = _profile(tmp_path, port, key="bare-key", bare=True)
        assert check_health(bare)["ok"] is True
        assert _State.seen_auth[-1] == "Bearer bare-key"


def test_health_reads_the_harness_alias(tmp_path):
    key_file = tmp_path / "alias.key"
    key_file.write_text('HARNESS_API_KEY="quoted-key"\n', encoding="utf-8")
    profile = tmp_path / "alias.toml"
    profile.write_text(
        f'[model]\nbase_url = "http://127.0.0.1:9/v1"\nmodel = "m"\nkey_file = "{key_file}"\n',
        encoding="utf-8")
    from checks.corpus import _health_config
    assert _health_config(profile)["key"] == "quoted-key"
