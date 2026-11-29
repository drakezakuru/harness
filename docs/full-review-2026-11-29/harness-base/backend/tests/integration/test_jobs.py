"""Согласованные jobs: напоминания о сроке ключа идут через планировщик и outbox в личку (PostgreSQL)."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text
from test_scheduler import age, boot

from swarmdeck.bot.delivery import DeliveryWorker
from swarmdeck.bot.transport import TelegramApi
from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.services import jobs, scheduler
from swarmdeck.services.credentials import ingest_credential
from swarmdeck.testing.telegram import OWNER_CHAT, TOKEN, Telegram

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=72)


async def add_key(sessionmaker, *, expires_in_days, provider="acme"):
    master, hmac_key = os.urandom(32), os.urandom(32)
    async with transaction(sessionmaker) as session:
        credential = await ingest_credential(
            session, provider=provider, kind="api_key", label="synthetic", secret=SecretValue("synthetic-" + os.urandom(16).hex()),
            master_keys=CryptoKeyRing({1: master}, 1), hmac_key=hmac_key, actor_id=str(OWNER), owner_authorized=True,
            expires_at=(datetime.now(UTC) + timedelta(days=expires_in_days)).replace(hour=12, minute=0, second=0, microsecond=0),  # календарные сутки: тест не зависит от часа запуска
        )
    return credential


def delivery(sessionmaker, telegram):
    api = TelegramApi(TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(telegram.handler)))
    return DeliveryWorker(sessionmaker, api, chat_id=OWNER_CHAT, owner_id=OWNER)


async def test_default_jobs_are_created_once_and_owner_edits_survive(sessionmaker):
    async with transaction(sessionmaker) as session:
        assert await jobs.ensure_default_jobs(session, jobs.build_registry(sessionmaker)) == ["key_expiry_reminder"]
    async with transaction(sessionmaker) as session:
        assert await jobs.ensure_default_jobs(session, jobs.build_registry(sessionmaker)) == []  # повторный запуск процесса ничего не дублирует
        (job,) = await scheduler.list_jobs(session)
        edited = await scheduler.update_schedule(session, job.job_id, expected_revision=job.revision, schedule={"kind": "daily", "timezone": "Europe/Moscow", "local_time": "10:30"})
    async with transaction(sessionmaker) as session:
        await jobs.ensure_default_jobs(session, jobs.build_registry(sessionmaker))
        assert (await scheduler.list_jobs(session))[0].schedule == edited.schedule


async def test_a_key_expiring_in_a_week_gets_one_reminder_and_a_far_one_none(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    soon = await add_key(sessionmaker, expires_in_days=7, provider="soon-provider")
    await add_key(sessionmaker, expires_in_days=40, provider="far-provider")
    async with transaction(sessionmaker) as session:
        await jobs.ensure_default_jobs(session, jobs.build_registry(sessionmaker))
        (job,) = await scheduler.list_jobs(session)
        await scheduler.update_schedule(session, job.job_id, expected_revision=job.revision, schedule={"kind": "cron", "timezone": "UTC", "expression": "* * * * *"})
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE scheduler_jobs SET last_due_at = now() - interval '3 hours'"))

    report = await scheduler.tick(sessionmaker, jobs.build_registry(sessionmaker))
    assert report.succeeded == ["key_expiry_reminder"]
    telegram = Telegram()
    await delivery(sessionmaker, telegram).tick()
    texts = [p["text"] for p in telegram.sent("sendMessage") if "Ключ" in p["text"]]
    assert len(texts) == 1 and "soon-provider" in texts[0] and "через 7 дн." in texts[0] and "far-provider" not in texts[0]
    assert soon.mask in texts[0]
    assert not any("synthetic-" in t for t in texts)  # секрет в сообщение не попадает


async def test_the_backup_job_runs_the_local_backup_and_applies_owner_retention_when_configured(sessionmaker, owner_sessionmaker, tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from swarmdeck.ops.backup import PgTarget

    dsn = os.environ.get("SWARMDECK_TEST_PG_ADMIN_DSN") or "postgresql://root@/postgres?host=/var/run/postgresql"
    calls = []
    pruned = []

    def fake_backup(target, directory, *, keep, artifact_root):
        calls.append((target.dbname, Path(directory), keep, artifact_root))

        class Result:
            path = Path(directory) / "swarmdeck-backup-1.tar.gz"
            removed = ()

        return Result()

    def fake_prune(directory, *args, **kwargs):
        pruned.append(Path(directory))
        return ()

    monkeypatch.setattr(jobs, "create_backup", fake_backup)
    monkeypatch.setattr(jobs, "prune_backups", fake_prune)
    registry = jobs.build_registry(sessionmaker, OWNER, backup=jobs.BackupConfig(PgTarget.from_conninfo(dsn, "swarmdeck"), tmp_path, tmp_path / "store"))
    assert "backup" in registry and "backup" not in jobs.build_registry(sessionmaker, OWNER)  # без настройки job'а нет
    await boot(sessionmaker)
    async with transaction(sessionmaker) as session:
        assert set(await jobs.ensure_default_jobs(session, registry)) == {"key_expiry_reminder", "backup", "feeds_sweep", "findings_scout", "findings_verdicts"}  # feeds_sweep создаётся выключенным
        job = await scheduler.find_job(session, "backup")
        assert job.schedule["expression"] == "30 4 * * *"
    await age(owner_sessionmaker, job, 25 * 3600)  # раз в сутки: за 25 часов слот наступил точно
    report = await scheduler.tick(sessionmaker, registry)
    # keep=None: число копий не режется ротацией внутри create_backup, хранение решает политика владельца
    assert "backup" in report.succeeded and calls == [("swarmdeck", tmp_path, None, tmp_path / "store")]
    assert pruned == [tmp_path]  # политика владельца применяется после успешной копии
