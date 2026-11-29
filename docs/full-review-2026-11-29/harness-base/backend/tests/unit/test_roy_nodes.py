"""Узлы мастер-роя: валидация, SSH fingerprint, шифрование ключей, установка, экспорт.

Чистые функции и подменённый SSH-runner; БД-часть — отдельные PG-тесты ниже.
"""

from __future__ import annotations

import base64
import hashlib
import subprocess
import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.routes import roy_nodes as roy_nodes_routes
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.db import transaction
from swarmdeck.services import roy_nodes

KEYS = CryptoKeyRing({1: b"k" * 32}, 1)
PRIVATE_KEY = (
    "-----BEGIN OPENSSH PRIVATE KEY-----\n"
    + base64.b64encode(b"test-key-material" * 8).decode()
    + "\n-----END OPENSSH PRIVATE KEY-----\n"
)


def key_line(host="[203.0.113.10]:2222", keytype="ssh-ed25519", material=b"host-key"):
    blob = base64.b64encode(material).decode()
    digest = base64.b64encode(hashlib.sha256(material).digest()).decode().rstrip("=")
    return host, keytype, blob, "SHA256:" + digest


def test_spec_validation_accepts_ip_and_hostname():
    spec = roy_nodes.spec_of(
        {
            "name": "chi1",
            "host": "209.50.57.179",
            "port": "2222",
            "roles": ["swarmdeck", "site"],
            "max_agents": "2",
            "api_base": "http://127.0.0.1:8000/",
            "ssh_fingerprint": "SHA256:" + "a" * 43,
        }
    )
    assert spec.port == 2222 and spec.roles == ("swarmdeck", "site") and spec.max_agents == 2


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "bad name", "host": "1.2.3.4"},
        {"name": "n", "host": "-oProxyCommand=x"},
        {"name": "n", "host": "1.2.3.4", "roles": []},
        {"name": "n", "host": "1.2.3.4", "roles": ["a", "a"]},
        {"name": "n", "host": "1.2.3.4", "port": 0},
        {"name": "n", "host": "1.2.3.4", "api_base": "http://example.com"},
        {"name": "n", "host": "1.2.3.4", "max_agents": 100},
    ],
)
def test_spec_validation_rejects_bad_values(payload):
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.spec_of(payload)


def test_fingerprint_parsing_and_decision():
    host, keytype, blob, fingerprint = key_line()
    line = f"{host} {keytype} {blob}"
    parsed = roy_nodes.parse_keyscan(line)
    assert parsed == {keytype: fingerprint}
    assert roy_nodes.fingerprint_from_key_line(line) == fingerprint
    assert roy_nodes.host_key_decision(fingerprint, parsed) == "match"
    assert roy_nodes.host_key_decision(fingerprint, {"ssh-rsa": "SHA256:" + "b" * 43}) == roy_nodes.FINGERPRINT_MISMATCH
    assert roy_nodes.host_key_decision(None, parsed) == "unconfirmed"
    assert roy_nodes.normalize_fingerprint(fingerprint + "=") == fingerprint
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.normalize_fingerprint("md5:aa")


def test_probe_and_install_pin_host_key_and_never_leak_key(tmp_path):
    host, keytype, blob, fingerprint = key_line("[203.0.113.10]:22")
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[0] == "ssh-keyscan":
            return subprocess.CompletedProcess(argv, 0, f"{host} {keytype} {blob}\n", "")
        return subprocess.CompletedProcess(argv, 0, "ok token=" + str(kwargs.get("input", ""))[:8], "")

    target = roy_nodes.SshTarget("203.0.113.10", 22, "root")
    probe = roy_nodes.probe_host_key(target, runner=runner)
    assert probe["fingerprints"][keytype] == fingerprint
    config = roy_nodes.InstallConfig(node_name="chi1", node_id=str(uuid.uuid4()))
    result = roy_nodes.run_install(target, PRIVATE_KEY.encode(), fingerprint, "secret-token", config, runner=runner)
    assert result.ok and result.code == "installed"
    ssh_calls = [argv for argv, _kwargs in calls if argv[0] == "ssh"]
    assert ssh_calls and "StrictHostKeyChecking=yes" in ssh_calls[0]
    script = calls[-1][1]["input"]
    assert "ENCRYPTED" not in script and PRIVATE_KEY not in script
    assert "secret-token" in script
    assert "secret-token" not in result.stdout and "secret-token" not in result.stderr


def test_install_refuses_mismatch_without_confirmation():
    material = b"host-key"
    blob = base64.b64encode(material).decode()
    host = "[203.0.113.10]:22"
    calls = []

    def runner(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "ssh-keyscan":
            return subprocess.CompletedProcess(argv, 0, f"{host} ssh-ed25519 {blob}\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    target = roy_nodes.SshTarget("203.0.113.10")
    result = roy_nodes.run_install(
        target,
        PRIVATE_KEY.encode(),
        "SHA256:" + "c" * 43,
        "token",
        roy_nodes.InstallConfig(node_name="chi1", node_id=str(uuid.uuid4())),
        runner=runner,
    )
    assert not result.ok and result.code == roy_nodes.FINGERPRINT_MISMATCH
    assert not any(argv[0] == "ssh" for argv in calls)


def test_install_requires_fingerprint():
    blob = base64.b64encode(b"host-key").decode()

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, f"h ssh-ed25519 {blob}\n", "")

    result = roy_nodes.run_install(
        roy_nodes.SshTarget("203.0.113.10"),
        PRIVATE_KEY.encode(),
        None,
        "token",
        roy_nodes.InstallConfig(node_name="chi1", node_id=str(uuid.uuid4())),
        runner=runner,
    )
    assert not result.ok and result.code == roy_nodes.FINGERPRINT_REQUIRED


def test_install_script_is_self_contained_and_masks_secrets():
    script = roy_nodes.install_script(
        "tok",
        roy_nodes.InstallConfig(node_name="chi1", node_id="n1", zones=("swarmdeck",), max_agents=2),
    )
    assert "systemctl enable swarmdeck-roy-worker" in script
    assert "chmod 600 /etc/swarmdeck/secrets/roy-node.token" in script
    assert "MemoryMax" not in script
    assert PRIVATE_KEY not in script
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.install_script("bad\ntoken", roy_nodes.InstallConfig(node_name="chi1", node_id="n1"))


def test_private_key_validation_rejects_non_pem():
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.validate_private_key("not a key")
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.validate_private_key("-----BEGIN ENCRYPTED PRIVATE KEY-----\n" + "x" * 200)
    assert roy_nodes.validate_private_key(SecretValue(PRIVATE_KEY)) == PRIVATE_KEY.encode()


def test_node_key_encryption_roundtrip_and_view_hides_secret():
    node_id = uuid.uuid4()
    encrypted = roy_nodes.encrypt_node_secret(PRIVATE_KEY.encode(), node_id=node_id, keys=KEYS, secret_version=1)
    decrypted = roy_nodes.decrypt_node_secret(
        encrypted.ciphertext,
        encrypted.nonce,
        encrypted.key_version,
        encrypted.crypto_version,
        node_id=node_id,
        keys=KEYS,
        secret_version=1,
    )
    assert decrypted == PRIVATE_KEY.encode()
    view = roy_nodes.node_view(
        {
            "node_id": node_id,
            "name": "chi1",
            "host": "203.0.113.10",
            "api_base": "http://127.0.0.1:8000",
            "roles": ["swarmdeck"],
            "max_agents": 2,
            "enabled": True,
            "ssh_key_ciphertext": encrypted.ciphertext,
            "ssh_key_mask": "••••",
            "node_token_ciphertext": b"x",
            "approval_state": "active",
        }
    )
    assert view["has_key"] and view["has_token"] and view["key_mask"] == "••••"
    assert "ciphertext" not in view and "nonce" not in view and PRIVATE_KEY not in str(view)


def test_export_has_no_secrets_and_import_rejects_duplicates():
    nodes = [
        {
            "name": "chi1",
            "host": "203.0.113.10",
            "api_base": "http://127.0.0.1:8000",
            "roles": ["swarmdeck"],
            "max_agents": 2,
            "enabled": True,
            "ssh_port": 22,
            "ssh_user": "root",
            "fingerprint": "SHA256:" + "a" * 43,
            "ssh_key_ciphertext": b"secret",
            "node_token_ciphertext": b"token",
        }
    ]
    exported = roy_nodes.export_nodes(nodes)
    assert "secret" not in str(exported) and "token" not in str(exported)
    specs = roy_nodes.parse_import(exported)
    assert specs[0].name == "chi1" and specs[0].fingerprint == "SHA256:" + "a" * 43
    with pytest.raises(roy_nodes.NodeError):
        roy_nodes.parse_import({"items": exported["items"] * 2})


def test_aws_warning_is_not_a_blocker():
    assert roy_nodes.aws_warning("3.141.146.56", "prod") is not None
    assert roy_nodes.aws_warning("ec2-1-2-3-4.compute.amazonaws.com") is not None
    assert roy_nodes.aws_warning("209.50.57.179", "chi1") is None


DDL = """
CREATE TABLE IF NOT EXISTS roy_nodes (
    node_id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE,
    host text NOT NULL,
    api_base text NOT NULL,
    roles text[] NOT NULL DEFAULT '{}',
    max_agents integer NOT NULL DEFAULT 0,
    enabled boolean NOT NULL DEFAULT false,
    ssh_port integer NOT NULL DEFAULT 22,
    ssh_user text NOT NULL DEFAULT 'root',
    ssh_key_ciphertext bytea,
    ssh_key_nonce bytea,
    ssh_key_version integer,
    ssh_key_crypto_version text,
    ssh_key_mask text NOT NULL DEFAULT '',
    ssh_fingerprint text,
    node_token_ciphertext bytea,
    node_token_nonce bytea,
    node_token_version integer,
    node_token_crypto_version text,
    approval_state text NOT NULL DEFAULT 'active',
    added_by uuid,
    approved_by uuid,
    approved_at timestamptz,
    owner_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
)
"""


NODE_COLUMNS = (
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_port integer NOT NULL DEFAULT 22",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_user text NOT NULL DEFAULT 'root'",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_key_ciphertext bytea",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_key_nonce bytea",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_key_version integer",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_key_crypto_version text",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_key_mask text NOT NULL DEFAULT ''",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS ssh_fingerprint text",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS node_token_ciphertext bytea",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS node_token_nonce bytea",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS node_token_version integer",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS node_token_crypto_version text",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS approval_state text NOT NULL DEFAULT 'active'",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS added_by uuid",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS approved_by uuid",
    "ALTER TABLE roy_nodes ADD COLUMN IF NOT EXISTS approved_at timestamptz",
    "ALTER TABLE roy_nodes DROP CONSTRAINT IF EXISTS ck_roy_nodes_max_agents",
    "ALTER TABLE roy_nodes ADD CONSTRAINT ck_roy_nodes_max_agents CHECK (max_agents >= 0)",
)


@pytest.fixture
async def nodes_ready(owner_engine):
    async with owner_engine.begin() as conn:
        await conn.execute(text(DDL))
        for statement in NODE_COLUMNS:
            await conn.execute(text(statement))
        await conn.execute(text("GRANT SELECT, INSERT, UPDATE, DELETE ON roy_nodes TO swarmdeck_runtime"))


@pytest.mark.pg
async def test_node_lifecycle_operator_pending_owner_approves(nodes_ready, sessionmaker):
    owner = uuid.UUID(int=7)
    operator = uuid.UUID(int=8)
    payload = {
        "name": "chi1",
        "host": "203.0.113.10",
        "api_base": "http://127.0.0.1:8000",
        "roles": ["swarmdeck"],
        "max_agents": 2,
        "ssh_private_key": PRIVATE_KEY,
        "ssh_fingerprint": "SHA256:" + "a" * 43,
    }
    async with transaction(sessionmaker) as session:
        node = await roy_nodes.create_node(
            session,
            payload,
            actor_id=operator,
            actor_role=roy_nodes.OPERATOR,
            keys=KEYS,
            owner_id=owner,
        )
    assert node["approval_state"] == roy_nodes.APPROVAL_PENDING and not node["enabled"]
    assert node["has_key"] and "PRIVATE" not in str(node)
    async with transaction(sessionmaker) as session:
        with pytest.raises(roy_nodes.NodeError):
            await roy_nodes.create_node(
                session,
                payload,
                actor_id=operator,
                actor_role=roy_nodes.OPERATOR,
                keys=KEYS,
                owner_id=owner,
            )

    async with transaction(sessionmaker) as session:
        with pytest.raises(roy_nodes.NodeError):
            await roy_nodes.node_secrets(session, node["node_id"], keys=KEYS)

    async with transaction(sessionmaker) as session:
        approved = await roy_nodes.approve_node(session, node["node_id"], owner_id=owner)
    assert approved["approval_state"] == roy_nodes.APPROVAL_ACTIVE and approved["enabled"]

    new_key = PRIVATE_KEY.replace("test-key-material", "rotated-key-material")
    async with transaction(sessionmaker) as session:
        rotated = await roy_nodes.set_node_key(
            session,
            node["node_id"],
            {"ssh_private_key": new_key, "ssh_fingerprint": "SHA256:" + "d" * 43},
            keys=KEYS,
            actor_id=operator,
            actor_role=roy_nodes.OPERATOR,
        )
        assert rotated["key_mask"] == "••••" and "PRIVATE" not in str(rotated)
    async with transaction(sessionmaker) as session:
        key, token = await roy_nodes.node_secrets(session, node["node_id"], keys=KEYS)
        assert key == new_key.encode() and len(token) == 64
        listed = await roy_nodes.list_nodes(session)
        assert listed[0]["name"] == "chi1" and "ciphertext" not in listed[0]

    async with transaction(sessionmaker) as session:
        imported = await roy_nodes.import_nodes(
            session, {"items": [{"name": "lon1", "host": "198.51.100.5", "roles": ["site"]}]}, owner_id=owner
        )
    assert imported["imported"] == ["lon1"]
    async with transaction(sessionmaker) as session:
        again = await roy_nodes.import_nodes(
            session, {"items": [{"name": "lon1", "host": "198.51.100.5", "roles": ["site"]}]}, owner_id=owner
        )
    assert again["skipped"] == ["lon1"]

    async with transaction(sessionmaker) as session:
        deleted = await roy_nodes.delete_node(
            session, node["node_id"], actor_id=operator, actor_role=roy_nodes.OPERATOR
        )
    assert deleted["node_id"] == node["node_id"]

@pytest.mark.pg
async def test_api_adds_node_and_never_returns_private_key(nodes_ready, sessionmaker):
    owner = uuid.UUID(int=77)
    app = create_app(
        sessionmaker,
        FixedOwnerAuthenticator(owner),
        credential_keys=KEYS,
        credential_hmac_key=b"h" * 32,
    )
    app.include_router(roy_nodes_routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/roy/nodes",
            json={
                "name": "chi1",
                "host": "203.0.113.10",
                "roles": ["swarmdeck"],
                "ssh_private_key": PRIVATE_KEY,
                "ssh_fingerprint": "SHA256:" + "a" * 43,
            },
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["node"]["approval_state"] == roy_nodes.APPROVAL_ACTIVE
        assert "PRIVATE KEY" not in response.text and body["node"]["key_mask"] == "••••"
        listed = await client.get("/api/roy/nodes")
        assert listed.status_code == 200 and listed.json()["items"][0]["name"] == "chi1"
        exported = await client.get("/api/roy/nodes/export")
        assert exported.status_code == 200 and "ciphertext" not in exported.text
        approved = await client.post(f"/api/roy/nodes/{body['node']['node_id']}/approve")
        assert approved.status_code == 422


def test_known_hosts_pins_only_the_expected_fingerprint():
    host_a, type_a, blob_a, fp_a = key_line(material=b"key-a")
    host_b, type_b, blob_b, fp_b = key_line(material=b"key-b")
    lines = [f"{host_a} {type_a} {blob_a}", f"{host_b} {type_b} {blob_b}"]
    assert roy_nodes.lines_for_fingerprint(lines, fp_a) == [lines[0]]
    assert roy_nodes.lines_for_fingerprint(lines, fp_b) == [lines[1]]
    assert roy_nodes.lines_for_fingerprint(lines, "SHA256:" + "z" * 43) == []
