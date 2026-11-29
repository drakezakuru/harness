"""Право владельца править текстовые файлы через панель: запись, backup, конфликт, аудит, секреты."""

from __future__ import annotations

import hashlib
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import fsview

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=501)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def root_dir(tmp_path):
    base = tmp_path / "root"
    base.mkdir()
    (base / "a.txt").write_text("старое", encoding="utf-8")
    (base / ".env").write_text("X=1", encoding="utf-8")
    return base


@pytest.fixture
async def client(sessionmaker, root_dir, tmp_path, monkeypatch):
    monkeypatch.setenv(fsview.BACKUP_ENV, str(tmp_path / "backups"))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.fs_roots = [fsview.FsRoot("t", "Тест", str(root_dir))]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        yield value


async def test_write_roundtrip_backup_and_audit(client, root_dir, sessionmaker):
    preview = (await client.get("/api/fs/read", params={"root": "t", "path": "a.txt"})).json()["data"]
    assert preview["editable"] is True and preview["sha256"] == _sha("старое")
    saved = await client.post("/api/fs/write", json={
        "root": "t", "path": "a.txt", "text": "новое", "expected_sha256": preview["sha256"],
    })
    assert saved.status_code == 200, saved.text
    data = saved.json()["data"]
    assert data["sha256"] == _sha("новое") and data["audit"] is True
    assert (root_dir / "a.txt").read_text("utf-8") == "новое"
    assert data["backup"] and __import__("os").path.isfile(data["backup"])
    async with transaction(sessionmaker) as session:
        row = (await session.execute(text(
            "SELECT action, before_state, after_state FROM audit_log WHERE action = 'fs.write'"
        ))).one()
    assert row.action == "fs.write" and row.before_state["sha256"] == preview["sha256"]
    assert row.after_state["sha256"] == data["sha256"]


async def test_write_refuses_stale_hash_and_secret(client, root_dir):
    stale = await client.post("/api/fs/write", json={
        "root": "t", "path": "a.txt", "text": "x", "expected_sha256": "0" * 64,
    })
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    assert (root_dir / "a.txt").read_text("utf-8") == "старое"
    secret = await client.post("/api/fs/write", json={"root": "t", "path": ".env", "text": "x"})
    assert secret.status_code == 403 and secret.json()["error"]["code"] == "forbidden"
    assert (root_dir / ".env").read_text("utf-8") == "X=1"