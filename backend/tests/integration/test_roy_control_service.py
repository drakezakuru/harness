"""Сервис панели роя на PostgreSQL: флаги, настройки, read-only и аудит."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import roy_control
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=1)

_FLAGS = """
DROP TABLE IF EXISTS roy_feature_flags CASCADE;
CREATE TABLE roy_feature_flags (
    screen text PRIMARY KEY,
    enabled boolean NOT NULL DEFAULT true,
    revision bigint NOT NULL DEFAULT 1,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""

_SETTINGS = """
DROP TABLE IF EXISTS roy_settings CASCADE;
CREATE TABLE roy_settings (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    revision bigint NOT NULL DEFAULT 1,
    budget_limit_usd numeric(12,2) NOT NULL DEFAULT 100,
    budget_window_hours integer NOT NULL DEFAULT 24,
    max_agents integer,
    max_agents_hard_cap integer NOT NULL DEFAULT 3,
    ram_min_free_mb integer NOT NULL DEFAULT 2048,
    cpu_max_load1 real NOT NULL DEFAULT 3.0,
    disk_min_free_gb real NOT NULL DEFAULT 20,
    models jsonb NOT NULL DEFAULT '["ds/deepseek-v4.1-flash-1017","kimi-k3","flash","pro"]'::jsonb,
    storage_hot_days integer NOT NULL DEFAULT 30,
    archive_enabled boolean NOT NULL DEFAULT true,
    home_retention_days integer NOT NULL DEFAULT 7,
    log_max_mb integer NOT NULL DEFAULT 100,
    log_files integer NOT NULL DEFAULT 3,
    telemetry_enabled boolean NOT NULL DEFAULT false,
    telemetry_endpoint text,
    role_permissions jsonb NOT NULL DEFAULT '{"owner":["*"],"operator":["pause"]}'::jsonb,
    owner_id uuid,
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""


async def _create(owner_sessionmaker, sql: str, *grants: str) -> None:
    async with transaction(owner_sessionmaker) as session:
        for statement in sql.split(";"):
            if statement.strip():
                await session.execute(text(statement))
        for grant in grants:
            await session.execute(text(grant))


async def test_flags_roundtrip_and_stale_revision(sessionmaker, owner_sessionmaker):
    await _create(owner_sessionmaker, _FLAGS, "GRANT SELECT, INSERT, UPDATE ON roy_feature_flags TO swarmdeck_runtime")
    async with transaction(sessionmaker) as session:
        for screen in roy_control.SCREENS:
            await session.execute(
                text(
                    "INSERT INTO roy_feature_flags (screen, enabled, revision) "
                    "VALUES (:screen, true, 1)"
                ),
                {"screen": screen},
            )
    async with transaction(sessionmaker) as session:
        current = await roy_control.get_feature_flags(session)
    assert current["revision"] == "1"
    assert current["source"] == "database"
    assert all(current["flags"].values())

    wanted = {screen: screen != "queue" for screen in roy_control.SCREENS}
    wanted[roy_control.COST_ENFORCEMENT_FLAG] = False
    async with transaction(sessionmaker) as session:
        saved = await roy_control.set_feature_flags(
            session, wanted, expected_revision="1", actor_id=OWNER
        )
    assert saved["revision"] == "2"
    assert saved["flags"]["queue"] is False
    assert saved["flags"][roy_control.COST_ENFORCEMENT_FLAG] is False

    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as error:
            await roy_control.set_feature_flags(
                session, wanted, expected_revision="1", actor_id=OWNER
            )
    assert error.value.code is ErrorCode.stale_revision


async def test_settings_roundtrip(sessionmaker, owner_sessionmaker):
    await _create(owner_sessionmaker, _SETTINGS, "GRANT SELECT, INSERT, UPDATE ON roy_settings TO swarmdeck_runtime")
    async with transaction(sessionmaker) as session:
        await session.execute(text("INSERT INTO roy_settings (singleton_id) VALUES (1)"))
    async with transaction(sessionmaker) as session:
        current = await roy_control.get_settings(session)
    assert current["budget_limit_usd"] == 100.0
    assert current["persisted"] is True

    updated = {**roy_control.DEFAULT_SETTINGS, "budget_limit_usd": 12.5, "models": ["own/kimi-k3.1-pro"]}
    async with transaction(sessionmaker) as session:
        saved = await roy_control.set_settings(
            session, updated, expected_revision=current["revision"], actor_id=OWNER
        )
    assert saved["budget_limit_usd"] == 12.5
    assert saved["models"] == ["own/kimi-k3.1-pro"]
    assert saved["revision"] == "2"


async def test_read_only_marker_blocks_writes(sessionmaker, owner_sessionmaker):
    await _create(owner_sessionmaker, _FLAGS, "GRANT SELECT, INSERT, UPDATE ON roy_feature_flags TO swarmdeck_runtime")
    await _create(
        owner_sessionmaker,
        """
DROP TABLE IF EXISTS roy_control_state CASCADE;
CREATE TABLE roy_control_state (
    singleton_id smallint PRIMARY KEY DEFAULT 1,
    read_only boolean NOT NULL DEFAULT false,
    reason text,
    changed_at timestamptz NOT NULL DEFAULT now()
)
""",
        "GRANT SELECT, INSERT, UPDATE ON roy_control_state TO swarmdeck_runtime",
    )
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("INSERT INTO roy_control_state (singleton_id, read_only, reason) VALUES (1, true, '0069')")
        )
    async with transaction(sessionmaker) as session:
        status = await roy_control.read_only_status(session)
        assert status["active"] is True
        assert status["source"] == "database"
        with pytest.raises(SwarmError) as error:
            await roy_control.ensure_writable(session)
    assert error.value.code is ErrorCode.state_conflict

async def test_audit_hash_chain_is_verified(sessionmaker, owner_sessionmaker):
    await _create(owner_sessionmaker, _FLAGS, "GRANT SELECT, INSERT, UPDATE ON roy_feature_flags TO swarmdeck_runtime")
    # После 0071 журнал один: `roy_audit_log` с hash-chain; `audit_log` — read-only view.
    wanted = dict.fromkeys(roy_control.SCREENS, True)
    for revision in ("0", "1"):
        async with transaction(sessionmaker) as session:
            await roy_control.set_feature_flags(
                session,
                wanted,
                expected_revision=revision,
                actor_id=OWNER,
            )
    async with transaction(sessionmaker) as session:
        verified = await roy_control.verify_audit_chain(session)
    assert verified["supported"] is True
    assert verified["ok"] is True
    assert verified["checked"] >= 2


async def _read_jobs(sessionmaker, via: str, **params):
    if via == "service":
        async with transaction(sessionmaker) as session:
            return await roy_control.list_jobs(session, **params)

    import httpx

    from swarmdeck.api.app import create_app
    from swarmdeck.api.testing import FixedOwnerAuthenticator

    # Use normal router discovery, without a duplicate route or a stubbed service.
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/roy/jobs", params=params)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("via", ["service", "api"])
async def test_list_jobs_empty_with_migrated_specs(sessionmaker, via):
    async with transaction(sessionmaker) as session:
        # The absent-table fallback would bypass the original await/.all() regression.
        assert await session.scalar(text("SELECT to_regclass('public.roy_job_specs')"))
        assert await session.scalar(text("SELECT count(*) FROM tasks")) == 0

    assert await _read_jobs(sessionmaker, via) == {
        "schema_version": "0.2", "items": [], "next_cursor": None,
    }


@pytest.mark.parametrize("via", ["service", "api"])
@pytest.mark.parametrize(
    ("holder_state", "agent_name"),
    [("starting", None), ("running", "busy-zone-agent")],
    ids=["starting-role-fallback", "running-agent-name"],
)
async def test_list_jobs_reports_busy_zone(
    sessionmaker, owner_sessionmaker, via, holder_state, agent_name,
):
    from swarmdeck.roy_control import nodes, queue
    from swarmdeck.services import agent_registry

    async with transaction(sessionmaker) as session:
        await nodes.register(
            session, name="private-test-node", host="127.0.0.1",
            api_base="http://127.0.0.1:8000", roles=["swarmdeck"],
            max_agents=2, owner_id=OWNER,
        )
        holder = await queue.enqueue(
            session, prompt="Synthetic zone holder", zone="swarmdeck",
            role="coder", owner_id=OWNER,
        )
        waiting = await queue.enqueue(
            session, prompt="Synthetic queued job", zone="swarmdeck",
            role="researcher", owner_id=OWNER,
        )
        if agent_name is not None:
            await agent_registry.register(
                session, name=agent_name, role="coder", launch_method="backend",
                task_id=holder["job_id"],
            )
    # Set up a holder without starting a worker, scheduler or provider call.
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET state = :state WHERE id = :id"),
            {"state": holder_state, "id": uuid.UUID(holder["job_id"])},
        )
        assert await session.scalar(text("SELECT count(*) FROM roy_job_specs")) == 2

    # Holder is outside this filtered page; the busy-zone query must still find it.
    page = await _read_jobs(sessionmaker, via, state="queued", zone="swarmdeck")
    assert page["schema_version"] == "0.2"
    assert page["next_cursor"] is None
    assert len(page["items"]) == 1
    job = page["items"][0]
    assert job["job_id"] == job["task_id"] == waiting["job_id"]
    assert job["state"] == "queued"
    assert job["zone"] == "swarmdeck"
    assert job["role"] == "researcher"
    assert job["reason"] == f"зона занята: {agent_name or 'coder'}"


async def test_routes_answer_with_owner_principal(sessionmaker):
    import httpx

    from swarmdeck.api.app import create_app
    from swarmdeck.api.routes import roy_control as route
    from swarmdeck.api.testing import FixedOwnerAuthenticator

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.include_router(route.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        status = await client.get("/api/roy/status")
        assert status.status_code == 200, status.text
        assert status.json()["active"] is False
        features = await client.get("/api/roy/features")
        assert features.status_code == 200, features.text
        assert features.json()["flags"] == {
            **dict.fromkeys(roy_control.SCREENS, True),
            roy_control.COST_ENFORCEMENT_FLAG: True,
        }
        nodes = await client.get("/api/roy/nodes")
        assert nodes.status_code == 200, nodes.text
        items = nodes.json()["items"]
        # До миграции волны 1 таблицы roy_nodes нет — показывается локальный CHI1.
        # После миграции таблица есть и пуста, пока узел не зарегистрирован.
        assert items == [] or items[0]["source"] == "fallback"
