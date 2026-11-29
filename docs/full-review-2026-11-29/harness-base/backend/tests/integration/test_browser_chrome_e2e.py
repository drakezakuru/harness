"""C13 сквозь брокер: БД, HTTP-маршруты и настоящий headless Chrome на локальных синтетических страницах.

Имена `*.example.test` сопоставляются с 127.0.0.1 только внутри Chrome (`--host-resolver-rules`), а резолвер брокера видит их
«публичными» (shop) или «внутренними» (internal): так проверяются настоящие проверки адресов, а не заглушки.
"""

import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from sqlalchemy import select

from dontdo.guards import browser as browser_guard
from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.browser.chrome import ChromeRenderer, find_chrome
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.browser import BrowserService
from swarmdeck.testing.runs import start_run

pytestmark = [pytest.mark.pg, pytest.mark.skipif(find_chrome() is None, reason="Chrome не установлен")]
PRODUCER = uuid.UUID(int=914)

PAGES = {
    "/": '<html><body><h1>Магазин</h1><a id="go" href="/offer">Предложение</a><a id="out" href="/to-internal">выход</a>'
         '<input id="q" type="text" oninput="document.getElementById(\'echo\').textContent=this.value"><div id="echo"></div></body></html>',
    "/offer": "<html><body><p>Бесплатные кредиты: 5 USD</p></body></html>",
    "/login": '<html><body><form action="/s"><input id="email" type="email"><input id="pw" type="password"></form></body></html>',
}


class Handler(BaseHTTPRequestHandler):
    internal_port = 0
    hits: list[str] = []

    def log_message(self, *args):
        return

    def do_GET(self):  # noqa: N802
        type(self).hits.append(self.path)
        if self.path == "/to-internal":
            self.send_response(302)
            self.send_header("Location", f"http://internal.example.test:{type(self).internal_port}/admin")
            self.end_headers()
            return
        body = PAGES.get(self.path, "<html><body>нет</body></html>").encode()
        self.send_response(200 if self.path in PAGES else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Resolver:
    async def resolve(self, host: str) -> list[str]:
        return ["10.0.0.5"] if host.startswith("internal.") else ["93.184.216.34"]


@pytest.fixture
def server():
    Handler.hits = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Handler.internal_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
async def stack(sessionmaker, tmp_path, server):
    port = server
    resolver = Resolver()

    async def policy(url: str) -> None:
        await browser_guard.validate_url(url, resolver, allowed_ports=(port,))

    renderer = ChromeRenderer(
        policy, navigation_timeout=20,
        extra_flags=("--host-resolver-rules=MAP shop.example.test 127.0.0.1, MAP internal.example.test 127.0.0.1",),
    )
    service = BrowserService(
        sessionmaker, renderer=renderer, resolver=resolver, storage=ArtifactStorage(tmp_path / "blobs"),
        producer_id=PRODUCER, allowed_ports=(port,),
    )
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), browser=service)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    yield client, f"http://shop.example.test:{port}"
    await client.aclose()
    await renderer.aclose()


def envelope(payload, *, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def test_agent_reads_clicks_types_and_closes_through_the_broker(sessionmaker, stack):
    client, base = stack
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        opened = await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": "e2e"}), headers=headers)
        assert opened.status_code == 200, opened.text
        lease = opened.json()["result"]
        sid = lease["session_id"]

        async def operate(payload, revision):
            response = await client.post(f"/browser/sessions/{sid}/operations", json=envelope(payload, revision=revision), headers=headers)
            return response

        nav = await operate({"kind": "navigate", "args": {"url": base + "/"}}, lease["revision"])
        assert nav.status_code == 200, nav.text
        page = nav.json()["result"]
        assert "Магазин" in page["text"]
        assert "targetId" not in nav.text and "browserContextId" not in nav.text

        typed = await operate({"kind": "type", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "#q"}, "text": "needle"}}, page["revision"])
        assert typed.status_code == 200, typed.text
        assert "needle" not in typed.json()["result"]["text"] and "[redacted]" in typed.json()["result"]["text"]  # введённое брокер вырезает

        clicked = await operate({"kind": "click", "page_ref": page["page_ref"], "args": {"locator": {"kind": "text", "value": "Предложение"}}}, typed.json()["result"]["revision"])
        assert clicked.status_code == 200, clicked.text
        assert "Бесплатные кредиты: 5 USD" in clicked.json()["result"]["text"]

        extract = await operate({"kind": "extract", "page_ref": page["page_ref"], "args": {"max_chars": 20}}, clicked.json()["result"]["revision"])
        assert extract.status_code == 200 and len(extract.json()["result"]["text"]) <= 20


async def test_login_forms_are_allowed_and_internal_redirects_are_refused_end_to_end(sessionmaker, stack, server):
    client, base = stack
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = (await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": "e2e"}), headers=headers)).json()["result"]
        sid = lease["session_id"]

        async def operate(payload, revision):
            return await client.post(f"/browser/sessions/{sid}/operations", json=envelope(payload, revision=revision), headers=headers)

        login = await operate({"kind": "navigate", "args": {"url": base + "/login"}}, lease["revision"])
        assert login.status_code == 200, login.text
        page = login.json()["result"]
        # канон 2026-10-15: формы входа — штатная работа, ввод разрешён
        typed = await operate({"kind": "type", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "#email"}, "text": "a@b.c"}}, page["revision"])
        assert typed.status_code == 200, typed.text

        home = await operate({"kind": "navigate", "args": {"url": base + "/"}}, (await client.get(f"/browser/sessions/{sid}", headers=headers)).json()["result"]["revision"])
        assert home.status_code == 200, home.text
        hit = home.json()["result"]
        Handler.hits.clear()
        bounced = await operate({"kind": "click", "page_ref": hit["page_ref"], "args": {"locator": {"kind": "css", "value": "#out"}}}, hit["revision"])
        assert bounced.status_code in (403, 409, 502, 503), bounced.text
        assert "/admin" not in Handler.hits  # на внутренний адрес запрос не ушёл
        async with transaction(sessionmaker) as db:
            states = list(await db.scalars(select(ExternalOperation.state).where(ExternalOperation.kind == "browser_action")))
        assert "dispatched" not in states


async def test_a_missing_element_is_a_clean_refusal_not_an_unknown_outcome(sessionmaker, stack):
    client, base = stack
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client:
        lease = (await client.post("/browser/sessions", json=envelope({"mode": "interact", "purpose": "e2e"}), headers=headers)).json()["result"]
        sid = lease["session_id"]
        nav = await client.post(f"/browser/sessions/{sid}/operations", json=envelope({"kind": "navigate", "args": {"url": base + "/"}}, revision=lease["revision"]), headers=headers)
        page = nav.json()["result"]
        miss = await client.post(
            f"/browser/sessions/{sid}/operations",
            json=envelope({"kind": "click", "page_ref": page["page_ref"], "args": {"locator": {"kind": "css", "value": "#нет-такого"}}}, revision=page["revision"]),
            headers=headers,
        )
        assert miss.status_code == 422 and miss.json()["error"]["code"] == "validation_error", miss.text
        async with transaction(sessionmaker) as db:
            states = list(await db.scalars(select(ExternalOperation.state).where(ExternalOperation.kind == "browser_action")))
        assert "unknown" not in states and "dispatched" not in states
        status = (await client.get(f"/browser/sessions/{sid}", headers=headers)).json()["result"]
        retry = await client.post(
            f"/browser/sessions/{sid}/operations",
            json=envelope({"kind": "click", "page_ref": page["page_ref"], "args": {"locator": {"kind": "text", "value": "Предложение"}}}, revision=status["revision"]),
            headers=headers,
        )
        assert retry.status_code == 200, retry.text  # исправленный запрос после отказа проходит: сессия и ревизия живы
