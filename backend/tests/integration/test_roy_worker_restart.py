"""Перезапуск roy-worker из панели: подтверждение, только владелец, честный отказ systemctl.

Регресс-причина (2026-10-20): worker живёт сутками и держит код в памяти, поэтому после деплоя
он работал старым кодом, пока его не перезапустили руками. Кнопка должна уметь это делать —
и не должна падать, если systemctl недоступен или отвечает ошибкой.
"""

from __future__ import annotations

import subprocess
import uuid
from typing import Any

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.services import roy_worker_restart
from swarmdeck.services.commands import PrincipalKind

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=909)


class FakeSystemctl:
    """Подмена вызова systemctl: тесты не трогают настоящую службу."""

    def __init__(self, *, restart_code: int = 0, active: str = "active", timestamps: tuple[str, str] | None = None) -> None:
        self.restart_code = restart_code
        self.active = active
        self.calls: list[tuple[str, ...]] = []
        before, after = timestamps or ("Mon 2026-10-19 10:00:00 UTC", "Tue 2026-10-20 12:00:00 UTC")
        self._timestamps = [before, after]

    async def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args and args[0] == "show":
            value = self._timestamps.pop(0) if len(self._timestamps) > 1 else self._timestamps[0]
            return subprocess.CompletedProcess(["systemctl", *args], 0, f"{value}\n", "")
        if args and args[0] == "is-active":
            return subprocess.CompletedProcess(["systemctl", *args], 0, f"{self.active}\n", "")
        if args and args[0] == "restart":
            return subprocess.CompletedProcess(["systemctl", *args], self.restart_code, "", "Unit not found." if self.restart_code else "")
        raise AssertionError(f"неожиданный вызов systemctl {args}")


@pytest.fixture(autouse=True)
def _unit(monkeypatch):
    """Имя unit из окружения: тест не зависит от того, что установлено на машине."""
    monkeypatch.setenv(roy_worker_restart.UNIT_ENV, "swarmdeck-roy-worker-test")
    monkeypatch.setattr(roy_worker_restart, "_restarting", False)  # флаг процесса не должен протекать между тестами
    yield


def client(sessionmaker, authenticator: Any = None) -> httpx.AsyncClient:
    app = create_app(sessionmaker, authenticator or FixedOwnerAuthenticator(OWNER))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_the_route_restarts_the_unit_and_returns_the_new_start_time(sessionmaker, monkeypatch):
    fake = FakeSystemctl()
    monkeypatch.setattr(roy_worker_restart, "run_systemctl", fake)
    async with client(sessionmaker) as http:
        response = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["unit"] == "swarmdeck-roy-worker-test"
    assert data["restarted"] is True
    assert data["active"] == "active"
    assert data["active_enter_timestamp"] == "Tue 2026-10-20 12:00:00 UTC"
    assert data["previous_active_enter_timestamp"] == "Mon 2026-10-19 10:00:00 UTC"
    assert ("restart", "swarmdeck-roy-worker-test") in fake.calls


async def test_the_route_requires_confirmation(sessionmaker, monkeypatch):
    fake = FakeSystemctl()
    monkeypatch.setattr(roy_worker_restart, "run_systemctl", fake)
    async with client(sessionmaker) as http:
        for body in ({}, {"confirm": True}, {"confirm": "yes"}, {"confirm": "restart", "force": True}):
            response = await http.post("/api/roy/worker/restart", json=body)
            assert response.status_code == 422, (body, response.text)
    assert fake.calls == []  # без подтверждения systemctl не вызывается вовсе


async def test_a_failing_systemctl_is_a_clear_error_not_a_crash(sessionmaker, monkeypatch):
    fake = FakeSystemctl(restart_code=1)
    monkeypatch.setattr(roy_worker_restart, "run_systemctl", fake)
    async with client(sessionmaker) as http:
        response = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "dependency_unavailable"
    # Вывод systemctl в ответ не попадает: там бывают пути и имена юнитов.
    assert "Unit not found" not in response.text


async def test_a_missing_systemctl_binary_is_handled(sessionmaker, monkeypatch):
    async def boom(*args: str):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(roy_worker_restart, "run_systemctl", boom)
    async with client(sessionmaker) as http:
        response = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "dependency_unavailable"


async def test_a_second_restart_is_refused_while_one_is_running(sessionmaker, monkeypatch):
    """Замок: два одновременных рестарта дают гонку и flapping, второй получает state_conflict."""
    started = __import__("asyncio").Event()
    release = __import__("asyncio").Event()

    class Slow(FakeSystemctl):
        async def __call__(self, *args: str):
            if args and args[0] == "restart":
                started.set()
                await release.wait()
            return await super().__call__(*args)

    fake = Slow()
    monkeypatch.setattr(roy_worker_restart, "run_systemctl", fake)
    async with client(sessionmaker) as http:
        first = __import__("asyncio").create_task(
            http.post("/api/roy/worker/restart", json={"confirm": "restart"})
        )
        await started.wait()
        second = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
        release.set()
        done = await first
    assert second.status_code == 409, second.text
    assert second.json()["error"]["code"] == "state_conflict"
    assert done.status_code == 200, done.text


async def test_only_the_owner_may_restart(sessionmaker, monkeypatch):
    fake = FakeSystemctl()
    monkeypatch.setattr(roy_worker_restart, "run_systemctl", fake)
    run_principal = AuthContext(
        principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=uuid.uuid4(), run_id=uuid.uuid4()
    )
    async with client(sessionmaker, FixedContextAuthenticator(run_principal)) as http:
        response = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
    assert response.status_code == 403, response.text
    async with client(sessionmaker, DenyAllAuthenticator()) as http:
        anonymous = await http.post("/api/roy/worker/restart", json={"confirm": "restart"})
    assert anonymous.status_code == 401, anonymous.text
    assert fake.calls == []


async def test_the_restart_is_written_to_the_audit_chain(sessionmaker, monkeypatch):
    from sqlalchemy import text

    from swarmdeck.core.db import transaction

    monkeypatch.setattr(roy_worker_restart, "run_systemctl", FakeSystemctl())
    async with client(sessionmaker) as http:
        assert (await http.post("/api/roy/worker/restart", json={"confirm": "restart"})).status_code == 200
    async with transaction(sessionmaker) as session:
        rows = (
            await session.execute(
                text("SELECT action, target, actor_kind FROM roy_audit_log WHERE action LIKE 'roy_worker%'")
            )
        ).all()
    assert [(row.action, row.actor_kind) for row in rows] == [("roy_worker.restart", "owner")]
    assert rows[0].target == "roy_worker:swarmdeck-roy-worker-test"
