import hashlib
import json
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=734)


async def test_sandbox_chain_owner_can_read_write_and_audit(sessionmaker, tmp_path, monkeypatch):
    path = tmp_path / "sandbox-chain.json"
    original = {"omp": {"argv": ["omp", "run"]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", str(path))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/sandbox-chain")
        assert initial.status_code == 200
        assert initial.json()["data"] == {
            "chain": original,
            "revision": "1",
            "apply_mode": "restart_required",
        }
        replacement = {"pi": {"argv": ["pi", "--prompt", "{prompt}"]}}
        changed = await client.put("/api/settings/sandbox-chain", json={
            "schema_version": "0.2", "expected_revision": "1", "chain": replacement,
        })
        assert changed.status_code == 200
        assert changed.json()["data"]["revision"] == "2"
        assert "после перезапуска" in changed.json()["data"]["message"]
        assert json.loads(path.read_text(encoding="utf-8")) == replacement
        assert json.loads(path.with_name(path.name + ".bak").read_text(encoding="utf-8")) == original
        path.chmod(0o444)
        denied = await client.put("/api/settings/sandbox-chain", json={
            "schema_version": "0.2", "expected_revision": "2", "chain": original,
        })
        assert denied.status_code == 503
        assert json.loads(path.read_text(encoding="utf-8")) == replacement
        stale = await client.put("/api/settings/sandbox-chain", json={
            "schema_version": "0.2", "expected_revision": "1", "chain": original,
        })
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
        invalid = await client.put("/api/settings/sandbox-chain", json={
            "schema_version": "0.2", "expected_revision": "2", "chain": {"other": {"argv": ["x"]}},
        })
        assert invalid.status_code == 422

    async with sessionmaker() as session:
        audit = (await session.execute(text("""
SELECT actor_id, action, before_state, after_state, revision
FROM audit_log WHERE entity_type = 'sandbox_chain' AND entity_id = :entity_id
"""), {"entity_id": uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/sandbox-chain")})).one()
        assert audit.actor_id == OWNER and audit.action == "sandbox_chain.changed"
        def digest(value):
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()

        assert audit.revision == 2 and audit.before_state == {"sha256": digest(original)}
        assert audit.after_state == {"sha256": digest(replacement)}


async def test_sandbox_chain_owner_gate(sessionmaker, tmp_path, monkeypatch):
    path = tmp_path / "sandbox-chain.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", str(path))
    app = create_app(sessionmaker, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get("/api/settings/sandbox-chain")).status_code == 403
        assert (await client.put("/api/settings/sandbox-chain", json={
            "schema_version": "0.2", "expected_revision": "1", "chain": {},
        })).status_code == 403


async def test_a_failed_transaction_restores_the_chain_file(sessionmaker, tmp_path, monkeypatch):
    from swarmdeck.core.db import transaction
    from swarmdeck.services import sandbox_chain_settings

    path = tmp_path / "sandbox-chain.json"
    original = {"omp": {"argv": ["omp", "run"]}}
    path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", str(path))
    with pytest.raises(RuntimeError):
        async with transaction(sessionmaker) as session:
            await sandbox_chain_settings.update_chain(session, {"pi": {"argv": ["pi", "go"]}}, expected_revision=1, actor_id=OWNER)
            assert json.loads(path.read_text(encoding="utf-8")) == {"pi": {"argv": ["pi", "go"]}}  # файл уже заменён
            raise RuntimeError("сбой до commit")
    assert json.loads(path.read_text(encoding="utf-8")) == original  # откат вернул прежнее содержимое


async def test_an_oversized_body_is_refused_before_it_is_parsed(sessionmaker, tmp_path, monkeypatch):
    path = tmp_path / "sandbox-chain.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", str(path))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        big = await client.put("/api/settings/sandbox-chain", content=b"{" + b" " * (70 * 1024) + b"}", headers={"content-type": "application/json"})
        assert big.status_code == 413


async def test_the_owner_cannot_save_a_chain_that_starts_a_shell(sessionmaker, tmp_path, monkeypatch):
    path = tmp_path / "sandbox-chain.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_SANDBOX_CHAIN_FILE", str(path))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        bad = await client.put("/api/settings/sandbox-chain", json={"expected_revision": "1", "chain": {"opencode": {"argv": ["/bin/sh", "-c", "id"]}}})
        assert bad.status_code == 422
    assert json.loads(path.read_text(encoding="utf-8")) == {}
