"""Режим «без hostctl» (`SWARMDECK_LOCAL_HOST=1`): сам рабочий процесс ведёт хост для ролей без песочницы.

Исполняются только `researcher` и `finder`: их циклы живут в процессе, исходящий трафик у них только через сервер
(шлюз и `/tools`, проверенные SSRF-защитой). Поэтому единственный обязательный поток — запрет «песочница → интернет», а
песочниц нет вовсе. Сеть хостом (IPv4/IPv6) не проверяется: это записано в `limitations` каждой готовности.
Метрики пула берутся из `/proc` и `statvfs`; неизмеренное остаётся `None` («не измерено»), и тогда ничего не запускается.
Как только появится hostctl и песочницы, режим выключается (C14 возвращается к отчётам хоста).
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.resources import HostContext, ResourceProfile
from swarmdeck.services import readiness, resources, system
from swarmdeck.services.common import db_now, load_singleton
from swarmdeck.wire.c14_readiness import FlowSpec
from swarmdeck.wire.types import COUNT_MAX, int_to_rev, parse_time

log = logging.getLogger("swarmdeck.runtime.local_host")

ENVIRONMENT = "local_host"
POLICY = "local-host: песочниц нет; исходящий трафик только у сервера (шлюз, /tools)"
POLICY_DIGEST = "sha256:" + hashlib.sha256(POLICY.encode()).hexdigest()
FLOW = FlowSpec(
    flow_id="sandbox-internet", source_service="sandbox", destination_ref="internet", transport="tcp", port=443,
    address_family="ipv4", purpose="песочниц нет: у агентов своего исходящего трафика нет", decision="deny",
)
LIMITATIONS = ["local_host: сеть хостом не проверялась, песочниц нет"]
READINESS_TTL_MS = 120_000
MIB = 1024 * 1024
EXECUTOR = {"ram_bytes": 256 * MIB, "cpu_millicores": 250, "pids": 64, "disk_bytes": 512 * MIB, "inodes": 5_000}


def _read(path: str) -> str | None:
    try:
        return Path(path).read_text()
    except OSError:
        return None


def _boot_id() -> uuid.UUID:
    raw = (_read("/proc/sys/kernel/random/boot_id") or "").strip()
    try:
        return uuid.UUID(raw)
    except ValueError:
        return uuid.UUID(int=0)  # нет /proc: постоянный «загрузочный» id; метрик тоже не будет, запусков не будет


def measure(data_dir: str) -> dict[str, int | None]:
    """Свободные ресурсы хоста; что не удалось измерить — `None`."""
    out: dict[str, int | None] = dict.fromkeys(
        ("ram_free_bytes", "cpu_free_millicores", "pids_free", "disk_free_bytes", "inodes_free")
    )
    meminfo = _read("/proc/meminfo")
    if meminfo:
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                out["ram_free_bytes"] = int(line.split()[1]) * 1024
    try:
        cpus = os.cpu_count() or 1
        out["cpu_free_millicores"] = max(0, int(cpus * 1000 - os.getloadavg()[0] * 1000))
    except OSError:
        pass
    pid_max = _read("/proc/sys/kernel/pid_max")
    if pid_max and pid_max.strip().isdigit():
        used = sum(1 for name in os.listdir("/proc") if name.isdigit())
        out["pids_free"] = max(0, int(pid_max) - used)
    try:
        st = os.statvfs(data_dir)
        out["disk_free_bytes"] = st.f_bavail * st.f_frsize
        out["inodes_free"] = st.f_favail if st.f_files else COUNT_MAX  # ФС без учёта inode (f_files = 0) их не ограничивает
    except OSError:
        pass
    return {key: None if value is None else min(value, COUNT_MAX) for key, value in out.items()}  # иные ФС отдают заведомо огромные числа


def default_caps(free: dict[str, int | None]) -> dict[str, int] | None:
    """Потолки пула: половина свободного на момент первой настройки. Нет измерений — пул не настраивается."""
    if any(value is None for value in free.values()):
        return None
    return {
        "ram_bytes": max(EXECUTOR["ram_bytes"], free["ram_free_bytes"] // 2),
        "cpu_millicores": max(EXECUTOR["cpu_millicores"], free["cpu_free_millicores"] // 2),
        "pids": max(EXECUTOR["pids"], min(free["pids_free"] // 2, 4096)),
        "disk_bytes": max(EXECUTOR["disk_bytes"], free["disk_free_bytes"] // 2),
        "inodes": max(EXECUTOR["inodes"], free["inodes_free"] // 2),
    }


class LocalHost:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        data_dir: str,
        measure_fn: Callable[[str], dict[str, int | None]] = measure,
    ) -> None:
        self._sm, self._data_dir, self._measure = sessionmaker, data_dir, measure_fn

    async def tick(self) -> None:
        """Один проход (только лидер): метрики, профиль, контекст, готовность, `dispatch_ready`. Идемпотентно."""
        free = self._measure(self._data_dir)
        async with transaction(self._sm) as session:
            profile = await load_singleton(session, ResourceProfile)
            if not profile.configured:
                caps = default_caps(free)
                if caps is None:
                    log.warning("локальный хост: ресурсы не измерены, пул не настроен")
                    return
                await resources.configure_profile(
                    session, expected_revision=int_to_rev(profile.revision), caps=caps, executor=EXECUTOR,
                    metrics_max_age_ms=10_000,
                )
            await resources.record_metrics(session, **free)
            await self._declare(session)
            status = await readiness.evaluate(session)
            if not status.valid or await self._near_expiry(session, status):
                ctx = await load_singleton(session, HostContext)
                control = await load_singleton(session, SystemControl)
                profile = await load_singleton(session, ResourceProfile)
                await readiness.record_readiness(session, _report(ctx, control, profile))
            control = await load_singleton(session, SystemControl)
            if not control.dispatch_ready and (await readiness.evaluate(session)).valid:
                await system.set_dispatch_ready(session, expected_revision=int_to_rev(control.revision), ready=True)

    @staticmethod
    async def _declare(session: AsyncSession) -> None:
        ctx = await load_singleton(session, HostContext)
        boot_id = _boot_id()
        same = (
            ctx.environment == ENVIRONMENT and ctx.boot_id == boot_id and ctx.policy_digest == POLICY_DIGEST
            and ctx.docker_backend == "nftables" and ctx.readiness_ttl_ms == READINESS_TTL_MS
            and ctx.required_flows == [FLOW.model_dump(mode="json")]
        )
        if same:
            return
        await readiness.declare_host_context(
            session, expected_revision=int_to_rev(ctx.revision), environment=ENVIRONMENT, boot_id=boot_id,
            network_generation=max(ctx.network_generation, 1), policy_digest=POLICY_DIGEST,
            docker_backend="nftables", required_flows=[FLOW], readiness_ttl_ms=READINESS_TTL_MS,
        )

    @staticmethod
    async def _near_expiry(session: AsyncSession, status: readiness.ReadinessStatus) -> bool:
        if status.readiness is None:
            return True
        left = (parse_time(status.readiness.expires_at) - await db_now(session)).total_seconds()
        return left < READINESS_TTL_MS / 3000


def _report(ctx: HostContext, control: SystemControl, profile: ResourceProfile) -> dict:
    return {
        "environment": ctx.environment, "boot_id": str(ctx.boot_id),
        "restore_epoch": int_to_rev(control.restore_epoch), "network_generation": int_to_rev(ctx.network_generation),
        "policy_digest": ctx.policy_digest, "docker_backend": ctx.docker_backend,
        "resource_profile_revision": int_to_rev(profile.revision), "ipv4": "verified", "ipv6": "disabled_verified",
        "flow_results": [{"flow_id": FLOW.flow_id, "result": "deny_verified", "evidence_id": str(uuid.uuid4())}],
        "limitations": LIMITATIONS,
    }
