"""REPORT.md при завершении задачи роя: контракт, артефакт и ссылка из результата."""

from __future__ import annotations

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import nodes, queue
from swarmdeck.services import artifacts
from swarmdeck.services.artifacts import ArtifactStorage

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=1101)

REPORT = """# REPORT — test

agent: test

## Что сделано
- сохранён отчёт

## Файлы
- backend/foo.py — создан

## Точки подключения
- backend/foo.py:1 — без вставок

## Миграции
Не требуются.

## Команды проверки и их итог
- pytest -q — passed

## Что не вышло
- ничего
"""


async def test_report_upload_is_linked_to_task_and_downloadable(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "artifact-store")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), artifact_storage=storage)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        async with transaction(sessionmaker) as session:
            node, token = await nodes.register(
                session,
                name="chi1",
                host="127.0.0.1",
                api_base="http://127.0.0.1:8000",
                roles=["swarmdeck"],
                max_agents=1,
                owner_id=OWNER,
            )
            await queue.enqueue(session, prompt="сделай", owner_id=OWNER)
        async with transaction(sessionmaker) as session:
            claimed = await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity={})
        assert claimed.job is not None
        job_id = uuid.UUID(claimed.job["job_id"])

        headers = {"Authorization": f"Bearer {token}"}
        response = await http.post(
            f"/api/roy/jobs/{job_id}/report",
            json={"lease_epoch": claimed.job["lease_epoch"], "content": REPORT},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        artifact_id = response.json()["artifact_id"]

        async with sessionmaker() as session:
            linked = await artifacts.list_task_artifacts(session, owner_id=OWNER, task_id=job_id)
        assert [str(item.artifact_id) for item in linked] == [artifact_id]

        content = await http.get(f"/api/artifacts/{artifact_id}/content")
        assert content.status_code == 200
        assert content.text == REPORT


async def test_complete_fallback_saves_report_markdown(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "artifact-store")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), artifact_storage=storage)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        async with transaction(sessionmaker) as session:
            node, token = await nodes.register(
                session,
                name="chi2",
                host="127.0.0.1",
                api_base="http://127.0.0.1:8000",
                roles=["swarmdeck"],
                max_agents=1,
                owner_id=OWNER,
            )
            await queue.enqueue(session, prompt="сделай", owner_id=OWNER)
        async with transaction(sessionmaker) as session:
            claimed = await queue.claim(session, node_id=uuid.UUID(node["node_id"]), capacity={})
        assert claimed.job is not None
        job_id = uuid.UUID(claimed.job["job_id"])
        headers = {"Authorization": f"Bearer {token}"}
        response = await http.post(
            f"/api/roy/jobs/{job_id}/complete",
            json={
                "state": "done",
                "lease_epoch": claimed.job["lease_epoch"],
                "result": {"outcome": "completed", "report_markdown": REPORT},
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        saved = response.json()["job"]["result"]
        assert saved["artifact_id"]
        assert "report_markdown" not in saved
