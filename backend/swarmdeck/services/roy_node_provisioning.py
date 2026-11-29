"""Добавление сервера из панели: probe ресурсов, автоустановка, метрики, токен узла.

Модуль дополняет `services/roy_nodes.py` (SSH-ключ, install-скрипт) и
`roy_control/nodes.py` (таблица `roy_node_metrics`) и не редактирует общие файлы.

Поток:
1. `probe_resources` — read-only команда по SSH: CPU, load1/load5, RAM, диск.
2. `provision_node` — создать узел, выпустить node-token, установить воркер,
   сразу замерить ресурсы и записать снимок в `roy_node_metrics`.
3. `install_and_measure` — то же для уже добавленного узла.
4. `rotate_node_token` — сменить токен так, чтобы `token_hash` (аутентификация)
   и шифротекст (установка) указывали на одно значение.

Секреты узла живут в отдельном модуле `services/roy_node_secrets.py`.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.services import roy_nodes

DEFAULT_MIN_RAM_MB = 512
DEFAULT_MIN_DISK_GB = 5.0
DEFAULT_MAX_LOAD1 = 8.0
DEFAULT_MIN_CPU = 1

RESOURCE_MARKER = "ROY_RESOURCES"

# Только чтение: ни один путь не меняется. Значения печатаются одной строкой,
# чтобы разбор не зависел от локали и форматирования `free`.
RESOURCE_SCRIPT = r"""set -eu
cpu=$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null || echo 0)
set -- $(cat /proc/loadavg 2>/dev/null || echo "0 0 0 0 0")
load1=$1
load5=$2
mem_total_kb=$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null || echo 0)
mem_free_kb=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo 2>/dev/null || echo 0)
if [ -z "${mem_free_kb}" ] || [ "${mem_free_kb}" = "0" ]; then
  mem_free_kb=$(awk '/^MemFree:/{print $2}' /proc/meminfo 2>/dev/null || echo 0)
fi
set -- $(df -Pk / 2>/dev/null | awk 'NR==2{print $2" "$4}')
disk_total_kb=${1:-0}
disk_free_kb=${2:-0}
printf 'ROY_RESOURCES %s %s %s %s %s %s %s\n' \
  "$cpu" "$load1" "$load5" "$mem_total_kb" "$mem_free_kb" "$disk_total_kb" "$disk_free_kb"
"""


class ProvisionError(Exception):
    """Ошибка добавления/установки; сообщение не содержит секретов."""


@dataclass(frozen=True)
class ResourceSnapshot:
    cpu_count: int
    load1: float
    load5: float
    ram_total_mb: int
    ram_free_mb: int
    disk_total_gb: float
    disk_free_gb: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "cpu_count": self.cpu_count,
            "load1": self.load1,
            "load5": self.load5,
            "ram_total_mb": self.ram_total_mb,
            "ram_free_mb": self.ram_free_mb,
            "disk_total_gb": self.disk_total_gb,
            "disk_free_gb": self.disk_free_gb,
        }


def _to_int(value: Any) -> int:
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError):
        return 0


def _to_float(value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return 0.0
    return result if result >= 0 else 0.0


def parse_resource_line(output: str) -> ResourceSnapshot:
    """Разобрать строку `ROY_RESOURCES cpu load1 load5 mem_total_kb mem_free_kb disk_total_kb disk_free_kb`."""
    marker_line = ""
    for line in str(output).splitlines():
        if line.startswith(RESOURCE_MARKER + " "):
            marker_line = line
    if not marker_line:
        raise ProvisionError("узел не вернул метрики ресурсов")
    parts = marker_line.split()
    if len(parts) != 8:
        raise ProvisionError("узел вернул неполные метрики ресурсов")
    cpu, load1, load5, mem_total_kb, mem_free_kb, disk_total_kb, disk_free_kb = parts[1:]
    total_kb = _to_int(mem_total_kb)
    free_kb = _to_int(mem_free_kb)
    disk_total = _to_int(disk_total_kb)
    disk_free = _to_int(disk_free_kb)
    if total_kb <= 0 or disk_total <= 0:
        raise ProvisionError("узел вернул нулевые RAM/диск")
    return ResourceSnapshot(
        cpu_count=_to_int(cpu),
        load1=_to_float(load1),
        load5=_to_float(load5),
        ram_total_mb=max(1, total_kb // 1024),
        ram_free_mb=min(total_kb // 1024, free_kb // 1024),
        disk_total_gb=round(disk_total / 1024 / 1024, 2),
        disk_free_gb=round(disk_free / 1024 / 1024, 2),
    )


def resource_verdict(
    snapshot: ResourceSnapshot | Mapping[str, Any],
    *,
    min_ram_free_mb: int = DEFAULT_MIN_RAM_MB,
    min_disk_free_gb: float = DEFAULT_MIN_DISK_GB,
    max_load1: float = DEFAULT_MAX_LOAD1,
    min_cpu: int = DEFAULT_MIN_CPU,
) -> dict[str, Any]:
    """Проверить, хватает ли ресурсов. Не блокирует добавление — возвращает флаги."""
    data = snapshot.as_dict() if isinstance(snapshot, ResourceSnapshot) else dict(snapshot)
    checks = {
        "cpu": _to_int(data.get("cpu_count")) >= max(0, int(min_cpu)),
        "ram": _to_int(data.get("ram_free_mb")) >= max(0, int(min_ram_free_mb)),
        "disk": _to_float(data.get("disk_free_gb")) >= max(0.0, float(min_disk_free_gb)),
        "load": _to_float(data.get("load1")) <= max(0.0, float(max_load1)),
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "thresholds": {
            "min_cpu": int(min_cpu),
            "min_ram_free_mb": int(min_ram_free_mb),
            "min_disk_free_gb": float(min_disk_free_gb),
            "max_load1": float(max_load1),
        },
    }


def _key_material(private_key: bytes | str) -> bytes:
    if isinstance(private_key, str):
        private_key = private_key.encode("utf-8")
    return roy_nodes.validate_private_key(private_key)


def _pinned_connection(
    target: roy_nodes.SshTarget,
    private_key: bytes,
    expected_fingerprint: str | None,
    *,
    confirm_fingerprint: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[Path, Path, str, str, Mapping[str, str]] | None:
    """Создать временные key/known_hosts. None — отпечаток не подтверждён."""
    probe = roy_nodes.probe_host_key(target, runner=runner)
    observed = probe["fingerprints"]
    decision = roy_nodes.host_key_decision(expected_fingerprint, observed)
    if decision == "unconfirmed":
        return None
    if decision == roy_nodes.FINGERPRINT_MISMATCH and not confirm_fingerprint:
        return None
    pinned = roy_nodes.normalize_fingerprint(expected_fingerprint) if expected_fingerprint else None
    if decision == roy_nodes.FINGERPRINT_MISMATCH and confirm_fingerprint:
        pinned = sorted(observed.values())[0] if observed else None
    if pinned is None:
        return None
    lines = roy_nodes.lines_for_fingerprint(probe.get("known_hosts") or [], pinned)
    if not lines:
        return None
    temporary = Path(tempfile.mkdtemp(prefix="roy-resources-"))
    key_path = temporary / "id_ed25519"
    known_path = temporary / "known_hosts"
    key_path.write_bytes(private_key)
    os.chmod(key_path, 0o600)
    known_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(known_path, 0o600)
    return key_path, known_path, pinned, str(temporary), observed


def probe_resources(
    target: roy_nodes.SshTarget,
    private_key: bytes | str,
    expected_fingerprint: str | None,
    *,
    confirm_fingerprint: bool = False,
    timeout_sec: float = 30.0,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Read-only замер CPU/RAM/диска по SSH с обязательным pin отпечатка."""
    key_bytes = _key_material(private_key)
    connection = _pinned_connection(
        target,
        key_bytes,
        expected_fingerprint,
        confirm_fingerprint=confirm_fingerprint,
        runner=runner,
    )
    if connection is None:
        return {
            "ok": False,
            "code": roy_nodes.FINGERPRINT_REQUIRED,
            "resources": None,
        }
    key_path, known_path, pinned, temporary, observed = connection
    try:
        argv = roy_nodes.ssh_argv(target, key_path, known_path)
        try:
            completed = runner(
                argv,
                input=RESOURCE_SCRIPT,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"ok": False, "code": "ssh_failed", "resources": None, "fingerprint": pinned}
        except Exception:  # noqa: BLE001 — необработанный runner не должен раскрывать ключ
            return {"ok": False, "code": "ssh_failed", "resources": None, "fingerprint": pinned}
        if completed.returncode != 0:
            return {
                "ok": False,
                "code": "resource_probe_failed",
                "resources": None,
                "fingerprint": pinned,
                "stderr_tail": _redact(completed.stderr or "", (key_bytes.decode("utf-8", "replace"),)),
            }
        try:
            snapshot = parse_resource_line(completed.stdout or "")
        except ProvisionError as exc:
            return {"ok": False, "code": "resource_probe_failed", "reason": str(exc), "resources": None}
        return {
            "ok": True,
            "code": "measured",
            "fingerprint": pinned,
            "fingerprints": dict(observed),
            "resources": snapshot.as_dict(),
        }
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _redact(value: str, secrets: tuple[str, ...]) -> str:
    result = str(value)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "[REDACTED]")
    return result


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    return str(value)


async def record_node_metrics(
    session: AsyncSession,
    *,
    node_id: uuid.UUID | str,
    snapshot: ResourceSnapshot | Mapping[str, Any],
    agents_running: int = 0,
    agents_max: int = 0,
    owner_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Записать снимок CPU/RAM/диска в `roy_node_metrics` и обновить last_seen узла."""
    data = snapshot.as_dict() if isinstance(snapshot, ResourceSnapshot) else dict(snapshot)
    node_uuid = uuid.UUID(str(node_id))
    row = (
        await session.execute(
            text(
                """
INSERT INTO roy_node_metrics (
    node_id, at, cpu_count, load1, load5, ram_free_mb, ram_total_mb,
    disk_free_gb, agents_running, agents_max, owner_id
) VALUES (
    :node_id, now(), :cpu_count, :load1, :load5, :ram_free_mb, :ram_total_mb,
    :disk_free_gb, :agents_running, :agents_max, :owner_id
)
RETURNING metric_id, node_id, at, cpu_count, load1, load5, ram_free_mb, ram_total_mb,
          disk_free_gb, agents_running, agents_max
"""
            ),
            {
                "node_id": node_uuid,
                "cpu_count": int(data.get("cpu_count", 0)),
                "load1": float(data.get("load1", 0.0)),
                "load5": float(data.get("load5", 0.0)),
                "ram_free_mb": int(data.get("ram_free_mb", 0)),
                "ram_total_mb": int(data.get("ram_total_mb", 0)),
                "disk_free_gb": float(data.get("disk_free_gb", 0.0)),
                "agents_running": int(agents_running),
                "agents_max": int(agents_max),
                "owner_id": owner_id,
            },
        )
    ).mappings().one()
    await session.execute(
        text("UPDATE roy_nodes SET last_seen_at = now(), health_failures = 0, updated_at = now() WHERE node_id = :node_id"),
        {"node_id": node_uuid},
    )
    return {
        "metric_id": row["metric_id"],
        "node_id": str(row["node_id"]),
        "at": _iso(row["at"]),
        "cpu_count": int(data.get("cpu_count", 0)),
        "load1": row["load1"],
        "load5": row["load5"],
        "ram_free_mb": row["ram_free_mb"],
        "ram_total_mb": row["ram_total_mb"],
        "disk_free_gb": row["disk_free_gb"],
        "agents_running": row["agents_running"],
        "agents_max": row["agents_max"],
    }


async def latest_metrics(session: AsyncSession, node_id: uuid.UUID | str) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text(
                "SELECT metric_id, at, cpu_count, load1, load5, ram_free_mb, ram_total_mb,"
                " disk_free_gb, agents_running, agents_max"
                " FROM roy_node_metrics WHERE node_id = :node_id"
                " ORDER BY at DESC, metric_id DESC LIMIT 1"
            ),
            {"node_id": uuid.UUID(str(node_id))},
        )
    ).mappings().first()
    if row is None:
        return None
    return {
        "metric_id": row["metric_id"],
        "at": _iso(row["at"]),
        "cpu_count": row["cpu_count"],
        "load1": row["load1"],
        "load5": row["load5"],
        "ram_free_mb": row["ram_free_mb"],
        "ram_total_mb": row["ram_total_mb"],
        "disk_free_gb": row["disk_free_gb"],
        "agents_running": row["agents_running"],
        "agents_max": row["agents_max"],
    }


async def rotate_node_token(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    keys: CryptoKeyRing,
) -> str:
    """Новый node-token: обновляет и `token_hash`, и шифротекст для install."""
    node_uuid = uuid.UUID(str(node_id))
    token = os.urandom(32).hex()
    encrypted = roy_nodes.encrypt_node_secret(
        token.encode("utf-8"), node_id=node_uuid, keys=keys, secret_version=2
    )
    row = (
        await session.execute(
            text(
                "UPDATE roy_nodes SET token_hash = :token_hash,"
                " node_token_ciphertext = :cipher, node_token_nonce = :nonce,"
                " node_token_version = :version, node_token_crypto_version = :crypto,"
                " token_issued_at = now(), updated_at = now()"
                " WHERE node_id = :node_id RETURNING node_id"
            ),
            {
                "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
                "cipher": encrypted.ciphertext,
                "nonce": encrypted.nonce,
                "version": encrypted.key_version,
                "crypto": encrypted.crypto_version,
                "node_id": node_uuid,
            },
        )
    ).mappings().first()
    if row is None:
        raise ProvisionError("узел не найден")
    return token


async def _measure_after_install(
    session: AsyncSession,
    *,
    node_id: uuid.UUID | str,
    private_key: bytes,
    fingerprint: str | None,
    max_agents: int,
    owner_id: uuid.UUID | None,
    confirm_fingerprint: bool,
    timeout_sec: float,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    node = await roy_nodes.get_node(session, node_id)
    target = roy_nodes.SshTarget(node["host"], node["ssh_port"], node["ssh_user"])
    measured = await asyncio.to_thread(
        probe_resources,
        target,
        private_key,
        fingerprint or node["fingerprint"],
        confirm_fingerprint=confirm_fingerprint,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    if not measured.get("ok"):
        return measured
    metrics = await record_node_metrics(
        session,
        node_id=node_id,
        snapshot=measured["resources"],
        agents_max=max_agents,
        owner_id=owner_id,
    )
    measured["metrics"] = metrics
    return measured


async def install_and_measure(
    session: AsyncSession,
    node_id: uuid.UUID | str,
    *,
    keys: CryptoKeyRing,
    confirm_fingerprint: bool = False,
    timeout_sec: float = 180.0,
    min_ram_free_mb: int = DEFAULT_MIN_RAM_MB,
    min_disk_free_gb: float = DEFAULT_MIN_DISK_GB,
    max_load1: float = DEFAULT_MAX_LOAD1,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    owner_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    view = await roy_nodes.get_node(session, node_id)
    private_key, _token = await roy_nodes.node_secrets(session, node_id, keys=keys)
    install = await roy_nodes.install_node(
        session,
        node_id,
        keys=keys,
        confirm_fingerprint=confirm_fingerprint,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    result: dict[str, Any] = {
        "node_id": view["node_id"],
        "install": install,
        "resources": None,
        "metrics": None,
        "ok": bool(install.get("ok")),
    }
    if not install.get("ok"):
        return result
    measured = await _measure_after_install(
        session,
        node_id=node_id,
        private_key=private_key,
        fingerprint=install.get("fingerprint") or view["fingerprint"],
        max_agents=view["max_agents"],
        owner_id=owner_id,
        confirm_fingerprint=confirm_fingerprint,
        timeout_sec=timeout_sec,
        runner=runner,
    )
    result["resources"] = measured.get("resources")
    result["metrics"] = measured.get("metrics")
    result["resource_probe"] = {
        "ok": measured.get("ok"),
        "code": measured.get("code"),
    }
    if not measured.get("ok"):
        result["ok"] = False
        return result
    result["verdict"] = resource_verdict(
        measured["resources"],
        min_ram_free_mb=min_ram_free_mb,
        min_disk_free_gb=min_disk_free_gb,
        max_load1=max_load1,
    )
    return result


async def provision_node(
    session: AsyncSession,
    payload: Mapping[str, Any],
    *,
    actor_id: uuid.UUID,
    keys: CryptoKeyRing,
    owner_id: uuid.UUID | None = None,
    auto_install: bool = True,
    confirm_fingerprint: bool = False,
    timeout_sec: float = 180.0,
    min_ram_free_mb: int = DEFAULT_MIN_RAM_MB,
    min_disk_free_gb: float = DEFAULT_MIN_DISK_GB,
    max_load1: float = DEFAULT_MAX_LOAD1,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> dict[str, Any]:
    """Создать узел, выпустить токен, при желании сразу установить и замерить."""
    node = await roy_nodes.create_node(
        session,
        payload,
        actor_id=actor_id,
        actor_role=roy_nodes.OWNER,
        keys=keys,
        owner_id=owner_id,
    )
    token = await rotate_node_token(session, node["node_id"], keys=keys)
    node = await roy_nodes.get_node(session, node["node_id"])
    result: dict[str, Any] = {
        "ok": True,
        "node": node,
        "node_token": token,
        "install": None,
        "resources": None,
        "metrics": None,
    }
    if not auto_install:
        return result
    installed = await install_and_measure(
        session,
        node["node_id"],
        keys=keys,
        confirm_fingerprint=confirm_fingerprint,
        timeout_sec=timeout_sec,
        min_ram_free_mb=min_ram_free_mb,
        min_disk_free_gb=min_disk_free_gb,
        max_load1=max_load1,
        runner=runner,
        owner_id=owner_id,
    )
    result["install"] = installed.get("install")
    result["resources"] = installed.get("resources")
    result["metrics"] = installed.get("metrics")
    result["resource_probe"] = installed.get("resource_probe")
    result["verdict"] = installed.get("verdict")
    result["ok"] = bool(installed.get("ok"))
    return result


def dependency_status() -> dict[str, bool]:
    return {
        "ssh": shutil.which("ssh") is not None,
        "ssh-keyscan": shutil.which("ssh-keyscan") is not None,
    }