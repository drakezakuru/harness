"""DB-only global conductor configuration with owner-bound command receipts.

The existing singleton's updated_at is a persisted, strictly advancing microsecond
revision. All writes go through conductor_bridge.set_settings, including legacy
callers; receipts and configuration commit in the same caller-owned transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.royal import ConductorSettings
from swarmdeck.services import commands, conductor_bridge
from swarmdeck.wire.envelope import CommandResult
from swarmdeck.wire.errors import ErrorCode, SwarmError

COMMAND_KIND = "conductor.model.set"
TARGET_SCOPE = "conductor:global"


async def snapshot(session: AsyncSession) -> dict[str, Any]:
    row = await session.scalar(
        select(ConductorSettings).where(ConductorSettings.id == 1)
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return {
        "model": row.model,
        "fallbacks": [m for m in (row.fallback_models or []) if conductor_bridge.valid_model(m)],
        "revision": str(conductor_bridge.settings_revision(row)),
    }


async def execute(
    session: AsyncSession, *, owner_id: uuid.UUID, command_id: uuid.UUID,
    expected_revision: str, model: str | None, fallbacks: list[str],
    correlation_id: uuid.UUID | None = None,
) -> CommandResult:
    spec = commands.CommandSpec(
        principal_id=owner_id,
        principal_kind=commands.PrincipalKind.owner,
        command_kind=COMMAND_KIND,
        target_scope=TARGET_SCOPE,
        target_id=None,
        command_id=command_id,
        expected_revision=expected_revision,
        payload={"model": model, "fallbacks": fallbacks},
        correlation_id=correlation_id,
    )

    async def apply(s: AsyncSession) -> commands.Outcome:
        await conductor_bridge.set_settings(s, model, fallbacks, expected_revision=expected_revision)
        current = await snapshot(s)
        return commands.Outcome(revision=int(current["revision"]), result=current)

    return await commands.execute(session, spec, apply)
