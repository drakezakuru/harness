"""Журнал фоновых задач для владельца: что настроено и чем кончился последний запуск (PostgreSQL)."""

import uuid

import httpx
import pytest
from test_scheduler import age, boot

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import scheduler
from swarmdeck.services.scheduler import JobSpec

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=93)
DAILY = {"kind": "cron", "timezone": "UTC", "expression": "30 4 * * *"}


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_the_owner_sees_every_job_with_its_last_outcome(client, sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    async with transaction(sessionmaker) as session:
        backup = await scheduler.create_job(session, name="backup", schedule=DAILY)
        await scheduler.create_job(session, name="retention", schedule={**DAILY, "expression": "15 5 * * *"})
    assert [(i["name"], i["last_run"]) for i in (await client.get("/api/jobs")).json()["items"]] == [("backup", None), ("retention", None)]

    async def failing(job, due):
        raise OSError("диск /srv/secret-path переполнен")

    async def fine(job, due):
        return "готово: 3 строки"

    for job_name, handler in (("backup", failing), ("retention", fine)):
        async with transaction(sessionmaker) as session:
            job = await scheduler.find_job(session, job_name)
        await age(owner_sessionmaker, job, 25 * 3600)
        await scheduler.tick(sessionmaker, {job_name: JobSpec(handler)})

    items = {i["name"]: i for i in (await client.get("/api/jobs")).json()["items"]}
    assert items["backup"]["last_run"]["status"] == "failed" and items["backup"]["last_run"]["detail"] == "OSError"
    assert "secret-path" not in str(items)  # в запись попадает только тип ошибки
    assert items["retention"]["last_run"]["status"] == "succeeded" and items["retention"]["last_run"]["detail"] == "готово: 3 строки"
    assert items["backup"]["schedule"]["expression"] == "30 4 * * *" and items["backup"]["enabled"] is True
    assert backup.job_key == "backup"
