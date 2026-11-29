"""Волна 5 (pg): настройки дневного лимита, журнал расхода, лимит задачи и отчёт по волне.

Таблицы создаются фикстурой тем же DDL, что передан сборщику в REPORT (после миграции
`CREATE TABLE IF NOT EXISTS` станет холостым).
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import text as sql_text

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import roy_economy as economy
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=505)
OWNER2 = uuid.UUID(int=506)
JOB = uuid.UUID(int=551)
JOB2 = uuid.UUID(int=553)
WAVE = uuid.UUID(int=552)
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)

DDL = (
    """
    CREATE TABLE IF NOT EXISTS roy_economy_settings (
        owner_id uuid PRIMARY KEY,
        daily_limit_usd numeric(24,12) NOT NULL DEFAULT 50 CHECK (daily_limit_usd > 0),
        window_hours integer NOT NULL DEFAULT 24 CHECK (window_hours BETWEEN 1 AND 168),
        revision bigint NOT NULL DEFAULT 1,
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS roy_usage_ledger (
        ledger_id uuid PRIMARY KEY,
        owner_id uuid,
        job_id uuid,
        wave_id uuid,
        source text NOT NULL,
        event_key text NOT NULL,
        model text,
        agent text,
        tokens_in bigint NOT NULL DEFAULT 0,
        tokens_out bigint NOT NULL DEFAULT 0,
        cache_read bigint NOT NULL DEFAULT 0,
        cost_usd numeric(24,12),
        observed_at timestamptz NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        reasoning text,
        UNIQUE (source, event_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_job ON roy_usage_ledger (job_id, observed_at)",
    "CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_owner ON roy_usage_ledger (owner_id, observed_at)",
    "CREATE INDEX IF NOT EXISTS ix_roy_usage_ledger_wave ON roy_usage_ledger (wave_id)",
    """
    CREATE TABLE IF NOT EXISTS roy_job_specs (
        task_id uuid PRIMARY KEY,
        owner_id uuid,
        zone text,
        role text,
        model text,
        bridge text,
        budget_limit numeric(24,12),
        requires jsonb NOT NULL DEFAULT '{}'::jsonb,
        node_pin text,
        capabilities text[] NOT NULL DEFAULT '{}'
    )
    """,
    f"GRANT SELECT, INSERT, UPDATE ON roy_economy_settings TO {RUNTIME}",
    f"GRANT SELECT, INSERT ON roy_usage_ledger TO {RUNTIME}",
    f"GRANT SELECT, INSERT, UPDATE ON roy_job_specs TO {RUNTIME}",
)


@pytest.fixture
async def economy_schema(owner_engine):
    async with owner_engine.begin() as conn:
        for statement in DDL:
            await conn.execute(sql_text(statement))


async def test_settings_default_and_update(economy_schema, sessionmaker):
    async with transaction(sessionmaker) as session:
        default = await economy.get_settings(session, OWNER)
        changed = await economy.set_settings(
            session,
            OWNER,
            daily_limit_usd=Decimal("12.5"),
            window_hours=48,
            expected_revision=default.revision,
        )
    assert default.daily_limit_usd == Decimal("50") and default.revision == 1
    assert changed.daily_limit_usd == Decimal("12.5") and changed.revision == default.revision + 1
    async with transaction(sessionmaker) as session:
        again = await economy.get_settings(session, OWNER)
        assert again.daily_limit_usd == changed.daily_limit_usd
        assert again.window_hours == changed.window_hours and again.revision == changed.revision
        with pytest.raises(SwarmError) as stale:
            await economy.set_settings(
                session,
                OWNER,
                daily_limit_usd="9",
                expected_revision=default.revision,
            )
        assert stale.value.code.value == "stale_revision"


async def test_usage_ledger_job_and_daily_limits(economy_schema, sessionmaker):
    async with transaction(sessionmaker) as session:
        for job, owner in ((JOB, OWNER), (JOB2, OWNER2)):
            await session.execute(
                sql_text(
                    "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
                    "VALUES (:id, :id, 'coder', 'owner', 'economy-test', :owner, 'queued') "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {"id": job, "owner": owner},
            )
        await session.execute(
            sql_text("INSERT INTO roy_job_specs (task_id, owner_id, budget_limit) VALUES (:job, :owner, 1.0)"),
            {"job": JOB, "owner": OWNER},
        )
        known = economy.TokenRecord(
            "opencode", "e1", 1000, 200, NOW, job_id=JOB, wave_id=WAVE, owner_id=OWNER,
            agent="roy-1", model="kimi-k3", cost_usd=Decimal("0.4"),
        )
        unknown = economy.TokenRecord(
            "bridge", "e2", 500, 100, NOW, job_id=JOB, wave_id=WAVE, owner_id=OWNER,
            agent="roy-1", model="flash",
        )
        assert await economy.record_usage(session, [known, known, unknown]) == 2
        assert await economy.record_usage(session, [known]) == 0  # дедуп (source, event_key)
        spent = await economy.job_usage(session, JOB)
        assert spent.calls == 2 and spent.tokens_total == 1800 and spent.unknown_calls == 1
        with pytest.raises(SwarmError) as unknown_cost:  # цена одного вызова неизвестна
            await economy.enforce_job_budget(session, JOB)
        assert unknown_cost.value.code.value == "budget_unknown"

        await session.execute(
            sql_text("INSERT INTO roy_job_specs (task_id, owner_id, budget_limit) VALUES (:job, :owner, 1.0)"),
            {"job": JOB2, "owner": OWNER2},
        )
        await economy.record_usage(
            session,
            [
                economy.TokenRecord(
                    "opencode", "k1", 10, 1, NOW, job_id=JOB2, owner_id=OWNER, cost_usd=Decimal("0.9")
                )
            ],
        )
        status = await economy.enforce_job_budget(session, JOB2, additional_usd=Decimal("0.05"))
        assert status.exceeded is False
        before_start = await economy.enforce_start_budget(
            session, JOB2, OWNER2, additional_usd=Decimal("0.05"), now=NOW
        )
        assert before_start["job"]["exceeded"] is False and before_start["daily"]["exceeded"] is False
        with pytest.raises(SwarmError) as over:
            await economy.enforce_job_budget(session, JOB2, additional_usd=Decimal("0.2"))
        assert over.value.code.value == "budget_exceeded"


async def test_daily_budget_and_wave_report(economy_schema, sessionmaker):
    async with transaction(sessionmaker) as session:
        await economy.set_settings(session, OWNER, daily_limit_usd="1")
        await economy.record_usage(
            session,
            [
                economy.TokenRecord(
                    "opencode", "w1", 100, 10, NOW, job_id=JOB, wave_id=WAVE, owner_id=OWNER,
                    agent="a", model="kimi-k3", cost_usd=Decimal("0.3"),
                ),
                economy.TokenRecord(
                    "opencode", "w2", 200, 20, NOW, job_id=JOB, wave_id=WAVE, owner_id=OWNER,
                    agent="b", model="flash", cost_usd=Decimal("0.2"),
                ),
            ],
        )
        daily = await economy.daily_usage(session, OWNER, now=NOW, window_hours=24)
        assert daily.known_cost_usd == Decimal("0.5")
        status = await economy.enforce_daily_budget(session, OWNER, now=NOW)
        assert status.exceeded is False and status.remaining_usd == Decimal("0.5")
        report = await economy.wave_report(session, WAVE)
    assert report["totals"]["tokens_total"] == 330
    assert {item["label"] for item in report["by_agent"]} == {"a", "b"}
    assert {item["label"] for item in report["by_model"]} == {"kimi-k3", "flash"}