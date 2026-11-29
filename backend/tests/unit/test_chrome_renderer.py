"""ChromeRenderer на настоящем headless Chrome и локальных синтетических страницах (без внешней сети)."""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from swarmdeck.browser.cdp import RendererError, RendererLost
from swarmdeck.browser.chrome import ChromeRenderer, find_chrome
from swarmdeck.wire.c13_browser import Locator

pytestmark = pytest.mark.skipif(find_chrome() is None, reason="Chrome не установлен")

PAGES = {
    "/": '<html><body><h1>Главная</h1><p>Привет, мир</p><a id="next" href="/two">дальше</a>'
         '<a id="pop" href="/two" target="_blank">окно</a><a id="dl" href="/file.bin">файл</a>'
         '<button id="b" onclick="document.getElementById(\'out\').textContent=\'нажато\'">Нажми</button><div id="out"></div>'
         '<input id="q" type="text" oninput="document.getElementById(\'echo\').textContent=this.value"><div id="echo"></div>'
         '<span style="display:none">скрытый текст</span></body></html>',
    "/hidden": '<html><body><p>видно</p><p style="opacity:0">прозрачный</p><p aria-hidden="true">скрытый-aria</p>'
               '<p style="position:absolute;left:-9999px">за-экраном</p><p style="font-size:0">нулевой-шрифт</p><p hidden>атрибут</p>'
               '<p style="display:none">дисплей-нет</p></body></html>',
    "/selfclose": "<html><body><script>window.close()</script></body></html>",
    "/openers": "".join(f'<a id="o{i}" target="_blank" href="/selfclose">{i}</a>' for i in range(20)),
    "/overlay": '<html><body><div id="wrap" style="position:relative" onclick="document.title=\'wrap\'"><button id="b" style="position:relative;z-index:-1">кнопка</button></div></body></html>',
    "/big": "<html><body>" + "<p>" + "x" * 1000 + "</p>" * 1 + "".join("<p>" + "y" * 1000 + "</p>" for _ in range(3000)) + "</body></html>",
    "/two": "<html><body><p>вторая страница</p></body></html>",
    "/login": '<html><body><form action="/session"><input name="email" type="email"><input name="pw" type="password">'
              '<button>Войти</button></form></body></html>',
    "/register": '<html><body><form id="signup-form"><input name="email"><input type="password"><input type="password" name="confirm">'
                 '<button>Создать</button></form></body></html>',
    "/search": '<html><body><form role="search"><input id="s" type="search" name="q"></form><a id="lnk" href="/two">ссылка</a></body></html>',
    "/pay": '<html><body><form><input id="num" name="card-number"><button>Pay</button></form></body></html>',
}


class Handler(BaseHTTPRequestHandler):
    log: list[str] = []
    forbidden_port = 0

    def log_message(self, *args):  # noqa: D401
        return

    def do_GET(self):  # noqa: N802
        type(self).log.append(self.path)
        path = urlsplit(self.path).path
        if path == "/slow":
            import time

            time.sleep(8)
            self.send_response(200)
            self.end_headers()
            return
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/two")
            self.end_headers()
            return
        if path == "/redirect-blocked":
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{type(self).forbidden_port}/secret")
            self.end_headers()
            return
        if path == "/file.bin":
            body = b"x" * 2048
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", 'attachment; filename="data.bin"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/setcookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "sid=abc123; Path=/")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            body = b"<html><body>cookie set</body></html>"
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/whoami":
            body = f"<html><body>cookie={self.headers.get('Cookie', '')}</body></html>".encode()
        elif path == "/popup-forbidden":
            body = f'<html><body><a id="bad" target="_blank" href="http://127.0.0.1:{type(self).forbidden_port}/popup">x</a></body></html>'.encode()
        elif path == "/subresource":
            body = f'<html><body><p>есть картинка</p><img src="http://127.0.0.1:{type(self).forbidden_port}/pixel.png"></body></html>'.encode()
        elif path in PAGES:
            body = PAGES[path].encode()
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Forbidden(BaseHTTPRequestHandler):
    hits: list[str] = []

    def log_message(self, *args):
        return

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def servers():
    Handler.log = []
    Forbidden.hits = []
    allowed = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    forbidden = ThreadingHTTPServer(("127.0.0.1", 0), Forbidden)
    Handler.forbidden_port = forbidden.server_address[1]
    for server in (allowed, forbidden):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{allowed.server_address[1]}", forbidden.server_address[1]
    for server in (allowed, forbidden):
        server.shutdown()
        server.server_close()


class Denied(Exception):
    pass


@pytest.fixture
async def renderer(servers):
    _, forbidden_port = servers
    checked: list[str] = []

    async def policy(url: str) -> None:
        checked.append(url)
        if urlsplit(url).port == forbidden_port:
            raise Denied(url)

    instance = ChromeRenderer(policy, navigation_timeout=20)
    instance.checked = checked  # type: ignore[attr-defined]
    yield instance
    await instance.aclose()


async def approve_all(url: str) -> None:
    return None


def css(value: str) -> Locator:
    return Locator(kind="css", value=value)


async def test_navigate_extracts_visible_text_and_links_but_not_hidden_content(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(handle, page_handle=None, url=base + "/", approve_redirect=approve_all)
    assert seen.final_url == base + "/" and "Привет, мир" in seen.text and "скрытый текст" not in seen.text
    assert base + "/two" in seen.links and seen.page_handle
    again = await renderer.extract(handle, page_handle=seen.page_handle, max_chars=10)
    assert len(again.text) <= 10
    await renderer.close_context(handle)


async def test_redirect_hops_go_through_the_broker_and_a_refused_hop_never_reaches_the_server(renderer, servers):
    base, forbidden_port = servers
    handle = await renderer.open_context(mode="observe")
    hops: list[str] = []

    async def approve(url: str) -> None:
        hops.append(url)

    seen = await renderer.navigate(handle, page_handle=None, url=base + "/redirect", approve_redirect=approve)
    assert hops == [base + "/two"] and seen.redirects == (base + "/two",) and "вторая страница" in seen.text

    with pytest.raises(Denied):
        await renderer.navigate(handle, page_handle=seen.page_handle, url=base + "/redirect-blocked", approve_redirect=approve_all)
    assert Forbidden.hits == []
    assert any(f":{forbidden_port}/secret" in url for url in renderer.checked)  # проверка была, запрос — нет


async def test_subresources_are_checked_too_and_blocked_ones_are_never_fetched(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(handle, page_handle=None, url=base + "/subresource", approve_redirect=approve_all)
    assert "есть картинка" in seen.text and seen.metadata["blocked_requests"] >= 1
    assert Forbidden.hits == []


async def test_non_http_schemes_and_files_cannot_be_opened(renderer):
    handle = await renderer.open_context(mode="observe")
    for url in ("file:///etc/passwd", "ftp://127.0.0.1/x", "chrome://version"):
        with pytest.raises(RendererError):
            await renderer.navigate(handle, page_handle=None, url=url, approve_redirect=approve_all)
    assert not any(url.startswith(("file", "ftp", "chrome")) for url in renderer.checked)


async def test_click_type_and_popups(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/", approve_redirect=approve_all)).page_handle

    clicked = await renderer.click(handle, page_handle=page, locator=Locator(kind="role", value="button"), approve_redirect=approve_all)
    assert "нажато" in clicked.text
    typed = await renderer.type_text(handle, page_handle=page, locator=css("#q"), text="привет", approve_redirect=approve_all)
    assert "привет" in typed.text

    popup = await renderer.click(handle, page_handle=page, locator=css("#pop"), approve_redirect=approve_all)
    assert len(popup.new_pages) == 1 and popup.new_pages[0].final_url == base + "/two"
    popup_text = await renderer.extract(handle, page_handle=popup.new_pages[0].handle, max_chars=1000)
    assert "вторая страница" in popup_text.text

    moved = await renderer.click(handle, page_handle=page, locator=Locator(kind="text", value="дальше"), approve_redirect=approve_all)
    assert moved.final_url == base + "/two" and "вторая страница" in moved.text
    with pytest.raises(RendererError):
        await renderer.click(handle, page_handle=page, locator=css("#нет-такого"), approve_redirect=approve_all)


async def test_a_popup_pointing_to_a_forbidden_address_is_blocked_before_any_request(renderer, servers):
    base, forbidden_port = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/popup-forbidden", approve_redirect=approve_all)).page_handle
    await renderer.click(handle, page_handle=page, locator=css("#bad"), approve_redirect=approve_all)
    await asyncio.sleep(0.5)
    assert Forbidden.hits == []
    assert any(f":{forbidden_port}/popup" in url for url in renderer.checked)


async def test_inspect_classifies_forms_conservatively(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    cases = [
        ("/login", "input[name=email]", "login", "email"),
        ("/login", "input[name=pw]", "login", "password"),
        ("/register", "input[name=email]", "registration", "text"),
        ("/search", "#s", "search", "search"),
        ("/search", "#lnk", "navigation", None),
        ("/pay", "#num", "payment", "text"),
        ("/", "#b", "content", "submit"),
    ]
    page = None
    for path, selector, form, input_type in cases:
        page = (await renderer.navigate(handle, page_handle=page, url=base + path, approve_redirect=approve_all)).page_handle
        seen = await renderer.inspect(handle, page_handle=page, locator=css(selector))
        assert seen.form_kind == form, (path, selector, seen)
        assert seen.input_type == input_type, (path, selector, seen)


async def test_password_fields_are_never_filled_even_when_asked_directly(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/login", approve_redirect=approve_all)).page_handle
    with pytest.raises(RendererError):
        await renderer.type_text(handle, page_handle=page, locator=css("input[name=pw]"), text="x", approve_redirect=approve_all)


async def test_contexts_do_not_share_cookies_and_closing_one_leaves_the_other(renderer, servers):
    base, _ = servers
    first = await renderer.open_context(mode="observe")
    second = await renderer.open_context(mode="observe")
    await renderer.navigate(first, page_handle=None, url=base + "/setcookie", approve_redirect=approve_all)
    mine = await renderer.navigate(first, page_handle=None, url=base + "/whoami", approve_redirect=approve_all)
    other = await renderer.navigate(second, page_handle=None, url=base + "/whoami", approve_redirect=approve_all)
    assert "sid=abc123" in mine.text and "sid=abc123" not in other.text
    await renderer.close_context(first)
    assert "cookie=" in (await renderer.extract(second, page_handle=None, max_chars=100)).text
    with pytest.raises(RendererLost):
        await renderer.extract(first, page_handle=None, max_chars=100)


async def test_screenshot_respects_the_size_cap(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    await renderer.navigate(handle, page_handle=None, url=base + "/", approve_redirect=approve_all)
    shot = await renderer.screenshot(handle, page_handle=None, max_bytes=5_000_000)
    assert shot.artifact is not None and shot.artifact.startswith(b"\x89PNG") and shot.mime_type == "image/png"
    with pytest.raises(RendererError):
        await renderer.screenshot(handle, page_handle=None, max_bytes=100)


async def test_download_returns_bytes_under_the_cap_and_refuses_larger_files(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/", approve_redirect=approve_all)).page_handle
    got = await renderer.download(handle, page_handle=page, locator=css("#dl"), approve_redirect=approve_all, max_bytes=10_000)
    assert got.artifact == b"x" * 2048 and got.metadata["filename"] == "data.bin"
    with pytest.raises(RendererError):
        await renderer.download(handle, page_handle=page, locator=css("#dl"), approve_redirect=approve_all, max_bytes=100)


async def test_a_dead_browser_is_reported_as_lost_and_the_next_context_starts_a_fresh_one(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    renderer._conn._process.kill()  # noqa: SLF001
    for _ in range(50):
        if not renderer.alive:
            break
        await asyncio.sleep(0.1)
    assert not renderer.alive
    with pytest.raises(RendererLost):
        await renderer.extract(handle, page_handle=None, max_chars=10)
    fresh = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(fresh, page_handle=None, url=base + "/two", approve_redirect=approve_all)
    assert "вторая страница" in seen.text


async def test_only_visible_text_reaches_the_model(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(handle, page_handle=None, url=base + "/hidden", approve_redirect=approve_all)
    assert "видно" in seen.text
    for hidden in ("прозрачный", "скрытый-aria", "за-экраном", "нулевой-шрифт", "атрибут", "дисплей-нет"):
        assert hidden not in seen.text, hidden


async def test_the_text_limit_is_applied_inside_the_page_and_a_huge_page_does_not_kill_the_channel(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(handle, page_handle=None, url=base + "/big", approve_redirect=approve_all)
    assert len(seen.text) <= 200_000 and renderer.alive
    short = await renderer.extract(handle, page_handle=seen.page_handle, max_chars=50)
    assert len(short.text) <= 50 and renderer.alive


async def test_closed_pages_do_not_use_up_the_context_limit(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/openers", approve_redirect=approve_all)).page_handle
    for index in range(20):  # больше предела страниц: каждое окно закрывает себя само
        await renderer.click(handle, page_handle=page, locator=css(f"#o{index}"), approve_redirect=approve_all)
    await asyncio.sleep(0.5)
    assert len(renderer._contexts[handle].pages) < 8  # noqa: SLF001
    again = await renderer.navigate(handle, page_handle=page, url=base + "/two", approve_redirect=approve_all)
    assert "вторая страница" in again.text


async def test_a_click_is_refused_when_an_ancestor_covers_the_element(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/overlay", approve_redirect=approve_all)).page_handle
    with pytest.raises(RendererError, match="перекрыт"):
        await renderer.click(handle, page_handle=page, locator=css("#b"), approve_redirect=approve_all)


async def test_the_browser_dying_in_the_middle_of_a_navigation_is_reported_as_lost(renderer, servers):
    base, _ = servers
    handle = await renderer.open_context(mode="observe")

    async def kill_soon():
        await asyncio.sleep(1.0)
        renderer._conn._process.kill()  # noqa: SLF001

    killer = asyncio.create_task(kill_soon())
    with pytest.raises(RendererLost):
        await renderer.navigate(handle, page_handle=None, url=base + "/slow", approve_redirect=approve_all)
    await killer


# ---- через egress-прокси: имена разрешает прокси, а не Chrome ---------------------------------------------------


class ProxyResolver:
    async def resolve(self, host: str) -> list[str]:
        return ["10.0.0.5"] if host.startswith("inner.") else ["93.184.216.34"]


@pytest.fixture
async def proxied(servers):
    import asyncio as aio

    from swarmdeck.browser.egress import EgressProxy

    base, forbidden_port = servers
    allowed_port = int(base.rsplit(":", 1)[1])
    reached: list[tuple[str, int]] = []

    async def connect(ip, port):  # «публичные» адреса ведут на локальные серверы; запрещённый порт — на сервер-ловушку
        reached.append((ip, port))
        return await aio.open_connection("127.0.0.1", port)

    async def policy(url: str) -> None:  # политика renderer'а нарочно всё пропускает: проверяет ли прокси — вот что здесь важно
        return None

    proxy = EgressProxy(ProxyResolver(), allowed_ports=(allowed_port,), connect=connect)
    instance = ChromeRenderer(
        policy, navigation_timeout=20, egress=proxy,
        # Chrome «знает» оба имени как 127.0.0.1 — но с прокси своих DNS-запросов для назначения не делает
        extra_flags=("--host-resolver-rules=MAP * 127.0.0.1",),
    )
    yield instance, f"http://shop.example.test:{allowed_port}", reached, forbidden_port
    await instance.aclose()
    await proxy.aclose()


async def test_pages_load_through_the_proxy_with_the_name_resolved_by_the_proxy(proxied):
    renderer, base, reached, _ = proxied
    handle = await renderer.open_context(mode="observe")
    seen = await renderer.navigate(handle, page_handle=None, url=base + "/two", approve_redirect=approve_all)
    assert "вторая страница" in seen.text
    assert reached and reached[0][0] == "93.184.216.34"


async def test_a_name_the_proxy_resolves_to_a_private_address_is_blocked_even_if_chrome_would_resolve_it_to_loopback(proxied):
    renderer, base, reached, _ = proxied
    handle = await renderer.open_context(mode="observe")
    inner = base.replace("shop.", "inner.")
    with pytest.raises(RendererError):
        await renderer.navigate(handle, page_handle=None, url=inner + "/two", approve_redirect=approve_all)
    assert Handler.log == [] and not any(ip.startswith("10.") for ip, _ in reached)


async def test_websocket_to_a_forbidden_port_never_reaches_the_server(proxied):
    renderer, base, reached, forbidden_port = proxied
    handle = await renderer.open_context(mode="act")
    page = (await renderer.navigate(handle, page_handle=None, url=base + "/two", approve_redirect=approve_all)).page_handle
    await renderer._evaluate(  # noqa: SLF001
        renderer._page(renderer._context(handle), page), f"new WebSocket('ws://shop.example.test:{forbidden_port}/ws'); 1"
    )
    await asyncio.sleep(1.0)
    assert Forbidden.hits == []
