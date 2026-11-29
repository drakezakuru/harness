"""T-19: маршруты /api/roy/copies без PostgreSQL. Аудит пишется в БД, которой здесь нет, — это видно по флагу `audit: false`
(папка уже удалена, сбой аудита результат не скрывает); запись аудита проверяет интеграционный тест."""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator

OWNER = uuid.UUID(int=77)


class _NoDb:
    def __call__(self, *a, **k):
        raise RuntimeError("БД нет")


@pytest.fixture
async def client(tmp_path):
    work = tmp_path / "work"
    for name in ("run-1", "run-2", "overseer"):
        (work / name).mkdir(parents=True)
        (work / name / "f").write_bytes(b"x" * 10)
    proc = tmp_path / "proc" / "9"
    proc.mkdir(parents=True)
    os.symlink(work / "run-1", proc / "cwd")
    (proc / "cmdline").write_bytes(b"roy")
    (proc / "comm").write_text("roy")
    app = create_app(_NoDb(), FixedOwnerAuthenticator(OWNER))
    app.state.copies_root = work
    app.state.copies_proc = tmp_path / "proc"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as value:
        value.work = work  # type: ignore[attr-defined]
        yield value


async def test_list_returns_sizes_total_and_the_active_flag(client):
    response = await client.get("/api/roy/copies")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    by_name = {i["name"]: i for i in data["items"]}
    assert by_name["run-1"]["active"] is True and by_name["run-2"]["active"] is False
    assert by_name["overseer"]["protected"] is True
    assert data["total_bytes"] == 30


async def test_delete_an_active_copy_is_refused_with_409_and_nothing_is_removed(client):
    response = await client.request("DELETE", "/api/roy/copies/run-1", json={"confirm": "run-1"})
    assert response.status_code == 409, response.text
    assert (client.work / "run-1" / "f").exists()


async def test_delete_without_confirmation_or_body_is_refused(client):
    wrong = await client.request("DELETE", "/api/roy/copies/run-2", json={"confirm": "другое"})
    empty = await client.request("DELETE", "/api/roy/copies/run-2")
    assert wrong.status_code == 422 and empty.status_code == 422
    assert (client.work / "run-2").exists()


async def test_delete_a_protected_copy_is_forbidden(client):
    response = await client.request("DELETE", "/api/roy/copies/overseer", json={"confirm": "overseer"})
    assert response.status_code == 403 and (client.work / "overseer").exists()


async def test_delete_an_idle_confirmed_copy_removes_it(client):
    response = await client.request("DELETE", "/api/roy/copies/run-2", json={"confirm": "run-2"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["freed_bytes"] == 10 and data["audit"] is False  # аудит без БД не записан — см. докстринг
    assert not (client.work / "run-2").exists()


async def test_a_path_traversal_name_never_reaches_the_filesystem(client):
    response = await client.request("DELETE", "/api/roy/copies/..%2F..%2Fetc", json={"confirm": "x"})
    assert response.status_code in (404, 422)
