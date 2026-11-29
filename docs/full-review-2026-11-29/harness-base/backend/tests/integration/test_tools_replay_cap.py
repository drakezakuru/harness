"""Инструменты: повтор вызова возвращает прежние данные (текст, выдача, доказательство); число обращений к сети на запуск ограничено."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import SearchItem, ToolService
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=73)
PAGE = "<p>Бесплатные кредиты $80 для новых аккаунтов</p>"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Chunks(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def aclose(self):
        pass


class Page(httpx.AsyncBaseTransport):
    def __init__(self):
        self.sent = 0

    async def handle_async_request(self, request):
        self.sent += 1
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(PAGE.encode()))


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class Provider:
    async def search(self, query, *, language, limit):
        return [SearchItem("Акция", "https://acme.example/free", "кредиты")]


def body(payload, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": None, "payload": payload}


@pytest.fixture
def client_for(sessionmaker, tmp_path):
    def build(*, max_operations=100):
        storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
        page = Page()
        tools = ToolService(
            sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=page, search=Provider(),
            max_operations=max_operations,
        )
        app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test"), page

    return build


async def test_a_repeated_fetch_returns_the_saved_text_and_evidence_without_touching_the_network(sessionmaker, client_for):
    run = await start_run(sessionmaker, capabilities=("tools.fetch", "tools.search"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, page = client_for()
    async with client:
        command = uuid.uuid4()
        payload = {"url": "https://acme.example/free", "max_chars": 12}
        first = (await client.post("/tools/fetch", json=body(payload, command), headers=headers)).json()["result"]
        again = (await client.post("/tools/fetch", json=body(payload, command), headers=headers)).json()["result"]
        assert again["items"][0]["text"] == first["items"][0]["text"] and again["items"][0]["truncated"] is True
        assert again["evidence_ids"] == first["evidence_ids"] and len(first["evidence_ids"]) == 1
        assert again["artifact_ids"] == first["artifact_ids"] and any("повтор" in x for x in again["limitations"])
        assert page.sent == 1

        search_command = uuid.uuid4()
        query = {"query": "free credits", "language": None, "limit": 5}
        one = (await client.post("/tools/search", json=body(query, search_command), headers=headers)).json()["result"]
        two = (await client.post("/tools/search", json=body(query, search_command), headers=headers)).json()["result"]
        assert two["items"] == one["items"] == [{"title": "Акция", "url": "https://acme.example/free", "snippet": "кредиты"}]


async def test_the_server_caps_network_operations_per_run_but_never_blocks_a_repeat(sessionmaker, client_for):
    run = await start_run(sessionmaker, capabilities=("tools.fetch", "tools.search"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, page = client_for(max_operations=2)
    async with client:
        first_command = uuid.uuid4()
        payload = {"url": "https://acme.example/free", "max_chars": 100}
        assert (await client.post("/tools/fetch", json=body(payload, first_command), headers=headers)).status_code == 200
        assert (await client.post("/tools/search", json=body({"query": "q", "language": None, "limit": 3}), headers=headers)).status_code == 200
        refused = await client.post("/tools/fetch", json=body(payload), headers=headers)
        assert refused.status_code == 429 and refused.json()["error"]["code"] == "rate_limited"
        again = await client.post("/tools/fetch", json=body(payload, first_command), headers=headers)  # тот же вызов: из операции
        assert again.status_code == 200 and page.sent == 1


async def test_parallel_calls_cannot_overrun_the_per_run_cap(sessionmaker, client_for):
    import asyncio

    run = await start_run(sessionmaker, capabilities=("tools.fetch", "tools.search"))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    client, page = client_for(max_operations=3)
    async with client:
        payload = {"url": "https://acme.example/free", "max_chars": 100}
        responses = await asyncio.gather(*(client.post("/tools/fetch", json=body(payload), headers=headers) for _ in range(8)))
    codes = sorted(r.status_code for r in responses)
    assert codes == [200] * 3 + [429] * 5 and page.sent == 3


HEAD_HEAVY = (
    "<html><head><title>Acme</title>" + "<script>var tracker = {};</script>" * 400 + "<style>.x{color:red}</style></head>"
    '<body><nav><a href="/">Главная</a></nav><main><h1>Бесплатные кредиты</h1><p>Получите $80 на старт, карта не нужна.</p></main></body></html>'
)


async def test_the_model_gets_the_visible_text_not_the_markup_even_with_a_small_limit(sessionmaker, tmp_path):
    class HeavyPage(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(HEAD_HEAVY.encode()))

    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=HeavyPage())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    assert len(HEAD_HEAVY) > 12000  # сырая разметка: предложение дальше 4000 первых символов
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        command = uuid.uuid4()
        payload = {"url": "https://acme.example/free", "max_chars": 4000}
        first = (await client.post("/tools/fetch", json=body(payload, command), headers=headers)).json()["result"]
        text = first["items"][0]["text"]
        assert "Получите $80 на старт" in text and "<script" not in text and "tracker" not in text and first["items"][0]["truncated"] is False
        assert text.startswith("Заголовок: Acme")
        again = (await client.post("/tools/fetch", json=body(payload, command), headers=headers)).json()["result"]
        assert again["items"][0]["text"] == text  # повтор восстанавливает тот же читаемый текст из сохранённой разметки
    stored = b"".join(path.read_bytes() for path in (tmp_path / "blobs").rglob("*") if path.is_file())
    assert b"<script>var tracker" in stored  # доказательство хранится как есть: разметку убирают только для модели
