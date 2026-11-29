"""Официальные домены: команда владельца, класс источника у fetch-доказательства и подтверждение карточки (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import select
from test_agent_findings import CAPS, TERMS, draft, evidence_chat, port_for
from test_agent_runtime import Chunks, boot

from swarmdeck.agents.loop import run_agent
from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import EvidenceRow
from swarmdeck.services import findings, official_domains
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.c10_findings import SourceKind
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=61)


def command(payload):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None, "payload": payload}


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_the_owner_manages_the_list_and_repeats_change_nothing(client):
    assert (await client.get("/api/official-domains")).json()["items"] == []
    first = await client.post("/api/official-domains", json=command({"domain": "Acme.Example"}))
    assert first.status_code == 200, first.text
    again = await client.post("/api/official-domains", json=command({"domain": "acme.example"}))
    assert again.json()["result"]["items"] == ["acme.example"]
    assert (await client.post("/api/official-domains", json=command({"domain": "http://acme.example/x"}))).status_code == 422
    assert (await client.post("/api/official-domains", json=command({"domain": "10.0.0.1"}))).status_code == 422
    gone = await client.post("/api/official-domains", json=command({"domain": "acme.example", "official": False}))
    assert gone.json()["result"]["items"] == [] and (await client.get("/api/official-domains")).json()["items"] == []


async def test_classification_is_https_and_final_host_only(sessionmaker):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
        await official_domains.set_official(session, "*.docs.acme.example", official=True)
    async with transaction(sessionmaker) as session:
        kinds = {
            url: await official_domains.classify(session, url)
            for url in (
                "https://acme.example/free", "https://www.acme.example/free", "https://x.docs.acme.example/a", "https://blog.acme.example/a",
                "http://acme.example/free", "https://acme.example.evil.test/free", "https://evil.test/acme.example", "not a url",
            )
        }
    official = {u for u, k in kinds.items() if k is SourceKind.official}
    assert official == {"https://acme.example/free", "https://www.acme.example/free", "https://x.docs.acme.example/a"}


async def test_an_official_page_confirms_the_card_and_an_unlisted_one_does_not(sessionmaker, tmp_path):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = evidence_chat(draft())
    result = await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished"
    async with transaction(sessionmaker) as session:
        (found,) = await findings.list_findings(session, owner_id=run.owner_id)
        evidence = (await session.scalars(select(EvidenceRow))).one()
    assert evidence.source_kind == "official" and found.verification_status.value == "confirmed_terms"
    assert TERMS["canonical_url"].startswith("https://acme.example")


async def _file_card(sessionmaker, tmp_path, canonical_url):
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = evidence_chat(draft(terms={**TERMS, "canonical_url": canonical_url}))
    result = await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port_for(sessionmaker, run, chat, tmp_path))
    assert result.status == "finished"
    async with transaction(sessionmaker) as session:
        (found,) = await findings.list_findings(session, owner_id=run.owner_id)
    return found.verification_status.value


async def test_an_official_page_does_not_confirm_an_offer_on_an_unlisted_subdomain(sessionmaker, tmp_path):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
    # доказательство — официальная страница acme.example, а предложение живёт на поддомене, которого в списке нет
    assert await _file_card(sessionmaker, tmp_path, "https://promo.acme.example/free") == "unconfirmed"


async def test_a_listed_subtree_lets_the_official_page_confirm_an_offer_on_a_subdomain(sessionmaker, tmp_path):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
        await official_domains.set_official(session, "*.acme.example", official=True)
    assert await _file_card(sessionmaker, tmp_path, "https://promo.acme.example/free") == "confirmed_terms"


class Pdf(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        return httpx.Response(200, headers={"content-type": "application/pdf"}, stream=Chunks(b"%PDF-1.4 binary"))


async def test_a_200_page_nobody_could_read_is_not_an_available_observation_and_confirms_nothing(sessionmaker, tmp_path):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
    run = await start_run(sessionmaker, capabilities=CAPS)
    chat = evidence_chat(draft())
    port = port_for(sessionmaker, run, chat, tmp_path, web=Pdf())
    result = await run_agent(boot(run, role="finder", capabilities=list(CAPS)), "ПРОМПТ", port)
    assert result.status == "finished"
    async with transaction(sessionmaker) as session:
        (found,) = await findings.list_findings(session, owner_id=run.owner_id)
        evidence = (await session.scalars(select(EvidenceRow))).one()
    # официальный адрес и ответ 200, но тип не допущен к чтению: тело пусто — это не наблюдение условий
    assert evidence.source_kind == "official" and evidence.observation_status == "unavailable"
    assert found.verification_status.value == "unconfirmed"


async def test_repeating_an_existing_domain_works_at_the_limit(sessionmaker, monkeypatch):
    monkeypatch.setattr(official_domains, "MAX_DOMAINS", 2)
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "a.example", official=True)
        await official_domains.set_official(session, "b.example", official=True)
        assert await official_domains.set_official(session, "a.example", official=True) == ["a.example", "b.example"]
        with pytest.raises(SwarmError):
            await official_domains.set_official(session, "c.example", official=True)
