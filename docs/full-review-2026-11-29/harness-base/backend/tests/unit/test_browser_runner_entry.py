"""Вход раннера браузера: список портов, переменные окружения, остановка по сигналу."""

import asyncio
import os
import signal

import pytest

from swarmdeck.browser import runner


def test_browser_ports_default_custom_and_blank_items():
    assert runner.browser_ports(None) == (80, 443)
    assert runner.browser_ports("") == (80, 443)
    assert runner.browser_ports("8080, 8443,") == (8080, 8443)
    with pytest.raises(ValueError):
        runner.browser_ports("http")


def test_main_requires_the_socket_variable(monkeypatch, capsys):
    monkeypatch.delenv("SWARMDECK_BROWSER_RUNNER_SOCKET", raising=False)
    assert runner.main() == 2
    assert "SWARMDECK_BROWSER_RUNNER_SOCKET" in capsys.readouterr().err


def test_main_starts_the_server_on_the_configured_socket(monkeypatch):
    seen = []
    monkeypatch.setenv("SWARMDECK_BROWSER_RUNNER_SOCKET", " /run/swarmdeck/browser.sock ")

    def fake_run(coro):
        seen.append(coro.cr_frame.f_locals["socket_path"])
        coro.close()

    monkeypatch.setattr(runner.asyncio, "run", fake_run)
    assert runner.main() == 0
    assert seen == ["/run/swarmdeck/browser.sock"]


def test_chrome_renderer_uses_the_configured_ports(monkeypatch):
    seen = {}

    class Proxy:
        def __init__(self, resolver, *, allowed_ports):
            seen["ports"] = allowed_ports

    class Renderer:
        def __init__(self, policy, *, egress):
            seen["egress"] = egress

    monkeypatch.setenv("SWARMDECK_BROWSER_PORTS", "443,8443")
    monkeypatch.setattr(runner, "EgressProxy", Proxy)
    monkeypatch.setattr(runner, "ChromeRenderer", Renderer)
    runner.build_chrome_renderer()
    assert seen["ports"] == (443, 8443) and isinstance(seen["egress"], Proxy)


async def test_serve_forever_stops_on_sigterm_and_closes_the_server(monkeypatch, tmp_path):
    events = []

    class Server:
        def __init__(self, renderer, *, socket_path):
            events.append(("init", renderer, socket_path))

        async def start(self):
            events.append("start")
            asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)

        async def aclose(self):
            events.append("close")

    monkeypatch.setattr(runner, "build_chrome_renderer", lambda: "renderer")
    monkeypatch.setattr(runner, "RunnerServer", Server)
    await asyncio.wait_for(runner.serve_forever(str(tmp_path / "s.sock")), 5)
    assert events == [("init", "renderer", str(tmp_path / "s.sock")), "start", "close"]
