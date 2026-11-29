"""Ключ, опубликованный на странице или в выдаче поиска, не доходит ни до модели, ни до хранилища, ни до карточки (→ п. B2, B6)."""

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.bot.cards import finding_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import EvidenceRow
from swarmdeck.services import findings, operations
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.tools import SearchItem, ToolService
from swarmdeck.testing.gateway import auth_of
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=72)
KEY = "sk-" + "synthetic" + "Ab1" * 8  # собирается на лету: сам репозиторий не должен срабатывать на образец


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


class LeakyPage(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        page = f"<p>Бесплатные кредиты $80. Для проверки используйте ключ {KEY} из личного кабинета.</p>"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(page.encode()))


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class Provider:
    async def search(self, query, *, language, limit):
        return [
            SearchItem("Акция", "https://acme.example/free", f"ключ {KEY} опубликован в посте"),
            SearchItem("Утечка", f"https://leak.example/?api_key={KEY}", "кредиты"),
        ]


def body(payload):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None, "payload": payload}


@pytest.fixture
def client_for(sessionmaker, tmp_path):
    def build():
        storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
        tools = ToolService(
            sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=LeakyPage(), search=Provider()
        )
        app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    return build


def stored_bytes(tmp_path) -> bytes:
    return b"".join(path.read_bytes() for path in (tmp_path / "blobs").rglob("*") if path.is_file())


async def test_a_key_on_a_fetched_page_is_cut_before_storage_and_before_the_model_and_raises_the_card_flag(
    sessionmaker, owner_sessionmaker, client_for, tmp_path
):
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    headers = {"Authorization": f"Bearer {run.run_token}"}
    async with client_for() as client:
        response = await client.post("/tools/fetch", json=body({"url": "https://acme.example/free", "max_chars": 4000}), headers=headers)
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert KEY not in response.text and "…redacted…" in result["items"][0]["text"] and "$80" in result["items"][0]["text"]
    assert "credentials_redacted" in result["limitations"]

    stored = stored_bytes(tmp_path)
    assert stored and KEY.encode() not in stored and "…redacted…".encode() in stored  # на диске остался только вырезанный текст

    async with transaction(owner_sessionmaker) as session:
        (evidence,) = await session.scalars(select(EvidenceRow))
    assert evidence.credentials_redacted is True

    draft = {
        "terms": {
            "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free", "offer_kind": "llm",
            "description": "Кредиты новым аккаунтам", "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
        },
        "profile_ref": str(uuid.uuid4()), "evidence_ids": [str(evidence.evidence_id)], "credentials_in_post": False,
    }
    async with transaction(sessionmaker) as session:
        card = (await findings.ingest_finding(session, owner_id=run.owner_id, task_id=uuid.UUID(run.task_id), draft=draft)).finding
    assert card.credentials_in_post is True
    dumped = json.dumps(card.model_dump(mode="json"), ensure_ascii=False)
    assert KEY not in dumped and "опубликован ключ" in finding_text(card.model_dump(mode="json"))


async def test_search_results_lose_keys_in_snippets_and_the_address_with_a_key_is_dropped(sessionmaker, client_for):
    run = await start_run(sessionmaker, capabilities=("tools.search",))
    async with client_for() as client:
        response = await client.post(
            "/tools/search", json=body({"query": "free credits", "language": None, "limit": 5}),
            headers={"Authorization": f"Bearer {run.run_token}"},
        )
    assert response.status_code == 200, response.text
    items = response.json()["result"]["items"]
    assert KEY not in response.text and [i["url"] for i in items] == ["https://acme.example/free"]
    assert "…redacted…" in items[0]["snippet"]


async def test_a_key_split_by_markup_is_cut_too_and_the_stored_copy_is_the_cut_readable_text(sessionmaker, owner_sessionmaker, tmp_path):
    half = len(KEY) // 2
    page = f"<p>Кредиты $80. Ключ: <b>{KEY[:half]}</b><span>{KEY[half:]}</span></p>"

    class Split(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(page.encode()))

    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=Split())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/tools/fetch", json=body({"url": "https://acme.example/free", "max_chars": 4000}), headers={"Authorization": f"Bearer {run.run_token}"}
        )
    result = response.json()["result"]
    assert KEY not in response.text and KEY[:half] not in response.text.replace("…redacted…", "") and "credentials_redacted" in result["limitations"]
    assert "$80" in result["items"][0]["text"]
    stored = stored_bytes(tmp_path)
    assert KEY[:half].encode() not in stored and "…redacted…".encode() in stored
    async with transaction(owner_sessionmaker) as session:
        (evidence,) = await session.scalars(select(EvidenceRow))
    assert evidence.credentials_redacted is True


KEY2 = "sk-" + "another" + "Zz9" * 8


class PlainAndSplit(httpx.AsyncBaseTransport):
    """На странице и обычный ключ, и ключ, разбитый разметкой: в сыром тексте виден только первый."""

    half = len(KEY2) // 2

    async def handle_async_request(self, request):
        page = f"<p>Кредиты $80. Ключ А: {KEY}. Ключ Б: <b>{KEY2[: self.half]}</b><span>{KEY2[self.half :]}</span></p>"
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Chunks(page.encode()))


def tools_with(sessionmaker, tmp_path, transport=None, search=None, **kw):
    storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
    return ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), transport=transport, search=search, **kw)


async def test_a_plain_key_and_a_split_key_on_one_page_are_both_cut_in_storage_and_on_replay(sessionmaker, tmp_path):
    tools = tools_with(sessionmaker, tmp_path, transport=PlainAndSplit())
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.uuid4()), tools=tools)
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    request = body({"url": "https://acme.example/free", "max_chars": 4000})
    half = PlainAndSplit.half
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = await client.post("/tools/fetch", json=request, headers={"Authorization": f"Bearer {run.run_token}"})
        again = await client.post("/tools/fetch", json=request, headers={"Authorization": f"Bearer {run.run_token}"})  # тот же command_id
    for response in (first, again):
        shown = response.text.replace("…redacted…", "")
        assert response.status_code == 200 and KEY not in shown and KEY2[:half] not in shown and KEY2[half:] not in shown
    assert again.json()["result"]["limitations"][0].startswith("повтор") and "credentials_redacted" in again.json()["result"]["limitations"]
    stored = stored_bytes(tmp_path).replace("…redacted…".encode(), b"")
    assert KEY.encode() not in stored and KEY2[:half].encode() not in stored and KEY2[half:].encode() not in stored


async def test_a_replayed_fetch_keeps_the_truncation_signal_of_the_original_answer(sessionmaker, tmp_path):
    tools = tools_with(sessionmaker, tmp_path, transport=LeakyPage())
    run = await start_run(sessionmaker, capabilities=("tools.fetch",))
    auth = auth_of(run, "tools.fetch")
    command = uuid.uuid4()
    first = await tools.fetch(auth=auth, run_token=run.run_token, command_id=command, url="https://acme.example/free", max_chars=20)
    again = await tools.fetch(auth=auth, run_token=run.run_token, command_id=command, url="https://acme.example/free", max_chars=20)
    assert "text_truncated" in first.limitations and "credentials_redacted" in first.limitations
    assert again.replayed and "text_truncated" in again.limitations and "credentials_redacted" in again.limitations
    assert again.items[0]["truncated"] is True and len(again.items[0]["text"]) == 20


class UserinfoProvider:
    async def search(self, query, *, language, limit):
        return [SearchItem("Страница", "https://login:hunter2@acme.example/free", "кредиты")]


async def test_a_result_address_loses_its_login_and_password_before_it_reaches_the_agent_or_storage(sessionmaker, tmp_path):
    tools = tools_with(sessionmaker, tmp_path, search=UserinfoProvider())
    run = await start_run(sessionmaker, capabilities=("tools.search",))
    result = await tools.search(
        auth=auth_of(run, "tools.search"), run_token=run.run_token, command_id=uuid.uuid4(), query="free credits", language=None, limit=5
    )
    assert [item["url"] for item in result.items] == ["https://acme.example/free"]
    assert b"hunter2" not in stored_bytes(tmp_path) and "hunter2" not in json.dumps(result.items)


async def test_parallel_calls_at_the_limit_do_not_all_get_through(sessionmaker, tmp_path, monkeypatch):
    real_prepare = operations.prepare

    async def slow_prepare(*args, **kwargs):  # окно между проверкой предела и записью обращения — широкое; держится на блокировках authenticate_run
        await asyncio.sleep(0.05)
        return await real_prepare(*args, **kwargs)

    monkeypatch.setattr(operations, "prepare", slow_prepare)

    class Quiet:
        async def search(self, query, *, language, limit):
            return [SearchItem("Страница", "https://acme.example/free", "кредиты")]

    tools = tools_with(sessionmaker, tmp_path, search=Quiet(), max_operations=3)
    run = await start_run(sessionmaker, capabilities=("tools.search",))
    auth = auth_of(run, "tools.search")

    async def one():
        try:
            await tools.search(auth=auth, run_token=run.run_token, command_id=uuid.uuid4(), query="q", language=None, limit=1)
            return "ok"
        except SwarmError as exc:
            return exc.code

    results = await asyncio.gather(*(one() for _ in range(8)))
    assert results.count("ok") == 3 and results.count(ErrorCode.rate_limited) == 5, results
