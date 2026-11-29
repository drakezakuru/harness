"""Node-only recovery/steer surface for the roy worker (P11, P20).

The worker uses these routes after a restart to distinguish a live job with a lease
(adopt) from a real orphan, and to collect owner steer into `steer.jsonl` in the
agent directory. Existing `task_overrides` is reused as the source of truth; this
module only reads/drains it for roy bash agents.

Auto-discovered by `swarmdeck.api.discovery` (a module in `api/routes/` with
`router`), so `api/app.py` is not edited.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request

from swarmdeck.api.app import sessionmaker_of
from swarmdeck.api.auth import bearer_token
from swarmdeck.core.db import transaction
from swarmdeck.roy_control import nodes, queue
from swarmdeck.services import steering
from swarmdeck.wire.errors import ErrorCode, SwarmError

router = APIRouter(prefix="/api/roy")


async def _node_of(request: Request) -> nodes.NodeContext:
    token = bearer_token(request)
    async with transaction(sessionmaker_of(request)) as session:
        return await nodes.authenticate(session, token)


@router.get("/node/jobs")
async def node_jobs(
    request: Request,
    node: nodes.NodeContext = Depends(_node_of),
) -> dict[str, Any]:
    """Active leases of this node — the worker adopts these after a restart."""
    async with transaction(sessionmaker_of(request)) as session:
        items = await queue.list_jobs(session, node_id=node.node_id, limit=500)
    active = [item for item in items if item.get("state") in queue.ACTIVE_STATES]
    return {"schema_version": "0.2", "items": active}


@router.get("/node/jobs/{job_id}/steer")
async def node_steer(
    request: Request,
    job_id: uuid.UUID,
    node: nodes.NodeContext = Depends(_node_of),
) -> dict[str, Any]:
    """Drain pending owner steer for a job claimed by this node.

    `steering.take_pending` marks overrides consumed exactly once, so a steer is
    delivered to the worker once. `task_overrides` itself is not modified.
    """
    async with transaction(sessionmaker_of(request)) as session:
        job = await queue.get_job(session, job_id)
        if job.get("claimed_by_node_id") != str(node.node_id):
            raise SwarmError(ErrorCode.forbidden)
        text = await steering.take_pending(session, job_id)
    return {"schema_version": "0.2", "steer": text}