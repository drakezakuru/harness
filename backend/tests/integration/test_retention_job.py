"""Суточный ретеншн (A8): job есть только при настроенной роли retention и удаляет ровно то, что решил владелец."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_feed_paging import make_event
from test_findings import age, counts, draft, ingest, scene  # noqa: F401

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RETENTION
from swarmdeck.services import events, findings, jobs, scheduler

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)


async def run_job(pg_db, sessionmaker):
    engine = pg_db.engine(role=RETENTION)
    try:
        registry = jobs.build_registry(sessionmaker, OWNER, retention=jobs.RetentionConfig(async_sessionmaker(engine, expire_on_commit=False)))
        spec = registry["retention"]
        return await spec.handler(None, datetime.now(UTC))
    finally:
        await engine.dispose()


async def test_the_job_purges_only_the_old_delivered_prefix_of_the_feed_and_old_delivered_outbox(sessionmaker, owner_sessionmaker, pg_db):
    async with owner_sessionmaker() as session:
        old_at = await session.scalar(text("SELECT clock_timestamp() - interval '31 days'"))
    async with transaction(sessionmaker) as session:
        old_event = await events.emit(session, make_event(occurred_at=old_at))
        young_event = await events.emit(session, make_event())
        pending = await events.emit(session, make_event(occurred_at=old_at))  # старое, но недоставленное: удерживает ленту
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE outbox_deliveries SET state = 'delivered' WHERE event_id IN (:a, :b)"), {"a": old_event, "b": young_event})

    summary = await run_job(pg_db, sessionmaker)
    assert "лента: 1" in summary and "исходящие: 1" in summary
    async with transaction(owner_sessionmaker) as session:
        feed_ids = set((await session.scalars(text("SELECT event_id FROM feed_events"))).all())
        outbox_ids = set((await session.scalars(text("SELECT event_id FROM outbox_events"))).all())
    assert old_event not in feed_ids and {young_event, pending} <= feed_ids
    assert old_event not in outbox_ids and {young_event, pending} <= outbox_ids
    assert "лента: 0" in await run_job(pg_db, sessionmaker)  # повтор ничего не удаляет


async def test_the_job_purges_old_ordinary_cards_but_keeps_favorites_and_young_ones(scene, owner_sessionmaker, pg_db):  # noqa: F811
    sessionmaker = scene.sessionmaker
    plain = (await ingest(scene, draft(plan_ref="plain"))).finding
    favorite = (await ingest(scene, draft(plan_ref="fav"))).finding
    young = (await ingest(scene, draft(plan_ref="young"))).finding
    async with transaction(sessionmaker) as session:
        favorite = await findings.set_favorite(session, owner_id=scene.owner, finding_id=favorite.finding_id, expected_revision=favorite.revision, favorite=True)
    for item in (plain, favorite):
        await age(owner_sessionmaker, item.finding_id, 31)
    await age(owner_sessionmaker, young.finding_id, 29)

    assert "карточки: 1" in await run_job(pg_db, sessionmaker)
    assert (await counts(owner_sessionmaker))["findings"] == 2  # избранное и молодая карточка остались
    assert "карточки: 0" in await run_job(pg_db, sessionmaker)


async def test_the_job_exists_only_when_the_retention_role_is_configured(sessionmaker, pg_db):
    assert "retention" not in jobs.build_registry(sessionmaker, OWNER)
    engine = pg_db.engine(role=RETENTION)
    try:
        registry = jobs.build_registry(sessionmaker, OWNER, retention=jobs.RetentionConfig(async_sessionmaker(engine)))
        assert "retention" in registry
        async with transaction(sessionmaker) as session:
            assert "retention" in await jobs.ensure_default_jobs(session, registry)
            job = await scheduler.find_job(session, "retention")
        assert job.schedule["expression"] == "15 5 * * *" and job.schedule["timezone"] == "UTC"
    finally:
        await engine.dispose()


async def test_the_job_purges_old_login_attempts_and_finished_sessions_but_not_recent_or_live_ones(sessionmaker, owner_sessionmaker, pg_db):
    async with transaction(owner_sessionmaker) as session:
        for age_days, ok in ((10, False), (10, True), (1, False)):
            await session.execute(
                text("INSERT INTO login_attempts (attempt_id, client_key, succeeded, at) VALUES (gen_random_uuid(), 'k', :ok, now() - make_interval(days => :d))"),
                {"ok": ok, "d": age_days},
            )
        for expires_days, revoked_days in ((10, None), (-5, None), (-5, 9), (-5, 1)):  # (истекла N дней назад или истечёт через -N, отозвана N дней назад)
            await session.execute(
                text(
                    "INSERT INTO owner_sessions (session_id, owner_id, token_hash, remember, created_at, last_seen_at, expires_at, revoked_at) "
                    "VALUES (gen_random_uuid(), :o, 'sha256:' || encode(sha256(gen_random_uuid()::text::bytea), 'hex'), false, now() - interval '30 days', now() - interval '30 days', "
                    "now() - make_interval(days => :e), CASE WHEN CAST(:r AS int) IS NULL THEN NULL ELSE now() - make_interval(days => CAST(:r AS int)) END)"
                ),
                {"o": OWNER, "e": expires_days, "r": revoked_days},
            )
    summary = await run_job(pg_db, sessionmaker)
    async with transaction(owner_sessionmaker) as session:
        attempts = (await session.execute(text("SELECT count(*) FROM login_attempts"))).scalar_one()
        sessions = (await session.execute(text("SELECT count(*) FROM owner_sessions"))).scalar_one()
    assert attempts == 1 and "вход:" in summary  # осталась только свежая попытка
    assert sessions == 2  # удалены истёкшая и отозванная раньше недели; живая и недавно отозванная остались
