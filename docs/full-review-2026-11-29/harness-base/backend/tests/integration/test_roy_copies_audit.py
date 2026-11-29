"""T-19: удаление копии роя оставляет запись в журнале аудита (PostgreSQL)."""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=502)


async def test_deleting_a_copy_is_audited(sessionmaker, tmp_path):
    work = tmp_path / "work"
    (work / "run-9").mkdir(parents=True)
    (work / "run-9" / "f").write_bytes(b"x" * 5)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.copies_root = work
    app.state.copies_proc = tmp_path / "noproc"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request("DELETE", "/api/roy/copies/run-9", json={"confirm": "run-9"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["audit"] is True
    async with transaction(sessionmaker) as session:
        row = (await session.execute(text("SELECT action, before_state FROM audit_log WHERE action = 'roy.copy.delete'"))).one()
    assert row.before_state["name"] == "run-9" and row.before_state["size_bytes"] == 5
