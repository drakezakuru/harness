"""Узлы мастер-роя: добавление по SSH из панели, шифрование ключей, подтверждение owner.

Волна 2 (`docs/планы/МАСТЕР-РОЙ/06-ПЛАН-ПОСЛЕ-ОТВЕТОВ-v2.md`): узел добавляется из панели
по SSH root; приватный ключ и node-token шифруются мастер-ключом из файла 600 и лежат в
`roy_nodes` только шифротекстом; в API и логах — маска. Operator может добавлять узлы,
но узел активируется только после подтверждения owner (решение 56). Fingerprint SSH
обязателен; при несовпадении — предупреждение и ручное подтверждение (86, 102).
AWS — предупреждение, не блокировка (41).

Модуль не создаёт таблицы (миграция — в отчёте): он читает/пишет `roy_nodes`, а SSH-часть
(probe/install/export) проверяется без БД.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from swarmdeck.core.crypto import (
    CryptoError,
    CryptoKeyRing,
    EncryptedSecret,
    SecretValue,
    decrypt_secret,
    encrypt_secret,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER = "owner"
OPERATOR = "operator"
ROLES = (OWNER, OPERATOR)
APPROVAL_ACTIVE = "active"
APPROVAL_PENDING = "pending_owner"
APPROVAL_IMPORTED = "imported_no_key"
FINGERPRINT_REQUIRED = "fingerprint_required"
FINGERPRINT_MISMATCH = "fingerprint_mismatch"
AWS_HOSTS = ("3.141.146.56",)
DEFAULT_REPO = "/srv/swarmdeck/app"
DEFAULT_PYTHON = "/srv/swarmdeck/app/backend/.venv/bin/python"
_BODY_LIMIT = 64 * 1024
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.:-]{0,251})$")
_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_ZONE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_FP = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")
_SSH_KEY_START = "-----BEGIN "
_SSH_KEY_END = " PRIVATE KEY-----"


class NodeError(Exception):
    """Ошибка узла: валидация, SSH или шифрование; сообщение не содержит секретов."""


@dataclass(frozen=True)
class NodeSpec:
    name: str
    host: str
    port: int = 22
    ssh_user: str = "root"
    api_base: str = "http://127.0.0.1:8000"
    roles: tuple[str, ...] = ("swarmdeck",)
    max_agents: int = 0
    fingerprint: str | None = None


@dataclass(frozen=True)
class SshTarget:
    host: str
    port: int = 22
    user: str = "root"

    @property
    def address(self) -> str:
        return f"{self.user}@{self.host}"


@dataclass(frozen=True)
class InstallConfig:
    api_base: str = "http://127.0.0.1:8000"
    repo: str = DEFAULT_REPO
    python: str = DEFAULT_PYTHON
    service_user: str = "swarmdeck"
    node_name: str = ""
    node_id: str = ""
    zones: tuple[str, ...] = ("swarmdeck",)
    model: str = "ds/kimi-k3"
    max_agents: int = 0


def _text(value: Any, *, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise NodeError(f"{name}: нужна строка")
    value = value.strip()
    if not value or len(value) > limit or not all(ch.isprintable() for ch in value):
        raise NodeError(f"{name}: пусто или недопустимые символы")
    return value


def validate_name(value: Any) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value.strip()):
        raise NodeError("name: латиница/цифры, _ и -, до 64")
    return value.strip()


def validate_host(value: Any) -> str:
    if not isinstance(value, str):
        raise NodeError("host: нужна строка")
    host = value.strip()
    if not _HOST.fullmatch(host) or host.startswith("-") or ".." in host:
        raise NodeError("host: недопустимый адрес")
    return host


def validate_port(value: Any) -> int:
    if isinstance(value, bool):
        raise NodeError("port: 1..65535")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise NodeError("port: 1..65535") from None
    if not 1 <= port <= 65535:
        raise NodeError("port: 1..65535")
    return port


def validate_user(value: Any) -> str:
    if not isinstance(value, str) or not _USER.fullmatch(value.strip()):
        raise NodeError("ssh_user: латиница/цифры, _ и -, до 32")
    return value.strip()


def validate_roles(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",") if part.strip()]
    if not isinstance(value, (list, tuple)) or not value:
        raise NodeError("roles: нужен непустой список зон")
    roles = tuple(str(item).strip() for item in value)
    if len(set(roles)) != len(roles) or any(not _ZONE.fullmatch(role) for role in roles):
        raise NodeError("roles: зоны через запятую, латиница/цифры, без повторов")
    return roles


def validate_max_agents(value: Any) -> int:
    if isinstance(value, bool):
        raise NodeError("max_agents: 0..64 (0 — авто)")
    try:
        maximum = int(value)
    except (TypeError, ValueError):
        raise NodeError("max_agents: 0..64 (0 — авто)") from None
    if not 0 <= maximum <= 64:
        raise NodeError("max_agents: 0..64 (0 — авто)")
    return maximum


def validate_api_base(value: Any) -> str:
    if not isinstance(value, str):
        raise NodeError("api_base: нужен http(s)")
    base = value.strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise NodeError("api_base: нужен http(s)")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise NodeError("api_base: http только через loopback-туннель; наружу — https")
    return base


def normalize_fingerprint(value: Any) -> str:
    if not isinstance(value, str):
        raise NodeError("fingerprint: нужен SHA256:…")
    raw = value.strip()
    if raw.startswith("SHA256:"):
        raw = raw[7:]
    raw = raw.rstrip("=")
    if not re.fullmatch(r"[A-Za-z0-9+/]{43}", raw):
        raise NodeError("fingerprint: нужен SHA256:…")
    return "SHA256:" + raw


def validate_private_key(value: Any) -> bytes:
    if isinstance(value, SecretValue):
        raw = value.reveal_bytes()
    elif isinstance(value, str):
        raw = value.encode("utf-8")
    elif isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
    else:
        raise NodeError("ssh_private_key: нужен PEM-ключ")
    if not 100 <= len(raw) <= 16 * 1024:
        raise NodeError("ssh_private_key: размер ключа недопустим")
    body = raw.decode("utf-8", errors="replace")
    if not body.startswith(_SSH_KEY_START) or _SSH_KEY_END not in body or "\x00" in body:
        raise NodeError("ssh_private_key: нужен PEM-ключ")
    if "ENCRYPTED" in body.splitlines()[0]:
        raise NodeError("ssh_private_key: ключ с паролем не поддерживается")
    return raw


def key_mask(raw: bytes) -> str:
    return "••••" if raw else ""


def aws_warning(host: str, name: str = "") -> str | None:
    lowered = f"{host} {name}".lower()
    if host in AWS_HOSTS or "aws" in lowered or "amazonaws" in lowered or "ec2" in lowered:
        return "aws_suspected: AWS не подключаем к рою; это предупреждение, не блокировка"
    return None


def target_of(spec: NodeSpec | Mapping[str, Any]) -> SshTarget:
    if isinstance(spec, NodeSpec):
        return SshTarget(spec.host, spec.port, spec.ssh_user)
    return SshTarget(
        validate_host(spec.get("host")),
        validate_port(spec.get("port", 22)),
        validate_user(spec.get("ssh_user", "root")),
    )


def fingerprint_from_key_line(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    fields = stripped.split()
    if len(fields) < 3:
        return None
    try:
        blob = base64.b64decode(fields[2], validate=True)
    except (ValueError, TypeError):
        return None
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return "SHA256:" + digest


def parse_keyscan(output: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in str(output).splitlines():
        fingerprint = fingerprint_from_key_line(line)
        if fingerprint is None:
            continue
        fields = line.split()
        result[fields[1]] = fingerprint
    return result


def host_key_decision(expected: str | None, observed: Mapping[str, str] | Sequence[str]) -> str:
    values = set(observed.values()) if isinstance(observed, Mapping) else set(observed)
    if expected is None:
        return "unconfirmed"
    try:
        wanted = normalize_fingerprint(expected)
    except NodeError:
        return FINGERPRINT_MISMATCH
    return "match" if wanted in values else FINGERPRINT_MISMATCH


def known_hosts_lines(output: str) -> list[str]:
    return [
        line.strip()
        for line in str(output).splitlines()
        if line.strip() and not line.strip().startswith("#") and fingerprint_from_key_line(line)
    ]


def lines_for_fingerprint(lines: Sequence[str], fingerprint: str) -> list[str]:
    wanted = normalize_fingerprint(fingerprint)
    return [line for line in lines if fingerprint_from_key_line(line) == wanted]


def ssh_argv(
    target: SshTarget,
    key_path: str | Path,
    known_hosts_path: str | Path,
    *,
    connect_timeout: int = 10,
) -> list[str]:
    return [
        "ssh",
        "-p",
        str(target.port),
        "-i",
        str(key_path),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts_path}",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        target.address,
    ]


def probe_host_key(
    target: SshTarget,
    *,
    timeout_sec: float = 20.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    command = ["ssh-keyscan", "-T", str(int(timeout_sec)), "-p", str(target.port), target.host]
    try:
        completed = runner(command, capture_output=True, text=True, timeout=timeout_sec + 5, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NodeError("ssh-keyscan недоступен или узел не ответил") from exc
    if completed.returncode != 0 and not completed.stdout.strip():
        raise NodeError("ssh-keyscan не получил ключей узла")
    fingerprints = parse_keyscan(completed.stdout)
    if not fingerprints:
        raise NodeError("ssh-keyscan вернул пустой набор ключей")
    return {
        "host": target.host,
        "port": target.port,
        "fingerprints": fingerprints,
        "known_hosts": known_hosts_lines(completed.stdout),
    }


def shell_export(name: str, value: str) -> str:
    return f"{name}={shlex.quote(value)}"


def install_script(token: str, config: InstallConfig) -> str:
    if not token or len(token) > 512 or any(ch in token for ch in "\r\n\x00"):
        raise NodeError("node-token: недопустимое значение")
    zones = ",".join(validate_roles(config.zones))
    for path in (config.repo, config.python):
        if not path.startswith("/"):
            raise NodeError("repo/python: нужны абсолютные пути")
    env = "\n".join(
        [
            shell_export("SWARMDECK_ROY_API_BASE", validate_api_base(config.api_base)),
            shell_export("SWARMDECK_ROY_NODE_NAME", validate_name(config.node_name)),
            shell_export("SWARMDECK_ROY_NODE_ID", str(config.node_id)),
            shell_export("SWARMDECK_ROY_NODE_TOKEN_FILE", "/etc/swarmdeck/secrets/roy-node.token"),
            shell_export("SWARMDECK_ROY_ZONES", zones),
            shell_export("SWARMDECK_ROY_MODEL", config.model),
            shell_export("SWARMDECK_ROY_MAX_AGENTS", str(config.max_agents)),
            shell_export("PYTHONPATH", f"{config.repo}/backend"),
        ]
    )
    worker = "\n".join(
        [
            "#!/bin/bash",
            "set -euo pipefail",
            'source /etc/swarmdeck/secrets/roy-worker.env',
            f'exec {shlex.quote(config.python)} -m swarmdeck.services.roy_worker',
        ]
    )
    unit = "\n".join(
        [
            "[Unit]",
            "Description=swarmdeck roy worker",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            "User=swarmdeck",
            "Group=swarmdeck",
            "WorkingDirectory=/srv/work",
            "EnvironmentFile=/etc/swarmdeck/secrets/roy-worker.env",
            "ExecStart=/usr/local/bin/roy-worker",
            "Restart=always",
            "RestartSec=10",
            "KillMode=control-group",
            "TimeoutStopSec=100",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=no",
            "ReadWritePaths=/srv/work",
            "",
            "[Install]",
            "WantedBy=multi-user.target",
            "",
        ]
    )
    return "\n".join(
        [
            "set -euo pipefail",
            "umask 077",
            'if ! command -v roy >/dev/null 2>&1; then echo "roy launcher not found" >&2; exit 3; fi',
            f'test -x {shlex.quote(config.python)} || {{ echo "worker python not found" >&2; exit 4; }}',
            "install -d -m 0750 /etc/swarmdeck/secrets",
            "install -d -m 0750 /srv/work",
            f"printf '%s' {shlex.quote(token)} > /etc/swarmdeck/secrets/roy-node.token",
            "chmod 600 /etc/swarmdeck/secrets/roy-node.token",
            "cat > /etc/swarmdeck/secrets/roy-worker.env <<'ENV'",
            env,
            "ENV",
            "chmod 600 /etc/swarmdeck/secrets/roy-worker.env",
            "cat > /usr/local/bin/roy-worker <<'WORKER'",
            worker,
            "WORKER",
            "chmod 755 /usr/local/bin/roy-worker",
            "cat > /etc/systemd/system/swarmdeck-roy-worker.service <<'UNIT'",
            unit,
            "UNIT",
            "if id -u swarmdeck >/dev/null 2>&1; then chown swarmdeck:swarmdeck /etc/swarmdeck/secrets/roy-node.token /etc/swarmdeck/secrets/roy-worker.env; fi",
            "systemctl daemon-reload",
            "systemctl enable swarmdeck-roy-worker.service",
            "systemctl restart swarmdeck-roy-worker.service",
            "systemctl is-active --quiet swarmdeck-roy-worker.service",
            "",
        ]
    )


@dataclass
class InstallResult:
    ok: bool
    code: str
    fingerprint: str | None = None
    fingerprints: Mapping[str, str] | None = None
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "fingerprint": self.fingerprint,
            "fingerprints": dict(self.fingerprints or {}),
            "returncode": self.returncode,
            "stdout_tail": self.stdout[-2000:],
            "stderr_tail": self.stderr[-2000:],
        }


def _redact(value: str, secrets: Sequence[str]) -> str:
    result = str(value)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return result


def run_install(
    target: SshTarget,
    private_key: bytes,
    expected_fingerprint: str | None,
    token: str,
    config: InstallConfig,
    *,
    confirm_fingerprint: bool = False,
    timeout_sec: float = 180.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> InstallResult:
    key_bytes = validate_private_key(private_key)
    probe = probe_host_key(target, runner=runner)
    observed: Mapping[str, str] = probe["fingerprints"]
    decision = host_key_decision(expected_fingerprint, observed)
    if decision == "unconfirmed":
        return InstallResult(False, FINGERPRINT_REQUIRED, fingerprints=observed)
    if decision == FINGERPRINT_MISMATCH and not confirm_fingerprint:
        return InstallResult(False, FINGERPRINT_MISMATCH, fingerprints=observed)
    pinned = normalize_fingerprint(expected_fingerprint) if expected_fingerprint else None
    if decision == FINGERPRINT_MISMATCH and confirm_fingerprint:
        pinned = sorted(observed.values())[0] if observed else None
    lines = probe.get("known_hosts") or []
    if pinned is None:
        return InstallResult(False, FINGERPRINT_REQUIRED, fingerprints=observed)
    lines = lines_for_fingerprint(lines, pinned)
    if not lines:
        return InstallResult(False, FINGERPRINT_REQUIRED, fingerprints=observed)
    temporary = tempfile.mkdtemp(prefix="roy-node-")
    try:
        key_path = Path(temporary, "id_ed25519")
        known_path = Path(temporary, "known_hosts")
        key_path.write_bytes(key_bytes)
        os.chmod(key_path, 0o600)
        known_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(known_path, 0o600)
        script = install_script(token, config)
        argv = ssh_argv(target, key_path, known_path)
        try:
            completed = runner(
                argv,
                input=script,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return InstallResult(False, "ssh_failed", fingerprint=pinned, fingerprints=observed)
        stdout = _redact(completed.stdout or "", (token, key_bytes.decode("utf-8", "replace")))
        stderr = _redact(completed.stderr or "", (token, key_bytes.decode("utf-8", "replace")))
        return InstallResult(
            ok=completed.returncode == 0,
            code="installed" if completed.returncode == 0 else "install_failed",
            fingerprint=pinned,
            fingerprints=observed,
            returncode=completed.returncode,
            stdout=stdout,
            stderr=stderr,
        )
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def encrypt_node_secret(
    raw: bytes,
    *,
    node_id: uuid.UUID | str,
    keys: CryptoKeyRing,
    secret_version: int,
) -> EncryptedSecret:
    return encrypt_secret(
        SecretValue(raw),
        node_id,
        "owner",
        secret_version,
        key=keys.key_for(keys.current_version),
        key_version=keys.current_version,
    )


def decrypt_node_secret(
    ciphertext: bytes | None,
    nonce: bytes | None,
    key_version: int | None,
    crypto_version: str | None,
    *,
    node_id: uuid.UUID | str,
    keys: CryptoKeyRing,
    secret_version: int,
) -> bytes:
    if ciphertext is None or nonce is None or key_version is None or crypto_version is None:
        raise NodeError("секрет узла не задан")
    encrypted = EncryptedSecret(
        ciphertext=bytes(ciphertext),
        nonce=bytes(nonce),
        key_version=int(key_version),
        crypto_version=str(crypto_version),
    )
    try:
        return decrypt_secret(encrypted, node_id, "owner", secret_version, keys=keys).reveal_bytes()
    except CryptoError:
        raise NodeError("секрет узла не расшифровывается") from None


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


def node_view(row: Mapping[str, Any]) -> dict[str, Any]:
    roles = row.get("roles") or []
    return {
        "node_id": str(row.get("node_id")),
        "name": row.get("name"),
        "host": row.get("host"),
        "api_base": row.get("api_base"),
        "roles": list(roles),
        "max_agents": row.get("max_agents"),
        "enabled": bool(row.get("enabled")),
        "ssh_port": row.get("ssh_port", 22),
        "ssh_user": row.get("ssh_user", "root"),
        "fingerprint": row.get("ssh_fingerprint"),
        "key_mask": row.get("ssh_key_mask") or ("••••" if row.get("ssh_key_ciphertext") else ""),
        "has_key": row.get("ssh_key_ciphertext") is not None,
        "has_token": row.get("node_token_ciphertext") is not None,
        "approval_state": row.get("approval_state", APPROVAL_ACTIVE),
        "added_by": None if row.get("added_by") is None else str(row.get("added_by")),
        "owner_id": None if row.get("owner_id") is None else str(row.get("owner_id")),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


_NODE_RETURNING = """
RETURNING node_id, name, host, api_base, roles, max_agents, enabled,
          ssh_port, ssh_user, ssh_fingerprint, ssh_key_mask, ssh_key_ciphertext,
          node_token_ciphertext, approval_state, added_by, owner_id, created_at, updated_at
"""


def spec_of(payload: Mapping[str, Any]) -> NodeSpec:
    return NodeSpec(
        name=validate_name(payload.get("name")),
        host=validate_host(payload.get("host")),
        port=validate_port(payload.get("port", 22)),
        ssh_user=validate_user(payload.get("ssh_user", "root")),
        api_base=validate_api_base(payload.get("api_base", "http://127.0.0.1:8000")),
        roles=validate_roles(payload.get("roles", ["swarmdeck"])),
        max_agents=validate_max_agents(payload.get("max_agents", 0)),
        fingerprint=normalize_fingerprint(payload["ssh_fingerprint"])
        if payload.get("ssh_fingerprint")
        else None,
    )


def audit_event(action: str, *, actor_id: str | uuid.UUID, actor_role: str, node_id: str | uuid.UUID, **details: Any) -> dict[str, Any]:
    return {
        "action": action,
        "actor_id": str(actor_id),
        "actor_role": actor_role,
        "target_kind": "roy_node",
        "target_id": str(node_id),
        "at": datetime.now(UTC).isoformat(),
        "details": details,
    }


async def create_node(
    session: AsyncSession,
    payload: Mapping[str, Any],
    *,
    actor_id: str | uuid.UUID,
    actor_role: str,
    keys: CryptoKeyRing,
    owner_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    if actor_role not in ROLES:
        raise NodeError("роль: только owner или operator")
    spec = spec_of(payload)
    raw_key = validate_private_key(payload.get("ssh_private_key"))
    node_id = uuid.uuid4()
    key = encrypt_node_secret(raw_key, node_id=node_id, keys=keys, secret_version=1)
    token = os.urandom(32).hex()
    token_secret = encrypt_node_secret(token.encode(), node_id=node_id, keys=keys, secret_version=2)
    approval = APPROVAL_ACTIVE if actor_role == OWNER else APPROVAL_PENDING
    enabled = actor_role == OWNER
    try:
        result = await session.execute(
            text(
                """
INSERT INTO roy_nodes (
    node_id, name, host, api_base, roles, max_agents, enabled,
    ssh_port, ssh_user, ssh_key_ciphertext, ssh_key_nonce, ssh_key_version,
    ssh_key_crypto_version, ssh_key_mask, ssh_fingerprint, node_token_ciphertext,
    node_token_nonce, node_token_version, node_token_crypto_version,
    approval_state, added_by, owner_id, token_hash
) VALUES (
    :node_id, :name, :host, :api_base, :roles, :max_agents, :enabled,
    :ssh_port, :ssh_user, :key_ciphertext, :key_nonce, :key_version,
    :key_crypto_version, :key_mask, :fingerprint, :token_ciphertext, :token_nonce,
    :token_version, :token_crypto_version, :approval_state, :added_by, :owner_id, :token_hash
)
"""
                + _NODE_RETURNING
            ).bindparams(bindparam("roles", type_=ARRAY(Text))),
            {
                "node_id": node_id,
                "name": spec.name,
                "host": spec.host,
                "api_base": spec.api_base,
                "roles": list(spec.roles),
                "max_agents": spec.max_agents,
                "enabled": enabled,
                "ssh_port": spec.port,
                "ssh_user": spec.ssh_user,
                "key_ciphertext": key.ciphertext,
                "key_nonce": key.nonce,
                "key_version": key.key_version,
                "key_crypto_version": key.crypto_version,
                "key_mask": "••••",
                "fingerprint": spec.fingerprint,
                "token_ciphertext": token_secret.ciphertext,
                "token_nonce": token_secret.nonce,
                "token_version": token_secret.key_version,
                "token_crypto_version": token_secret.crypto_version,
                "approval_state": approval,
                "added_by": uuid.UUID(str(actor_id)),
                "owner_id": owner_id,
                # Волна 1 хранит только sha256 токена узла; волна 2 — шифротекст.
                # Пишем оба представления, чтобы аутентификация узла работала в обеих ветках.
                "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            },
        )
    except IntegrityError:
        raise NodeError("узел с таким именем уже есть") from None
    row = result.mappings().one()
    view = node_view(row)
    view["warning"] = aws_warning(spec.host, spec.name)
    view["audit"] = audit_event("roy.node.add", actor_id=actor_id, actor_role=actor_role, node_id=node_id)
    return view


async def list_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT node_id, name, host, api_base, roles, max_agents, enabled,"
                " ssh_port, ssh_user, ssh_fingerprint, ssh_key_mask, ssh_key_ciphertext,"
                " node_token_ciphertext, approval_state, added_by, owner_id, created_at, updated_at"
                " FROM roy_nodes ORDER BY name"
            )
        )
    ).mappings().all()
    return [node_view(row) for row in rows]


async def list_control_nodes(session: AsyncSession, *, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """Owner-scoped control list, preserving the existing panel response DTO."""
    from datetime import UTC, datetime, timedelta
    if owner_id is None:
        raise SwarmError(ErrorCode.forbidden)
    ids = (await session.execute(text(
        "SELECT node_id FROM roy_nodes WHERE owner_id = :owner_id ORDER BY name"
    ), {"owner_id": owner_id})).scalars().all()
    result = []
    for node_id in ids:
        profile = await get_node_profile(session, node_id, owner_id=owner_id)
        measured = profile["metrics"]["measured_at"]
        queued = await session.scalar(text(
            "SELECT count(*) FROM tasks t JOIN roy_job_specs j ON j.task_id = t.id "
            "WHERE t.state = 'queued' AND j.owner_id = :owner_id "
            "AND (j.node_pin = :node_id OR (j.node_pin IS NULL AND j.zone = ANY(:roles)))"
        ).bindparams(bindparam("roles", type_=ARRAY(Text))),
            {"owner_id": owner_id, "node_id": node_id, "roles": profile["roles"]})
        result.append({key: profile[key] for key in (
            "node_id", "name", "host", "roles", "max_agents", "enabled", "metrics"
        )} | {
            "online": measured is not None and datetime.now(UTC) - datetime.fromisoformat(measured) <= timedelta(seconds=120),
            "queue_depth": int(queued or 0), "source": "database",
        })
    return result


async def get_node(session: AsyncSession, node_id: uuid.UUID | str) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "SELECT node_id, name, host, api_base, roles, max_agents, enabled,"
                " ssh_port, ssh_user, ssh_fingerprint, ssh_key_mask, ssh_key_ciphertext,"
                " node_token_ciphertext, approval_state, added_by, owner_id, created_at, updated_at"
                " FROM roy_nodes WHERE node_id = :node_id"
            ),
            {"node_id": uuid.UUID(str(node_id))},
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден")
    return node_view(row)


async def get_node_profile(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    owner_id: uuid.UUID,
) -> dict[str, Any]:
    """Owner-scoped read; legacy node helpers retain their existing semantics."""
    if owner_id is None:
        raise SwarmError(ErrorCode.forbidden)
    row = (
        await session.execute(
            text(
                """
SELECT n.node_id, n.name, n.host, n.api_base, n.roles, n.max_agents, n.enabled,
       n.ssh_port, n.ssh_user, n.ssh_fingerprint, n.ssh_key_mask,
       (n.ssh_key_ciphertext IS NOT NULL) AS has_key,
       (n.node_token_ciphertext IS NOT NULL) AS has_token,
       n.approval_state, n.added_by, n.owner_id, n.created_at, n.updated_at,
       n.last_seen_at, m.load1, m.load5, m.ram_free_mb, m.ram_total_mb,
       m.disk_free_gb, m.agents_running, m.agents_max, m.at AS measured_at
FROM roy_nodes n
LEFT JOIN LATERAL (
    SELECT load1, load5, ram_free_mb, ram_total_mb, disk_free_gb,
           agents_running, agents_max, at
    FROM roy_node_metrics
    WHERE node_id = n.node_id AND (owner_id = :owner_id OR owner_id IS NULL)
    ORDER BY at DESC, metric_id DESC LIMIT 1
) m ON true
WHERE n.node_id = :node_id AND n.owner_id = :owner_id
"""
            ),
            {"node_id": uuid.UUID(str(node_id)), "owner_id": uuid.UUID(str(owner_id))},
        )
    ).mappings().first()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    view = node_view(row)
    # Only SQL presence flags were selected, never encrypted secret material.
    view["has_key"] = bool(row["has_key"])
    view["has_token"] = bool(row["has_token"])
    view["key_mask"] = row.get("ssh_key_mask") or ("••••" if view["has_key"] else "")
    view["last_seen_at"] = _iso(row.get("last_seen_at"))
    view["metrics"] = {
        name: row.get(name)
        for name in (
            "load1", "load5", "ram_free_mb", "ram_total_mb", "disk_free_gb",
            "agents_running", "agents_max",
        )
    }
    view["metrics"]["measured_at"] = _iso(row.get("measured_at"))
    return view


async def approve_node(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    owner_id: uuid.UUID,
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "UPDATE roy_nodes SET approval_state = :active, enabled = true, approved_by = :owner,"
                " approved_at = now(), updated_at = now()"
                " WHERE node_id = :node_id AND approval_state = :pending"
                + _NODE_RETURNING
            ),
            {
                "active": APPROVAL_ACTIVE,
                "pending": APPROVAL_PENDING,
                "owner": owner_id,
                "node_id": uuid.UUID(str(node_id)),
            },
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден или уже подтверждён")
    view = node_view(row)
    view["audit"] = audit_event("roy.node.approve", actor_id=owner_id, actor_role=OWNER, node_id=node_id)
    return view


async def set_enabled(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    enabled: bool,
) -> dict[str, Any]:
    row = (
        await session.execute(
            text(
                "UPDATE roy_nodes SET enabled = :enabled, updated_at = now()"
                " WHERE node_id = :node_id"
                + _NODE_RETURNING
            ),
            {"enabled": bool(enabled), "node_id": uuid.UUID(str(node_id))},
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден")
    return node_view(row)


async def delete_node(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    actor_id: str | uuid.UUID = "",
    actor_role: str = OWNER,
) -> dict[str, Any]:
    row = (
        await session.execute(
            text("DELETE FROM roy_nodes WHERE node_id = :node_id" + _NODE_RETURNING),
            {"node_id": uuid.UUID(str(node_id))},
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден")
    view = node_view(row)
    view["audit"] = audit_event("roy.node.delete", actor_id=actor_id, actor_role=actor_role, node_id=node_id)
    return view


async def set_node_key(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    payload: Mapping[str, Any],
    *,
    keys: CryptoKeyRing,
    actor_id: str | uuid.UUID,
    actor_role: str,
) -> dict[str, Any]:
    if actor_role not in ROLES:
        raise NodeError("роль: только owner или operator")
    raw_key = validate_private_key(payload.get("ssh_private_key"))
    fingerprint = (
        normalize_fingerprint(payload["ssh_fingerprint"]) if payload.get("ssh_fingerprint") else None
    )
    node_uuid = uuid.UUID(str(node_id))
    key = encrypt_node_secret(raw_key, node_id=node_uuid, keys=keys, secret_version=1)
    row = (
        await session.execute(
            text(
                "UPDATE roy_nodes SET ssh_key_ciphertext = :cipher, ssh_key_nonce = :nonce,"
                " ssh_key_version = :version, ssh_key_crypto_version = :crypto,"
                " ssh_key_mask = :mask, ssh_fingerprint = COALESCE(:fingerprint, ssh_fingerprint),"
                " updated_at = now()"
                " WHERE node_id = :node_id"
                + _NODE_RETURNING
            ),
            {
                "cipher": key.ciphertext,
                "nonce": key.nonce,
                "version": key.key_version,
                "crypto": key.crypto_version,
                "mask": "••••",
                "fingerprint": fingerprint,
                "node_id": node_uuid,
            },
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден")
    view = node_view(row)
    view["audit"] = audit_event(
        "roy.node.set_key", actor_id=actor_id, actor_role=actor_role, node_id=node_id
    )
    return view


async def node_secrets(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    keys: CryptoKeyRing,
) -> tuple[bytes, str]:
    row = (
        await session.execute(
            text(
                "SELECT node_id, ssh_key_ciphertext, ssh_key_nonce, ssh_key_version,"
                " ssh_key_crypto_version, node_token_ciphertext, node_token_nonce,"
                " node_token_version, node_token_crypto_version, approval_state, enabled"
                " FROM roy_nodes WHERE node_id = :node_id"
            ),
            {"node_id": uuid.UUID(str(node_id))},
        )
    ).mappings().first()
    if row is None:
        raise NodeError("узел не найден")
    if row.get("approval_state") != APPROVAL_ACTIVE or not row.get("enabled"):
        raise NodeError("узел не активирован")
    private_key = decrypt_node_secret(
        row.get("ssh_key_ciphertext"),
        row.get("ssh_key_nonce"),
        row.get("ssh_key_version"),
        row.get("ssh_key_crypto_version"),
        node_id=row["node_id"],
        keys=keys,
        secret_version=1,
    )
    token = decrypt_node_secret(
        row.get("node_token_ciphertext"),
        row.get("node_token_nonce"),
        row.get("node_token_version"),
        row.get("node_token_crypto_version"),
        node_id=row["node_id"],
        keys=keys,
        secret_version=2,
    ).decode("utf-8")
    return private_key, token


async def install_node(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    keys: CryptoKeyRing,
    confirm_fingerprint: bool = False,
    timeout_sec: float = 180.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    actor_id: str | uuid.UUID = "",
    actor_role: str = OWNER,
) -> dict[str, Any]:
    view = await get_node(session, node_id)
    private_key, token = await node_secrets(session, node_id, keys=keys)
    target = SshTarget(view["host"], view["ssh_port"], view["ssh_user"])
    config = InstallConfig(
        api_base=view["api_base"],
        node_name=view["name"],
        node_id=view["node_id"],
        zones=tuple(view["roles"]),
        max_agents=view["max_agents"],
    )
    result = await asyncio.to_thread(
        run_install,
        target,
        private_key,
        view["fingerprint"],
        token,
        config,
        confirm_fingerprint=confirm_fingerprint,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    if result.ok and result.fingerprint and result.fingerprint != view["fingerprint"]:
        await session.execute(
            text(
                "UPDATE roy_nodes SET ssh_fingerprint = :fingerprint, updated_at = now()"
                " WHERE node_id = :node_id"
            ),
            {"fingerprint": result.fingerprint, "node_id": uuid.UUID(view["node_id"])},
        )
    payload = result.as_dict()
    payload["node_id"] = view["node_id"]
    payload["audit"] = audit_event(
        "roy.node.install",
        actor_id=actor_id,
        actor_role=actor_role,
        node_id=node_id,
        ok=result.ok,
        code=result.code,
    )
    return payload


def export_nodes(nodes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    items = []
    for node in nodes:
        items.append(
            {
                "name": node["name"],
                "host": node["host"],
                "api_base": node["api_base"],
                "roles": list(node["roles"]),
                "max_agents": node["max_agents"],
                "enabled": bool(node["enabled"]),
                "ssh_port": node.get("ssh_port", 22),
                "ssh_user": node.get("ssh_user", "root"),
                "ssh_fingerprint": node.get("fingerprint"),
            }
        )
    return {"schema_version": "0.1", "items": items}


def parse_import(payload: Mapping[str, Any]) -> list[NodeSpec]:
    items = payload.get("items")
    if not isinstance(items, list) or len(items) > 200:
        raise NodeError("import: нужен items[] до 200 узлов")
    specs: list[NodeSpec] = []
    names: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            raise NodeError("import: элемент не объект")
        spec = NodeSpec(
            name=validate_name(item.get("name")),
            host=validate_host(item.get("host")),
            port=validate_port(item.get("ssh_port", 22)),
            ssh_user=validate_user(item.get("ssh_user", "root")),
            api_base=validate_api_base(item.get("api_base", "http://127.0.0.1:8000")),
            roles=validate_roles(item.get("roles", ["swarmdeck"])),
            max_agents=validate_max_agents(item.get("max_agents", 0)),
            fingerprint=normalize_fingerprint(item["ssh_fingerprint"])
            if item.get("ssh_fingerprint")
            else None,
        )
        if spec.name in names:
            raise NodeError("import: имена узлов повторяются")
        names.add(spec.name)
        specs.append(spec)
    return specs


async def import_nodes(
    session: AsyncSession,
    payload: Mapping[str, Any],
    *,
    owner_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    specs = parse_import(payload)
    imported: list[str] = []
    skipped: list[str] = []
    for spec in specs:
        node_id = uuid.uuid4()
        result = await session.execute(
            text(
                """
INSERT INTO roy_nodes (
    node_id, name, host, api_base, roles, max_agents, enabled,
    ssh_port, ssh_user, ssh_fingerprint, approval_state, owner_id, token_hash
) VALUES (
    :node_id, :name, :host, :api_base, :roles, :max_agents, false,
    :ssh_port, :ssh_user, :fingerprint, :approval_state, :owner_id, ''
)
ON CONFLICT (name) DO NOTHING
RETURNING node_id
"""
            ).bindparams(bindparam("roles", type_=ARRAY(Text))),
            {
                "node_id": node_id,
                "name": spec.name,
                "host": spec.host,
                "api_base": spec.api_base,
                "roles": list(spec.roles),
                "max_agents": spec.max_agents,
                "ssh_port": spec.port,
                "ssh_user": spec.ssh_user,
                "fingerprint": spec.fingerprint,
                "approval_state": APPROVAL_IMPORTED,
                "owner_id": owner_id,
            },
        )
        if result.first() is None:
            skipped.append(spec.name)
        else:
            imported.append(spec.name)
    return {
        "imported": imported,
        "skipped": skipped,
        "note": "импорт не содержит секретов: узлы выключены, ключ нужно добавить и подтвердить",
    }


def dependency_status() -> dict[str, bool]:
    return {"ssh": shutil.which("ssh") is not None, "ssh-keyscan": shutil.which("ssh-keyscan") is not None}


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
