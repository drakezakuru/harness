"""a14-audit: единый журнал roy_audit_log и нормализованный agent_registry.node_id."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Uuid

from swarmdeck.core.models.agent_registry import AgentRegistryEntry
from swarmdeck.roy_control import audit


def test_agent_registry_node_id_is_uuid_with_fk_to_roy_nodes():
    column = AgentRegistryEntry.__table__.c.node_id
    assert isinstance(column.type, Uuid)
    assert column.nullable is True
    targets = {fk.target_fullname for fk in column.foreign_keys}
    assert targets == {"roy_nodes.node_id"}


def test_audit_canonical_matches_python_sorted_compact_json():
    at = datetime(2026, 10, 19, 12, 0, 0, 123456, tzinfo=UTC)
    payload = {"b": 1, "a": {"z": None, "я": "тест"}}
    actual = audit._canonical(
        at=at,
        actor_kind="owner",
        actor_id=None,
        action="roy.test",
        target="target",
        payload=payload,
        prev_hash=audit.GENESIS_HASH,
    )
    body = {
        "action": "roy.test",
        "actor_id": None,
        "actor_kind": "owner",
        "at": at.isoformat(),
        "payload": payload,
        "prev_hash": audit.GENESIS_HASH,
        "target": "target",
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert actual == hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def test_migration_artifact_closes_audit_log_and_normalizes_node_id():
    sql = (Path(__file__).resolve().parents[3] / "migrations" / "0070_audit_and_node_id.sql").read_text(
        encoding="utf-8"
    )
    assert "INSERT INTO roy_audit_log" in sql
    assert "ALTER TABLE agent_registry ALTER COLUMN node_id TYPE uuid USING node_id::uuid" in sql
    assert "REFERENCES roy_nodes (node_id)" in sql
    assert "CREATE OR REPLACE VIEW audit_log" in sql
