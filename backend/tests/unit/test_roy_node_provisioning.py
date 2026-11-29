"""a14-servers: probe ресурсов, автоустановка и запись `roy_node_metrics`."""

from __future__ import annotations

import base64
import hashlib
import subprocess
import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.roy_control import nodes as core_nodes
from swarmdeck.services import roy_node_provisioning as provisioning

KEYS = CryptoKeyRing({1: b"k" * 32}, 1)
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    + base64.b64encode(b"test-key-material" * 8).decode()
    + "\n-----END OPENSSH PRIVATE KEY-----\n"
)
HOST = "203.0.113.50"
RESOURCE_LINE = "ROY_RESOURCES 4 0.10 0.20 8388608 4194304 104857600 52428800\n"


def fingerprint(material: bytes = b"host-key") -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(material).digest()).decode().rstrip("=")


def keyscan_line(material: bytes = b"host-key") -> str:
    blob = base64.b64encode(material).decode()
    return f"[{HOST}]:22 ssh-ed25519 {blob}\n"


def fake_runner(calls: list | None = None, *, resources: str = RESOURCE_LINE):
    def runner(argv, **kwargs):
        if calls is not None:
            calls.append((argv, kwargs))
        if argv[0] == "ssh-keyscan":
            return subprocess.CompletedProcess(argv, 0, keyscan_line(), "")
        script = str(kwargs.get("input", ""))
        if provisioning.RESOURCE_MARKER in script:
            return subprocess.CompletedProcess(argv, 0, resources, "")
        return subprocess.CompletedProcess(argv, 0, "installed", "")

    return runner


def test_parse_resource_line_converts_units():
    snapshot = provisioning.parse_resource_line(RESOURCE_LINE)
    assert snapshot.cpu_count == 4
    assert snapshot.load1 == pytest.approx(0.1)
    assert snapshot.ram_total_mb == 8192
    assert snapshot.ram_free_mb == 4096
    assert snapshot.disk_total_gb == 100.0
    assert snapshot.disk_free_gb == 50.0


@pytest.mark.parametrize("output", ["", "нет метрик", "ROY_RESOURCES 1 2 3", "ROY_RESOURCES 0 0 0 0 0 0 0"])
def test_parse_resource_line_rejects_incomplete_or_zero(output):
    with pytest.raises(provisioning.ProvisionError):
        provisioning.parse_resource_line(output)


def test_resource_verdict_flags_thresholds():
    snapshot = provisioning.parse_resource_line(RESOURCE_LINE)
    ok = provisioning.resource_verdict(snapshot, min_ram_free_mb=1024, min_disk_free_gb=10, max_load1=1)
    assert ok["ok"] is True and all(ok["checks"].values())
    bad = provisioning.resource_verdict(snapshot, min_ram_free_mb=8192, min_disk_free_gb=200, max_load1=0)
    assert bad["ok"] is False and bad["checks"]["ram"] is False
    assert bad["checks"]["disk"] is False and bad["checks"]["load"] is False


def test_probe_resources_pins_fingerprint_and_does_not_leak_key():
    calls: list = []
    target = provisioning.roy_nodes.SshTarget(HOST, 22, "root")
    result = provisioning.probe_resources(
        target, PRIVATE_KEY, fingerprint(), runner=fake_runner(calls)
    )
    assert result["ok"] is True
    assert result["resources"]["ram_total_mb"] == 8192
    assert result["fingerprint"] == fingerprint()
    ssh_calls = [argv for argv, _kwargs in calls if argv[0] == "ssh"]
    assert ssh_calls and "StrictHostKeyChecking=yes" in ssh_calls[0]
    assert PRIVATE_KEY not in str(result)
    assert "BEGIN OPENSSH PRIVATE KEY" not in str(result)


def test_probe_resources_requires_known_fingerprint():
    target = provisioning.roy_nodes.SshTarget(HOST, 22, "root")
    result = provisioning.probe_resources(target, PRIVATE_KEY, None, runner=fake_runner())
    assert result["ok"] is False and result["code"] == provisioning.roy_nodes.FINGERPRINT_REQUIRED


def test_probe_resources_refuses_mismatch_without_confirmation():
    target = provisioning.roy_nodes.SshTarget(HOST, 22, "root")
    result = provisioning.probe_resources(
        target, PRIVATE_KEY, "SHA256:" + "z" * 43, runner=fake_runner()
    )
    assert result["ok"] is False and result["code"] == provisioning.roy_nodes.FINGERPRINT_REQUIRED


@pytest.mark.pg
async def test_install_and_measure_records_cpu_ram_disk(owner_engine, sessionmaker):
    node_id = uuid.uuid4()
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("ALTER TABLE roy_node_metrics ADD COLUMN IF NOT EXISTS cpu_count integer NOT NULL DEFAULT 0")
        )
        await conn.execute(
            text(
                "INSERT INTO roy_nodes (node_id, name, host, api_base, roles, max_agents, enabled,"
                " token_hash, approval_state, ssh_port, ssh_user, ssh_fingerprint)"
                " VALUES (:node_id, 'chi1', :host, 'http://127.0.0.1:8000',"
                " ARRAY['swarmdeck'], 3, true, 'hash', 'active', 22, 'root', :fingerprint)"
            ),
            {"node_id": node_id, "host": HOST, "fingerprint": fingerprint()},
        )
    async with sessionmaker() as session:
        async with session.begin():
            metrics = await provisioning.record_node_metrics(
                session,
                node_id=node_id,
                snapshot=provisioning.parse_resource_line(RESOURCE_LINE),
                agents_running=1,
                agents_max=3,
                owner_id=uuid.uuid4(),
            )
    assert metrics["ram_total_mb"] == 8192 and metrics["disk_free_gb"] == 50.0
    async with owner_engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT cpu_count, load1, ram_free_mb, ram_total_mb, disk_free_gb, agents_running, agents_max"
                    " FROM roy_node_metrics WHERE node_id = :node_id"
                ),
                {"node_id": node_id},
            )
        ).mappings().one()
    assert row["cpu_count"] == 4
    assert row["load1"] == pytest.approx(0.1)
    assert row["ram_free_mb"] == 4096 and row["ram_total_mb"] == 8192
    assert row["disk_free_gb"] == 50.0
    assert row["agents_running"] == 1 and row["agents_max"] == 3


@pytest.mark.pg
async def test_provision_node_runs_install_and_writes_metrics(owner_engine, sessionmaker):
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("ALTER TABLE roy_node_metrics ADD COLUMN IF NOT EXISTS cpu_count integer NOT NULL DEFAULT 0")
        )
    owner = uuid.uuid4()
    payload = {
        "name": "chi1",
        "host": HOST,
        "port": 22,
        "ssh_user": "root",
        "api_base": "http://127.0.0.1:8000",
        "roles": ["swarmdeck"],
        "max_agents": 3,
        "ssh_private_key": PRIVATE_KEY,
        "ssh_fingerprint": fingerprint(),
    }
    async with sessionmaker() as session:
        async with session.begin():
            result = await provisioning.provision_node(
                session,
                payload,
                actor_id=owner,
                keys=KEYS,
                owner_id=owner,
                auto_install=True,
                runner=fake_runner(),
            )
    assert result["ok"] is True, result
    assert result["install"]["ok"] is True
    assert result["resources"]["disk_total_gb"] == 100.0
    assert result["metrics"]["ram_total_mb"] == 8192
    assert result["verdict"]["ok"] is True
    assert len(result["node_token"]) == 64
    assert "PRIVATE KEY" not in str(result)

    async with sessionmaker() as session:
        async with session.begin():
            node = await core_nodes.authenticate(session, result["node_token"])
    assert node.node_id == uuid.UUID(result["node"]["node_id"])
    assert node.roles == ("swarmdeck",)

    async with owner_engine.connect() as conn:
        count = await conn.scalar(
            text("SELECT count(*) FROM roy_node_metrics WHERE node_id = :node_id"),
            {"node_id": uuid.UUID(result["node"]["node_id"])},
        )
    assert count == 1