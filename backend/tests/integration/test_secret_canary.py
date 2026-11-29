"""Канарейка секрета: ключ провайдера после подключения и использования не должен оказаться открытым текстом нигде, кроме
самого вызова к провайдеру — ни в базе (в т. ч. в hex и base64), ни в архиве бэкапа, ни в ответах API, ни в логах (PostgreSQL)."""

import base64
import logging
import os
import subprocess
import tarfile
import uuid

import httpx
import pytest
from test_orchestrator import boot
from test_verification import answers, command, pick

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.ops.backup import DUMP_REF, PgTarget, create_backup
from swarmdeck.testing.gateway import Upstream

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=95)
CANARY = "synthetic-canary-" + os.urandom(16).hex()


def needles(secret: str) -> dict[str, bytes]:
    raw = secret.encode()
    return {"текст": raw, "hex": raw.hex().encode(), "base64": base64.b64encode(raw), "base64url": base64.urlsafe_b64encode(raw)}


def hits(blob: bytes) -> list[str]:
    return [name for name, needle in needles(CANARY).items() if needle in blob]


def sql_text(target: PgTarget, *, dump_file=None) -> bytes:
    env = target.env()
    if dump_file is None:
        return subprocess.run(["pg_dump", "--format=plain", f"--dbname={target.dbname}"], env=env, capture_output=True, check=True).stdout
    return subprocess.run(["pg_restore", "--file=-", str(dump_file)], env=env, capture_output=True, check=True).stdout


@pytest.fixture
async def rig(sessionmaker):
    master, hmac_key = os.urandom(32), os.urandom(32)
    seen, bodies = [], []

    def record(handler):
        def wrapped(request):
            seen.append(request.headers.get("authorization"))
            return handler(request)

        return wrapped

    upstream = Upstream(handler=record(answers()))

    async def keep(response):
        await response.aread()
        bodies.append(response.text + "\n" + str(dict(response.headers)))

    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=CryptoKeyRing({1: master}, 1))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), credential_keys=CryptoKeyRing({1: master}, 1), credential_hmac_key=hmac_key, gateway=gateway)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", event_hooks={"response": [keep]}) as client:
        yield client, upstream, seen, bodies, record


async def connect_with_canary(client):
    def body(**kw):
        return {"schema_version": "0.2", **kw}

    policy = str(uuid.uuid4())
    cred = (await client.post("/api/credentials", json=body(
        command_id=str(uuid.uuid4()), expected_revision=None, provider="acme", kind="api_key", zone="owner",
        endpoint_policy_id=policy, secret=CANARY))).json()["data"]
    cred = (await client.patch(f"/api/credentials/{cred['credential_id']}", json=body(expected_revision=cred["revision"], manual_enabled=True))).json()["data"]
    source = (await client.post("/api/sources", json=body(
        credential_id=cred["credential_id"], base_url="https://api.acme.example/v1", endpoint_policy_id=policy,
        model_aliases=["m"], capabilities=["llm.free"]))).json()["data"]
    source = (await client.put(f"/api/sources/{source['source_id']}/models/m", json=body(
        expected_revision=source["revision"], upstream_model="anthropic/claude-3-5-sonnet", max_output_cap=4096, default_max_output=512,
        paid=False, free_confirmed=True))).json()["data"]
    return (await client.patch(f"/api/sources/{source['source_id']}", json=body(expected_revision=source["revision"], manual_enabled=True))).json()["data"]


async def exercise(client, source):
    """Всё, что читает ключ: сверка модели (платежный путь шлюза), проверка связи, чтение списков."""
    started = await client.post("/api/verify/run", json=command({"selections": [pick(source)]}))
    request_id = started.json()["result"]["request_id"]
    import asyncio

    for _ in range(100):
        state = (await client.get(f"/api/verify/requests/{request_id}")).json()["data"]
        if state["state"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.05)
    await client.post(f"/api/sources/{source['source_id']}/check", json={"schema_version": "0.2"})
    await client.get("/api/credentials")
    await client.get("/api/sources")
    await client.get("/api/usage")


async def test_the_key_is_used_but_never_stored_or_shown_in_plaintext(rig, sessionmaker, pg_db, tmp_path, caplog):
    client, upstream, seen, bodies, record = rig
    caplog.set_level(logging.DEBUG)
    await boot(sessionmaker)
    source = await connect_with_canary(client)
    await exercise(client, source)
    assert f"Bearer {CANARY}" in seen  # ключ действительно расшифрован и ушёл провайдеру

    target = PgTarget.from_conninfo(pg_db.sync_conninfo)
    assert hits(sql_text(target)) == [], "ключ найден в базе открытым текстом"
    archive = create_backup(target, tmp_path / "b").path
    with tarfile.open(archive) as tar:
        tar.extract(DUMP_REF, tmp_path, filter="data")
    assert hits(sql_text(target, dump_file=tmp_path / DUMP_REF)) == [], "ключ найден в архиве бэкапа"
    assert hits("\n".join(bodies).encode()) == [], "ключ найден в ответах API"
    assert hits(caplog.text.encode()) == [], "ключ найден в логах"


async def test_a_provider_that_echoes_the_key_in_errors_does_not_leak_it_either(rig, sessionmaker, pg_db, caplog):
    import httpx as _httpx

    client, upstream, seen, bodies, record = rig
    caplog.set_level(logging.DEBUG)
    await boot(sessionmaker)
    source = await connect_with_canary(client)
    # сначала 500 (ключ остаётся рабочим), затем 401 (проверка связи пометит ключ мёртвым — после этого сверка отказывает по праву)
    upstream.handler = record(lambda request: _httpx.Response(500, text="boom " + request.headers["authorization"]))
    await exercise(client, source)
    upstream.handler = record(lambda request: _httpx.Response(401, json={"error": {"message": "bad key " + request.headers["authorization"]}}, headers={"x-echo": request.headers["authorization"]}))
    await exercise(client, source)
    assert f"Bearer {CANARY}" in seen
    assert hits(sql_text(PgTarget.from_conninfo(pg_db.sync_conninfo))) == []
    assert hits("\n".join(bodies).encode()) == []
    assert hits(caplog.text.encode()) == []


def test_the_scanner_itself_finds_the_secret_in_every_encoding():
    for blob in (CANARY.encode(), CANARY.encode().hex().encode(), base64.b64encode(CANARY.encode()), base64.urlsafe_b64encode(CANARY.encode())):
        assert hits(b"prefix " + blob + b" suffix") != []
    assert hits(b"nothing here") == []


async def test_the_database_scan_does_detect_a_planted_secret(rig, sessionmaker, owner_sessionmaker, pg_db):
    """Положительный контроль: если бы ключ лежал в базе (текстом или как bytea), проверка выше это поймала бы."""
    from sqlalchemy import text

    client, *_ = rig
    await boot(sessionmaker)
    source = await connect_with_canary(client)
    assert hits(sql_text(PgTarget.from_conninfo(pg_db.sync_conninfo))) == []
    async with owner_sessionmaker() as session, session.begin():
        await session.execute(text("UPDATE credentials SET label = :v WHERE credential_id = :id"), {"v": CANARY, "id": source["credential_id"]})
    assert hits(sql_text(PgTarget.from_conninfo(pg_db.sync_conninfo))) == ["текст"]
    async with owner_sessionmaker() as session, session.begin():
        await session.execute(text("UPDATE credentials SET label = 'x', secret_ciphertext = :b WHERE credential_id = :id"), {"b": CANARY.encode(), "id": source["credential_id"]})
    assert "hex" in hits(sql_text(PgTarget.from_conninfo(pg_db.sync_conninfo)))
