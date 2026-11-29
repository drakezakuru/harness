"""Раннер браузера и его клиент: протокол по unix-сокету, соответствие ошибок, права на сокет."""

import json
import os
import stat

import pytest

from dontdo.guards.base import GuardViolation
from swarmdeck.browser.cdp import RendererError, RendererLost
from swarmdeck.browser.remote import RemoteRenderer
from swarmdeck.browser.renderer import RawObservation, RawPage, RendererRefused
from swarmdeck.browser.runner import RunnerServer
from swarmdeck.testing.browser import FakeRenderer
from swarmdeck.wire.c13_browser import Locator

LOCATOR = Locator(kind="css", value="#x")


async def approve(url: str) -> None:
    raise AssertionError("колбэк брокера по сокету не вызывается")


class Scripted(FakeRenderer):
    def __init__(self) -> None:
        super().__init__()
        self.fail: BaseException | None = None

    async def navigate(self, handle, *, page_handle, url, approve_redirect):
        if self.fail is not None:
            raise self.fail
        return await super().navigate(handle, page_handle=page_handle, url=url, approve_redirect=approve_redirect)

    async def aclose(self):
        return None


@pytest.fixture
async def stack(tmp_path):
    renderer = Scripted()
    path = str(tmp_path / "run" / "renderer.sock")
    server = RunnerServer(renderer, socket_path=path)
    await server.start()
    client = RemoteRenderer(path, call_timeout=5)
    yield renderer, client, path
    await client.aclose()
    await server.aclose()


async def test_observations_round_trip_including_binary_artifacts_and_popups(stack):
    renderer, client, _ = stack
    renderer.next_observation = RawObservation(
        final_url="https://shop.example/", text="Привет", links=("https://shop.example/a",), page_handle="p1", artifact=b"\x89PNG\x00\xff",
        mime_type="image/png", redirects=("https://shop.example/r",), new_pages=(RawPage("p2", "https://shop.example/pop"),),
        metadata={"blocked_requests": 2},
    )
    handle = await client.open_context(mode="observe")
    got = await client.navigate(handle, page_handle=None, url="https://shop.example/", approve_redirect=approve)
    assert got == renderer.next_observation
    shot = await client.screenshot(handle, page_handle="p1", max_bytes=1000)
    assert shot.artifact == b"\x89PNG\x00\xff"
    seen = await client.inspect(handle, page_handle="p1", locator=LOCATOR)
    assert seen.form_kind == "content" and seen.input_type == "text"
    await client.type_text(handle, page_handle="p1", locator=LOCATOR, text="abc", approve_redirect=approve)
    await client.close_context(handle)
    assert renderer.calls[:2] == ["open_context", "navigate"] and renderer.calls[-1] == "close_context"


async def test_errors_keep_their_meaning_across_the_socket(stack):
    renderer, client, _ = stack
    handle = await client.open_context(mode="observe")
    renderer.fail = RendererRefused("элемент не найден")
    with pytest.raises(RendererRefused, match="элемент не найден"):
        await client.navigate(handle, page_handle=None, url="https://a.example/", approve_redirect=approve)
    renderer.fail = GuardViolation("B38", "секретная подробность")
    from swarmdeck.wire.errors import ErrorCode, SwarmError

    with pytest.raises(SwarmError) as policy:
        await client.navigate(handle, page_handle=None, url="https://a.example/", approve_redirect=approve)
    assert policy.value.code is ErrorCode.forbidden and "секретная" not in str(policy.value)
    renderer.fail = RendererLost("браузер упал")
    with pytest.raises(RendererLost):
        await client.navigate(handle, page_handle=None, url="https://a.example/", approve_redirect=approve)
    renderer.fail = RuntimeError("внутреннее /srv/secret/path")
    with pytest.raises(RendererError) as unknown:
        await client.navigate(handle, page_handle=None, url="https://a.example/", approve_redirect=approve)
    assert "/srv/secret" not in str(unknown.value) and not isinstance(unknown.value, RendererRefused)  # исход неясен, подробности не уходят


async def test_the_socket_is_group_private_and_unknown_methods_are_refused(stack):
    _, client, path = stack
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o660
    with pytest.raises(RendererRefused):
        await client._call("shutdown")  # noqa: SLF001


async def test_a_missing_or_dropped_runner_is_reported_as_lost(tmp_path, stack):
    _, client, path = stack
    gone = RemoteRenderer(str(tmp_path / "none.sock"), call_timeout=2)
    with pytest.raises(RendererLost):
        await gone.open_context(mode="observe")
    handle = await client.open_context(mode="observe")
    client._writer.close()  # noqa: SLF001
    os.unlink(path)  # раннер «перезапущен»: новое соединение невозможно, пока он не вернулся
    with pytest.raises(RendererLost):
        await client.close_context(handle)


async def test_real_chrome_behind_the_runner_reads_pages_and_refuses_missing_elements(tmp_path):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from swarmdeck.browser.chrome import ChromeRenderer, find_chrome

    if find_chrome() is None:
        pytest.skip("Chrome не установлен")

    class Page(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_GET(self):  # noqa: N802
            body = "<html><body><h1>Через раннер</h1><button id='b'>ok</button></body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    async def policy(url: str) -> None:
        return None

    renderer = ChromeRenderer(policy, navigation_timeout=20)
    path = str(tmp_path / "r.sock")
    server = RunnerServer(renderer, socket_path=path)
    await server.start()
    client = RemoteRenderer(path, call_timeout=60)
    try:
        handle = await client.open_context(mode="interact")
        seen = await client.navigate(handle, page_handle=None, url=f"http://127.0.0.1:{httpd.server_address[1]}/", approve_redirect=approve)
        assert "Через раннер" in (seen.text or "") and seen.page_handle
        with pytest.raises(RendererRefused):
            await client.click(handle, page_handle=seen.page_handle, locator=Locator(kind="css", value="#нет"), approve_redirect=approve)
        ok = await client.click(handle, page_handle=seen.page_handle, locator=Locator(kind="css", value="#b"), approve_redirect=approve)
        assert ok.final_url
    finally:
        await client.aclose()
        await server.aclose()
        httpd.shutdown()
        httpd.server_close()


async def test_contexts_of_a_dropped_client_are_closed_and_the_port_list_is_shared(stack):
    import asyncio

    from swarmdeck.browser.runner import browser_ports

    renderer, client, path = stack
    await client.open_context(mode="observe")
    await client.open_context(mode="observe")
    assert renderer.calls.count("open_context") == 2
    await client.aclose()  # клиент пропал, не закрыв контексты
    for _ in range(50):
        if renderer.calls.count("close_context") == 2:
            break
        await asyncio.sleep(0.05)
    assert renderer.calls.count("close_context") == 2
    assert browser_ports(None) == (80, 443) and browser_ports("80, 443,8080") == (80, 443, 8080)


async def _raw(path):
    import asyncio

    return await asyncio.open_unix_connection(path)


async def _line(reader):
    import asyncio

    return json.loads(await asyncio.wait_for(reader.readline(), 5))


async def test_runner_ignores_malformed_lines_and_still_answers(stack):
    _, _, path = stack
    reader, writer = await _raw(path)
    writer.write('не json\n[]\n{"method":"x"}\n'.encode())
    writer.write('{"id":1,"method":"нет_такого","args":{}}\n'.encode())
    await writer.drain()
    reply = await _line(reader)
    assert reply["id"] == 1 and reply["error"]["kind"] == "refused"
    writer.close()


async def test_runner_missing_args_is_generic_error_without_details(stack):
    _, _, path = stack
    reader, writer = await _raw(path)
    writer.write(b'{"id":2,"method":"navigate","args":{}}\n')
    await writer.drain()
    reply = await _line(reader)
    assert reply == {"id": 2, "error": {"kind": "error", "message": "KeyError"}}
    writer.close()


async def test_runner_closes_contexts_when_connection_drops(stack):
    import asyncio

    renderer, _, path = stack
    closed = []
    real = renderer.close_context

    async def spy(handle):
        closed.append(handle)
        return await real(handle)

    renderer.close_context = spy
    reader, writer = await _raw(path)
    writer.write(b'{"id":1,"method":"open_context","args":{"mode":"observe"}}\n')
    await writer.drain()
    handle = (await _line(reader))["ok"]
    writer.close()
    for _ in range(50):
        if closed:
            break
        await asyncio.sleep(0.05)
    assert closed == [handle]


async def test_runner_explicit_close_context_is_not_closed_twice(stack):
    import asyncio

    renderer, _, path = stack
    closed = []
    real = renderer.close_context

    async def spy(handle):
        closed.append(handle)
        return await real(handle)

    renderer.close_context = spy
    reader, writer = await _raw(path)
    writer.write(b'{"id":1,"method":"open_context","args":{"mode":"observe"}}\n')
    await writer.drain()
    handle = (await _line(reader))["ok"]
    writer.write((json.dumps({"id": 2, "method": "close_context", "args": {"handle": handle}}) + "\n").encode())
    await writer.drain()
    assert (await _line(reader))["ok"] is None
    writer.close()
    await asyncio.sleep(0.3)
    assert closed == [handle]


def test_browser_ports_default_custom_and_blank_items():
    from swarmdeck.browser.runner import browser_ports

    assert browser_ports(None) == (80, 443)
    assert browser_ports("") == (80, 443)
    assert browser_ports("8080, 8443,") == (8080, 8443)


def test_runner_main_requires_socket_env(monkeypatch, capsys):
    from swarmdeck.browser import runner

    monkeypatch.delenv("SWARMDECK_BROWSER_RUNNER_SOCKET", raising=False)
    assert runner.main() == 2
    assert "SWARMDECK_BROWSER_RUNNER_SOCKET" in capsys.readouterr().err


def test_runner_main_starts_serve_forever_with_socket(monkeypatch):
    from swarmdeck.browser import runner

    seen = []

    async def fake_serve(path):
        seen.append(path)

    monkeypatch.setenv("SWARMDECK_BROWSER_RUNNER_SOCKET", " /tmp/x.sock ")
    monkeypatch.setattr(runner, "serve_forever", fake_serve)
    assert runner.main() == 0 and seen == ["/tmp/x.sock"]
