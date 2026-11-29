"""Инструменты агента `/tools/fetch` и `/tools/search`: права, идемпотентность, SSRF-граница, артефакты (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.services import system
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import SearchItem, ToolService
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=71)
PAGE = "<html><body>Бесплатные кредиты $80</body></html>"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class FakeResolver:
    def __init__(self, mapping=None):
        self.mapping, self.calls = mapping or {}, 0

    async def resolve(self, host):
        self.calls += 1
        return self.mapping.get(host, ["93.184.216.34"])


class FakeSearch:
    def __init__(self, items=None, fail=False):
        self.items, self.fail, self.calls = items, fail, 0

    async def search(self, query, *, language, limit):
        self.calls += 1
        if self.fail:
            raise RuntimeError("секрет-провайдера-в-ошибке")
        return self.items if self.items is not None else [SearchItem("Acme", "https://acme.example/free", "кредиты")]


class Chunks(httpx.AsyncByteStream):
    """Потоковое тело, как у настоящего транспорта (content= у httpx считается уже прочитанным)."""

    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def aclose(self):
        pass


class PageTransport(httpx.AsyncBaseTransport):
    def __init__(self, sent):
        self.sent = sent

    async def handle_async_request(self, request):
        self.sent.append(str(request.url))
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(PAGE.encode()))


def page_transport(sent):
    return PageTransport(sent)


@pytest.fixture
def make_client(sessionmaker, tmp_path):
    def build(*, resolver=None, search=None, sent=None):
        storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
        tools = ToolService(
            sessionmaker, storage=storage, producer_id=PRODUCER, resolver=resolver or FakeResolver(),
            transport=page_transport([] if sent is None else sent), search=search,
        )
        app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return build


def body(payload, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": None, "payload": payload}


def bearer(run):
    return {"Authorization": f"Bearer {run.run_token}"}


async def ops_of(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        return list(await session.scalars(select(ExternalOperation).order_by(ExternalOperation.prepared_at)))


async def test_fetch_stores_an_artifact_returns_truncated_text_and_a_repeat_does_not_touch_the_network(sessionmaker, owner_sessionmaker, make_client):
    run = await start_run(sessionmaker, capabilities=("task.control", "tools.fetch"))
    sent = []
    command = uuid.uuid4()
    async with make_client(sent=sent) as client:
        first = await client.post("/tools/fetch", json=body({"url": "https://acme.example/free", "max_chars": 10}, command), headers=bearer(run))
        assert first.status_code == 200, first.text
        result = first.json()["result"]
        item = result["items"][0]
        assert item["status"] == 200 and item["truncated"] is True and len(item["text"]) == 10
        assert "text_truncated" in result["limitations"] and len(result["artifact_ids"]) == 1
        again = await client.post("/tools/fetch", json=body({"url": "https://acme.example/free", "max_chars": 10}, command), headers=bearer(run))
        assert again.status_code == 200 and again.json()["result"]["operation_id"] == result["operation_id"]
        assert again.json()["result"]["artifact_ids"] == result["artifact_ids"]
    assert len(sent) == 1 and sent[0].startswith("https://93.184.216.34")  # одна загрузка на проверенный IP, повтор — из операции
    (operation,) = await ops_of(owner_sessionmaker)
    assert operation.state == "succeeded" and str(operation.result_artifact_id) == result["artifact_ids"][0]
    assert operation.kind == "fetch" and operation.safety == "read_only"


async def test_fetch_needs_the_capability_a_valid_url_and_bounded_arguments(sessionmaker, owner_sessionmaker, make_client):
    plain = await start_run(sessionmaker, capabilities=("task.control",))
    async with make_client() as client:
        denied = await client.post("/tools/fetch", json=body({"url": "https://acme.example/", "max_chars": 100}), headers=bearer(plain))
        assert denied.status_code == 403
    allowed = await start_run(sessionmaker, capabilities=("tools.fetch",), prepare_dispatch=False, holder_id=plain.holder_id)
    async with make_client() as client:
        for payload in ({"url": "file:///etc/passwd", "max_chars": 10}, {"url": "http://user:pw@acme.example/", "max_chars": 10},
                        {"url": "https://acme.example/", "max_chars": 0}, {"url": "https://acme.example/", "max_chars": 10**9},
                        {"url": "https://acme.example/", "max_chars": "10"}, {"url": "https://acme.example/"}):
            response = await client.post("/tools/fetch", json=body(payload), headers=bearer(allowed))
            assert response.status_code in (403, 422), (payload, response.text)
        anonymous = await client.post("/tools/fetch", json=body({"url": "https://acme.example/", "max_chars": 10}))
        assert anonymous.status_code == 401
    assert await ops_of(owner_sessionmaker) == []  # отказ до записи операции


async def test_internal_addresses_are_refused_by_the_network_guard_and_nothing_is_stored(sessionmaker, owner_sessionmaker, make_client):
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    sent = []
    resolver = FakeResolver({"intranet.example": ["10.0.0.5"], "metadata.example": ["169.254.169.254"]})
    async with make_client(resolver=resolver, sent=sent) as client:
        for host in ("intranet.example", "metadata.example"):
            response = await client.post("/tools/fetch", json=body({"url": f"https://{host}/", "max_chars": 100}), headers=bearer(run))
            assert response.status_code == 403, response.text
        literal = await client.post("/tools/fetch", json=body({"url": "http://127.0.0.1/", "max_chars": 100}), headers=bearer(run))
        assert literal.status_code == 403
    assert sent == []
    states = [op.state for op in await ops_of(owner_sessionmaker)]
    assert states and all(state == "failed" for state in states)


async def test_search_returns_safe_items_stores_them_and_hides_provider_errors(sessionmaker, owner_sessionmaker, make_client):
    run = await start_run(sessionmaker, capabilities=("tools.search",))
    provider = FakeSearch([SearchItem("Acme", "https://acme.example/free", "кредиты"), SearchItem("Внутри", "http://10.0.0.1/", "x"),
                           SearchItem("Файл", "file:///etc/passwd", "x")])
    async with make_client(search=provider) as client:
        ok = await client.post("/tools/search", json=body({"query": "free llm credits", "language": None, "limit": 5}), headers=bearer(run))
        assert ok.status_code == 200, ok.text
        items = ok.json()["result"]["items"]
        assert [i["url"] for i in items] == ["https://acme.example/free", "http://10.0.0.1/"]  # адрес-литерал разбирается, но не грузится
        assert all(not i["url"].startswith("file:") for i in items)
        for payload in ({"query": "", "language": None, "limit": 5}, {"query": "x", "language": None, "limit": 21},
                        {"query": "x" * 600, "language": None, "limit": 5}, {"query": "x", "language": "r", "limit": 5}):
            assert (await client.post("/tools/search", json=body(payload), headers=bearer(run))).status_code == 422, payload
    async with make_client(search=FakeSearch(fail=True)) as client:
        failed = await client.post("/tools/search", json=body({"query": "q", "language": "ru", "limit": 3}), headers=bearer(run))
        assert failed.status_code == 503 and "секрет-провайдера" not in failed.text
    async with make_client(search=None) as client:
        missing = await client.post("/tools/search", json=body({"query": "q", "language": None, "limit": 3}), headers=bearer(run))
        assert missing.status_code == 503


async def test_a_paused_system_stops_tools_and_an_unwired_service_is_unavailable(sessionmaker, owner_sessionmaker, make_client):
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="проверка")
    sent = []
    async with make_client(sent=sent) as client:
        response = await client.post("/tools/fetch", json=body({"url": "https://acme.example/", "max_chars": 10}), headers=bearer(run))
        assert response.status_code in (401, 403, 409, 423), response.text
    assert sent == []
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/tools/fetch", json=body({"url": "https://a.example/", "max_chars": 1}), headers=bearer(run))).status_code in (401, 403, 409, 423, 503)
