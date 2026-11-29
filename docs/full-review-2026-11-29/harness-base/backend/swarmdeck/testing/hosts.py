"""Синтетический хост для тестов: объявленный контекст, профиль пула, свежие метрики и действующая готовность сети.

Только локальная среда `test`; доказательство готовности из неё никогда не переносится на VPS.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.resources import HostContext, ResourceProfile
from swarmdeck.services import readiness, resources
from swarmdeck.services.common import load_singleton
from swarmdeck.testing.factories import digest
from swarmdeck.wire.c14_readiness import FlowSpec, NetworkReadiness
from swarmdeck.wire.types import int_to_rev

ENVIRONMENT = "test"
BOOT_ID = uuid.UUID(int=0xB007)
POLICY_DIGEST = digest("test-network-policy")
MIB = 1024 * 1024
GIB = 1024 * MIB

CAPS = {"ram_bytes": 4 * GIB, "cpu_millicores": 4000, "pids": 4096, "disk_bytes": 40 * GIB, "inodes": 1_000_000}
EXECUTOR = {"ram_bytes": 512 * MIB, "cpu_millicores": 1000, "pids": 256, "disk_bytes": 2 * GIB, "inodes": 10_000}
FREE = {
    "ram_free_bytes": 6 * GIB,
    "cpu_free_millicores": 4000,
    "pids_free": 4096,
    "disk_free_bytes": 80 * GIB,
    "inodes_free": 2_000_000,
}

ALLOW = FlowSpec(
    flow_id="api-postgres", source_service="api", destination_ref="postgres", transport="tcp",
    port=5432, address_family="ipv4", purpose="синтетический поток api → postgres", decision="allow",
)
DENY = FlowSpec(
    flow_id="sandbox-internet", source_service="renderer", destination_ref="internet", transport="tcp",
    port=443, address_family="ipv4", purpose="синтетический запрет песочница → интернет", decision="deny",
)
FLOWS = (ALLOW, DENY)

# просторный пул: тесты, которые проверяют не ресурсы, а глубину и ширину дерева задач (границ числа детей нет)
ROOMY_CAPS = {key: value * 64 for key, value in CAPS.items()}
ROOMY_FREE = {key: value * 64 for key, value in FREE.items()}


def report_for(
    ctx: HostContext, control: SystemControl, profile: ResourceProfile, **overrides: Any
) -> dict[str, Any]:
    """Отчёт проверяющего, точно соответствующий объявленному контексту (поля можно переопределить)."""
    report: dict[str, Any] = {
        "environment": ctx.environment,
        "boot_id": str(ctx.boot_id),
        "restore_epoch": int_to_rev(control.restore_epoch),
        "network_generation": int_to_rev(ctx.network_generation),
        "policy_digest": ctx.policy_digest,
        "docker_backend": ctx.docker_backend,
        "resource_profile_revision": int_to_rev(profile.revision),
        "ipv4": "verified",
        "ipv6": "disabled_verified",
        "flow_results": [
            {
                "flow_id": spec["flow_id"],
                "result": "allow_verified" if spec["decision"] == "allow" else "deny_verified",
                "evidence_id": str(uuid.uuid4()),
            }
            for spec in ctx.required_flows
        ],
        "limitations": ["test_environment"],
    }
    report.update(overrides)
    return report


async def prepare_host(
    session: AsyncSession,
    *,
    caps: dict[str, int] | None = None,
    executor: dict[str, int] | None = None,
    metrics_max_age_ms: int = 600_000,
    lease_ttl_ms: int = 600_000,
    readiness_ttl_ms: int = 300_000,
    metrics: dict[str, int | None] | None = None,
    verify: bool = True,
) -> NetworkReadiness | None:
    """Объявляет хост, настраивает пул, пишет свежие метрики и (при `verify`) действующую готовность сети."""
    profile = await load_singleton(session, ResourceProfile)
    await resources.configure_profile(
        session,
        expected_revision=int_to_rev(profile.revision),
        caps=caps or CAPS,
        executor=executor or EXECUTOR,
        metrics_max_age_ms=metrics_max_age_ms,
        lease_ttl_ms=lease_ttl_ms,
    )
    await resources.record_metrics(session, **(FREE if metrics is None else metrics))
    ctx = await load_singleton(session, HostContext)
    await readiness.declare_host_context(
        session,
        expected_revision=int_to_rev(ctx.revision),
        environment=ENVIRONMENT,
        boot_id=BOOT_ID,
        network_generation=1,
        policy_digest=POLICY_DIGEST,
        docker_backend="nftables",
        required_flows=FLOWS,
        readiness_ttl_ms=readiness_ttl_ms,
    )
    if not verify:
        return None
    return await verify_host(session)


async def verify_host(session: AsyncSession, **overrides: Any) -> NetworkReadiness:
    ctx = await load_singleton(session, HostContext)
    control = await load_singleton(session, SystemControl)
    profile = await load_singleton(session, ResourceProfile)
    return await readiness.record_readiness(session, report_for(ctx, control, profile, **overrides))
