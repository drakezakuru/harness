"""Пакет доступа по находке (запрос владельца 2026-10-20): что достали, как пользоваться, что делал агент.

Проверяется главное обещание: карточка пакета никогда не содержит секрета, а значение ключа
выдаётся отдельным действием с подтверждением и записью в два журнала.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialRow
from swarmdeck.services import findings, official_domains, reviews
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.services.sources import create_source
from swarmdeck.testing.runs import start_run

pytestmark = pytest.mark.pg

OFFER_URL = "https://acme.example/free"
POLICY_ID = uuid.uuid4()


def _secret() -> str:
    return "synthetic-" + os.urandom(32).hex()


def _material() -> tuple[CryptoKeyRing, bytes]:
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, current_version=1), hmac_key


def terms(**kw):
    values = {
        "service_id": "acme",
        "service_name": "Acme",
        "canonical_url": OFFER_URL,
        "offer_kind": "llm",
        "description": "Бесплатные кредиты новым аккаунтам",
        "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
        "expires_at": "2026-12-31T00:00:00.000000Z",
    }
    values.update(kw)
    return values


async def _finding(sessionmaker, *, owner: uuid.UUID, task: uuid.UUID, **kw) -> uuid.UUID:
    async with transaction(sessionmaker) as session:
        result = await findings.ingest_finding(
            session,
            owner_id=owner,
            task_id=task,
            draft={"terms": terms(**kw), "profile_ref": str(uuid.uuid4())},
        )
    assert result.finding is not None
    return uuid.UUID(result.finding.finding_id)


async def _attempt(sessionmaker, *, owner: uuid.UUID, finding_id: uuid.UUID, state: str, note: str) -> None:
    """Попытка claim пишется напрямую: конвейер здесь не нужен, проверяется только чтение пакета."""
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO claim_attempts (claim_id, owner_id, finding_id, state, route, note) "
                "VALUES (:c, :o, :f, :s, 'auto', :n)"
            ),
            {"c": uuid.uuid4(), "o": owner, "f": finding_id, "s": state, "n": note},
        )


async def _credential(sessionmaker, material, *, owner: uuid.UUID, finding_id: uuid.UUID, value: str) -> uuid.UUID:
    async with transaction(sessionmaker) as session:
        created = await ingest_credential(
            session,
            provider="acme",
            kind="api_key",
            label="acme free tier",
            secret=value,
            master_keys=material[0],
            hmac_key=material[1],
            actor_id=str(owner),
            zone="owner",
            owner_authorized=True,
            provenance=f"finding:{finding_id}",
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
    return uuid.UUID(str(created.credential_id))


async def _source(sessionmaker, *, credential_id: uuid.UUID, owner: uuid.UUID, models: list[str]) -> None:
    async with transaction(sessionmaker) as session:
        await create_source(
            session,
            credential_id=credential_id,
            kind="provider",
            base_url="https://api.acme.example/v1",
            endpoint_policy_id=POLICY_ID,
            protocol="openai_chat",
            model_aliases=models,
            capabilities=["llm.free"],
            actor_id=str(owner),
            owner_authorized=True,
        )


@pytest.fixture
async def scene(sessionmaker):
    async with transaction(sessionmaker) as session:
        await official_domains.set_official(session, "acme.example", official=True)
    run = await start_run(sessionmaker)
    return sessionmaker, run.owner_id, uuid.UUID(run.task_id)


@pytest.fixture
def material():
    return _material()


def client_for(sessionmaker, owner: uuid.UUID, material=None) -> httpx.AsyncClient:
    app = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(owner),
        credential_keys=None if material is None else material[0],
        credential_hmac_key=None if material is None else material[1],
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_the_package_shows_what_and_how_without_the_secret(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    await _attempt(sessionmaker, owner=owner, finding_id=finding_id, state="succeeded", note="прошёл регистрацию, забрал ключ из письма")
    secret = _secret()
    credential_id = await _credential(sessionmaker, material, owner=owner, finding_id=finding_id, value=secret)
    await _source(sessionmaker, credential_id=credential_id, owner=owner, models=["acme-large", "acme-mini"])

    async with client_for(sessionmaker, owner, material) as http:
        response = await http.get(f"/api/findings/{finding_id}/package")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["kind"] == "api_key" and data["kind_label"] == "API-ключ"
    assert data["ready"] is True
    assert data["how"]["state"] == "succeeded"
    assert "прошёл регистрацию" in data["how"]["summary"]
    access = data["access"]
    assert access["has_secret"] is True
    assert access["credential_id"] == str(credential_id)
    assert access["base_url"] == "https://api.acme.example/v1"
    assert access["models"] == ["acme-large", "acme-mini"]
    assert access["mask"] == secret[-4:]  # маска — часть метаданных, значение — нет
    assert access["limits"]["amounts"]
    # Главное обещание: в карточке пакета нет ни значения, ни шифротекста.
    assert secret not in response.text
    assert "secret" not in access


async def test_reveal_returns_the_secret_once_and_writes_both_journals(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    secret = _secret()
    credential_id = await _credential(sessionmaker, material, owner=owner, finding_id=finding_id, value=secret)

    async with client_for(sessionmaker, owner, material) as http:
        response = await http.post(
            f"/api/findings/{finding_id}/package/reveal", json={"confirm": "reveal"}
        )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()["data"]
    assert body["secret"] == secret
    assert body["credential_id"] == str(credential_id)

    async with transaction(sessionmaker) as session:
        audit = (
            await session.scalars(
                select(CredentialAuditRow).where(CredentialAuditRow.credential_id == credential_id)
            )
        ).all()
        actions = [(row.action, row.purpose, row.context_kind) for row in audit]
        chain = (
            await session.execute(
                text("SELECT action, payload FROM roy_audit_log WHERE action = 'finding.package.reveal'")
            )
        ).all()
    assert ("secret_read", "reveal", "owner") in actions
    assert len(chain) == 1
    payload = chain[0].payload
    assert payload["credential_id"] == str(credential_id)
    assert payload["finding_id"] == str(finding_id)
    assert secret not in str(payload)  # в журнале только метаданные


async def test_reveal_refuses_without_confirmation(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    await _credential(sessionmaker, material, owner=owner, finding_id=finding_id, value=_secret())

    async with client_for(sessionmaker, owner, material) as http:
        for body in ({}, {"confirm": True}, {"confirm": "yes"}):
            response = await http.post(f"/api/findings/{finding_id}/package/reveal", json=body)
            assert response.status_code == 422, (body, response.text)
        # без хранилища ключей выдача невозможна, но это не «ключа нет»
    async with client_for(sessionmaker, owner, None) as http:
        response = await http.post(
            f"/api/findings/{finding_id}/package/reveal", json={"confirm": "reveal"}
        )
    assert response.status_code == 503, response.text


async def test_a_foreign_owner_gets_neither_the_package_nor_the_secret(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    secret = _secret()
    await _credential(sessionmaker, material, owner=owner, finding_id=finding_id, value=secret)
    stranger = uuid.uuid4()

    async with client_for(sessionmaker, stranger, material) as http:
        package = await http.get(f"/api/findings/{finding_id}/package")
        reveal = await http.post(
            f"/api/findings/{finding_id}/package/reveal", json={"confirm": "reveal"}
        )
    # Чужая находка неотличима от несуществующей: 404, без подсказки о существовании.
    assert package.status_code == 404, package.text
    assert reveal.status_code == 404, reveal.text
    assert secret not in package.text and secret not in reveal.text


async def test_a_package_without_a_stored_key_says_so_instead_of_pretending(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    await _attempt(sessionmaker, owner=owner, finding_id=finding_id, state="succeeded", note="ключ не сохранился")

    async with client_for(sessionmaker, owner, material) as http:
        data = (await http.get(f"/api/findings/{finding_id}/package")).json()["data"]
        reveal = await http.post(
            f"/api/findings/{finding_id}/package/reveal", json={"confirm": "reveal"}
        )
    assert data["access"]["has_secret"] is False
    assert data["access"]["credential_id"] is None
    assert any("не проверено" in note for note in data["access"]["notes"])
    assert reveal.status_code == 404


async def test_a_server_offer_package_lists_address_and_honest_gaps(scene, material):
    sessionmaker, owner, task = scene
    finding_id = await _finding(
        sessionmaker,
        owner=owner,
        task=task,
        service_id="vpsdeals",
        canonical_url="https://vps.example/free",
        offer_kind="hosting",
        description="Бесплатный сервер на 3 месяца",
    )

    async with client_for(sessionmaker, owner, material) as http:
        data = (await http.get(f"/api/findings/{finding_id}/package")).json()["data"]
    assert data["kind"] == "server" and data["kind_label"] == "Сервер"
    assert data["access"]["address"] == "https://vps.example/free"
    assert data["access"]["characteristics"]["description"].startswith("Бесплатный сервер")
    # Агент не записывал состав сервера — пакет обязан это сказать, а не выдумать.
    assert data["access"]["installed"] == []
    assert any("не проверено" in note for note in data["access"]["notes"])


async def test_the_package_reports_the_accepted_report_steps(scene, material, monkeypatch):
    """Шаги «как получить» берутся из принятого отчёта, а не сочиняются заново."""
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)

    async def accepted(session, target):
        assert target == finding_id
        return reviews.Delivery(True, reviewed=True), "1. Зайти на https://acme.example/signup\n2. Забрать ключ"

    monkeypatch.setattr(reviews, "finding_delivery", accepted)
    async with client_for(sessionmaker, owner, material) as http:
        data = (await http.get(f"/api/findings/{finding_id}/package")).json()["data"]
    assert data["how"]["steps"] == ["1. Зайти на https://acme.example/signup", "2. Забрать ключ"]


async def test_the_credential_row_stays_out_of_the_package_body(scene, material):
    """Страховка на будущее: если кто-то добавит в пакет сырые поля строки, тест это поймает."""
    sessionmaker, owner, task = scene
    finding_id = await _finding(sessionmaker, owner=owner, task=task)
    credential_id = await _credential(sessionmaker, material, owner=owner, finding_id=finding_id, value=_secret())
    async with transaction(sessionmaker) as session:
        row = await session.get(CredentialRow, credential_id)
        assert row is not None and row.secret_ciphertext is not None

    async with client_for(sessionmaker, owner, material) as http:
        text_body = (await http.get(f"/api/findings/{finding_id}/package")).text
    for forbidden in ("secret_ciphertext", "secret_nonce", "secret_hmac", "key_version", "provenance"):
        assert forbidden not in text_body, forbidden
