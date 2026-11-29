# SPDX-License-Identifier: AGPL-3.0-or-later
"""Волна 6: HTTP-поверхности — архив, карта, согласие телеметрии (владелец)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.routes import roy_archive, roy_map, roy_telemetry
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services import roy_archive as archive_service

pytestmark = [pytest.mark.pg]

OWNER = uuid.UUID(int=606)
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)

DDL = """
CREATE TABLE IF NOT EXISTS roy_agent_events (
    event_id bigserial PRIMARY KEY, job_id uuid, node_id uuid, kind text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb, at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS roy_nodes (
    node_id uuid PRIMARY KEY, name text NOT NULL UNIQUE, host text, api_base text,
    roles text[] NOT NULL DEFAULT '{}', max_agents integer,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS roy_node_metrics (
    node_id uuid NOT NULL, at timestamptz NOT NULL, load1 real, load5 real,
    ram_free_mb integer, ram_total_mb integer, disk_free_gb real,
    agents_running integer, agents_max integer
);
CREATE TABLE IF NOT EXISTS roy_telemetry_settings (
    singleton_id smallint PRIMARY KEY, enabled boolean NOT NULL DEFAULT false,
    consent_version text, consented_at timestamptz, endpoint text,
    revision bigint NOT NULL DEFAULT 1, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS roy_telemetry_spool (
    id bigserial PRIMARY KEY, at timestamptz NOT NULL DEFAULT now(), kind text NOT NULL,
    payload jsonb NOT NULL, attempts integer NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz, last_error text
);
"""


async def _client(owner_sessionmaker):
    app = create_app(owner_sessionmaker, FixedOwnerAuthenticator(OWNER))
    for module in (roy_archive, roy_map, roy_telemetry):
        app.include_router(module.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _ddl(engine) -> None:
    async with engine.begin() as conn:
        for statement in DDL.split(";"):
            if statement.strip():
                await conn.execute(text(statement))


async def test_map_route_returns_node_cards(owner_engine, owner_sessionmaker):
    await _ddl(owner_engine)
    node_id = uuid.uuid4()
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO roy_nodes (node_id, name, host, roles, max_agents, token_hash) VALUES (:id, 'chi1', '1.2.3.4', ARRAY['swarmdeck'], 2, '')"),
            {"id": node_id},
        )
        await conn.execute(
            text("INSERT INTO roy_node_metrics (node_id, at, load1, load5, ram_free_mb, ram_total_mb, disk_free_gb, agents_running, agents_max) "
                 "VALUES (:id, :at, 0.5, 0.4, 2000, 8000, 50, 0, 2)"),
            {"id": node_id, "at": datetime.now(UTC) - timedelta(seconds=5)},
        )
    async with await _client(owner_sessionmaker) as client:
        response = await client.get("/api/roy/map")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["cost_window_hours"] == 24
    assert data["nodes"][0]["name"] == "chi1" and data["nodes"][0]["health"] == "ok"


async def test_archive_routes_list_download_and_run(owner_engine, owner_sessionmaker, tmp_path, monkeypatch):
    monkeypatch.setenv(archive_service.ARCHIVE_ENV, str(tmp_path))
    await _ddl(owner_engine)
    job_id, node_id = uuid.UUID(int=607), uuid.UUID(int=608)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) "
                "VALUES (:id, :id, 'coder', 'owner', 'archive-route-test', :owner, 'queued') "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": job_id, "owner": OWNER},
        )
        await conn.execute(
            text(
                "INSERT INTO roy_nodes (node_id, name, host, token_hash) "
                "VALUES (:id, 'archive-route-node', '', '') ON CONFLICT (node_id) DO NOTHING"
            ),
            {"id": node_id},
        )
        await conn.execute(
            text(
                "INSERT INTO roy_agent_events (job_id, node_id, kind, payload, at) "
                "VALUES (:job, :node, 'log', '{}'::jsonb, :at)"
            ),
            {"job": job_id, "node": node_id, "at": datetime.now(UTC) - timedelta(days=40)},
        )
    async with await _client(owner_sessionmaker) as client:
        run = await client.post("/api/roy/archive/run")
        assert run.status_code == 200 and run.json()["data"]["archived"] == 1
        listed = await client.get("/api/roy/archive")
        assert listed.status_code == 200 and len(listed.json()["data"]["items"]) == 1
        month = listed.json()["data"]["items"][0]["month"]
        download = await client.get(f"/api/roy/archive/{month}")
        assert download.status_code == 200
        assert download.headers["content-type"] == "application/gzip"
        assert download.content[:2] == b"\x1f\x8b"
        assert (await client.get("/api/roy/archive/2026-99")).status_code == 422


async def test_telemetry_consent_route_opt_in(owner_engine, owner_sessionmaker):
    await _ddl(owner_engine)
    async with await _client(owner_sessionmaker) as client:
        initial = await client.get("/api/roy/telemetry")
        assert initial.status_code == 200
        data = initial.json()["data"]
        assert data["enabled"] is False and data["needs_consent"] is True
        assert data["field_groups"] and data["doc_path"].endswith("ТЕЛЕМЕТРИЯ-ПОЛЯ.md")

        saved = await client.post(
            "/api/roy/telemetry/consent",
            json={"enabled": True, "consent_version": data["consent_version_required"], "expected_revision": "0"},
        )
        assert saved.status_code == 200
        assert saved.json()["data"]["enabled"] is True and saved.json()["data"]["needs_consent"] is False

        queued = await client.post("/api/roy/telemetry/test")
        assert queued.status_code == 200 and queued.json()["data"]["queued"] is True

        bad = await client.post(
            "/api/roy/telemetry/consent",
            json={"enabled": False, "consent_version": data["consent_version_required"], "expected_revision": "0"},
        )
        assert bad.status_code == 409