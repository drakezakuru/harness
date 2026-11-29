# SPDX-License-Identifier: AGPL-3.0-or-later
"""Волна 6: карточки узлов — формула ёмкости, здоровье, честные «нет данных», выборка из БД."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import roy_map

pytestmark = [pytest.mark.pg]

NODE_ID = uuid.uuid4()
NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)

DDL = """
CREATE TABLE IF NOT EXISTS roy_nodes (
    node_id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    host text,
    api_base text,
    roles text[] NOT NULL DEFAULT '{}',
    max_agents integer,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS roy_node_metrics (
    node_id uuid NOT NULL,
    at timestamptz NOT NULL,
    load1 real,
    load5 real,
    ram_free_mb integer,
    ram_total_mb integer,
    disk_free_gb real,
    agents_running integer,
    agents_max integer
);
CREATE TABLE IF NOT EXISTS agent_registry (
    agent_id uuid PRIMARY KEY,
    name text NOT NULL,
    role text NOT NULL,
    goal text NOT NULL DEFAULT '',
    launch_method text NOT NULL,
    status text NOT NULL,
    task_id uuid,
    node_id uuid,
    log_path text,
    pid integer,
    heartbeat_at timestamptz,
    registered_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    last_steer_at timestamptz,
    revision bigint NOT NULL DEFAULT 1
);
ALTER TABLE agent_registry ADD COLUMN IF NOT EXISTS node_id uuid;
"""


def test_capacity_matches_architecture_formula():
    assert roy_map.capacity(max_agents=2, agents_running=0, free_ram_mb=1200, load1=0.8, disk_free_gb=50) == 22.0
    assert roy_map.capacity(max_agents=2, agents_running=2, free_ram_mb=0, load1=0, disk_free_gb=50) == 0.0
    assert roy_map.capacity(max_agents=2, agents_running=0, free_ram_mb=4000, load1=1, disk_free_gb=10) == -15.0


def test_card_health_and_reasons():
    node = {"node_id": NODE_ID, "name": "chi1", "host": "1.2.3.4", "roles": ["swarmdeck"], "max_agents": 2, "enabled": True}
    metrics = {"at": NOW - timedelta(seconds=10), "load1": 0.5, "load5": 0.4, "ram_free_mb": 2000,
               "ram_total_mb": 8000, "disk_free_gb": 50.0, "agents_running": 1, "agents_max": 2}
    card = roy_map.build_card(node, metrics=metrics, agents_running=1, queue_count=3, cost_24h=0.12, now=NOW)
    assert card["health"] == "ok" and card["reasons"] == []
    assert card["agents_running"] == 1 and card["agents_max"] == 2
    assert card["queue_count"] == 3 and card["cost_24h_usd"] == 0.12
    assert card["capacity"] == 17.5

    stale = roy_map.build_card(node, metrics={**metrics, "at": NOW - timedelta(minutes=10)}, now=NOW)
    assert stale["health"] == "stale" and "метрики устарели" in stale["reasons"] and stale["capacity"] == 0.0

    unknown = roy_map.build_card(node, metrics=None, now=NOW)
    assert unknown["health"] == "unknown" and unknown["load1"] is None and unknown["cost_24h_usd"] is None

    off = roy_map.build_card({**node, "enabled": False}, metrics=metrics, now=NOW)
    assert off["health"] == "off" and "выключен владельцем" in off["reasons"]

    busy = roy_map.build_card({**node, "max_agents": 1}, metrics={**metrics, "agents_running": 1}, agents_running=1, now=NOW)
    assert busy["health"] == "busy"


async def test_node_cards_read_latest_metrics_agents_and_queue(owner_engine, owner_sessionmaker):
    async with owner_engine.begin() as conn:
        for statement in DDL.split(";"):
            if statement.strip():
                await conn.execute(text(statement))
        await conn.execute(
            text("INSERT INTO roy_nodes (node_id, name, host, roles, max_agents, enabled, token_hash) "
                 "VALUES (:id, 'chi1', '1.2.3.4', ARRAY['swarmdeck'], 2, true, '')"),
            {"id": NODE_ID},
        )
        await conn.execute(
            text("INSERT INTO roy_node_metrics (node_id, at, load1, load5, ram_free_mb, ram_total_mb, "
                 "disk_free_gb, agents_running, agents_max) VALUES (:id, :at, 0.5, 0.4, 2000, 8000, 50, 1, 2)"),
            {"id": NODE_ID, "at": NOW - timedelta(seconds=5)},
        )
        await conn.execute(
            text("INSERT INTO agent_registry (agent_id, name, role, launch_method, status, node_id) "
                 "VALUES (:aid, 'a', 'coder', 'roy-bash', 'running', :node)"),
            {"aid": uuid.uuid4(), "node": NODE_ID},
        )

    async with transaction(owner_sessionmaker) as session:
        cards = await roy_map.node_cards(session, now=NOW)

    assert len(cards) == 1
    card = cards[0]
    assert card["name"] == "chi1" and card["health"] == "ok"
    assert card["agents_running"] == 1 and card["agents_max"] == 2
    assert card["queue_count"] == 0 and card["cost_24h_usd"] is None
    assert card["metrics_age_seconds"] == 5


async def test_node_cards_without_optional_tables_is_empty_not_broken(owner_sessionmaker):
    async with transaction(owner_sessionmaker) as session:
        assert await roy_map.node_cards(session, now=NOW) == []