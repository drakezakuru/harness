"""Owner receipts for the royal API's database-only operations.

The caller owns the transaction and must commit before responding. These receipts
confirm database changes, not worker execution or physical process shutdown.
Cancellation already uses the receipted ``/api/tasks/{id}/cancel`` command.
External roy_control/agent_registry/claim operations are deliberately not mapped.
"""

from __future__ import annotations

import uuid
from copy import deepcopy
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import commands, royal_extras, swarm_ops, tasks
from swarmdeck.services.harness_context import is_harness
from swarmdeck.wire.canonical import strict_json_loads
from swarmdeck.wire.envelope import CommandEnvelope, CommandResult, parse_command_envelope
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

_ACTION_FIELDS = {
    "role.launch": ({"role", "goal"}, {"important"}),
    "task.replay": ({"task_id", "model"}, set()),
    "task.pause_branch": ({"task_id"}, set()),
    "task.resume_branch": ({"task_id"}, set()),
    "finding.task": ({"finding_id"}, {"role"}),
}


def _invalid(field: str) -> SwarmError:
    return SwarmError(
        ErrorCode.validation_error,
        field_errors=[FieldError(field=field, code="invalid")],
    )


def parse_request(
    raw: bytes, model: type[BaseModel], *, path_field: str, optional: bool = False,
) -> tuple[CommandEnvelope | None, BaseModel]:
    """Additive transport: strict envelope or legacy payload, never a mixture.

    Path fields are server-owned and forbidden in either submitted payload.
    Envelope payloads remain unnormalized for receipt hashing; the parsed model
    supplies defaults only for the legacy path.
    """
    try:
        data = {} if optional and not raw else strict_json_loads(raw)
    except ValueError as exc:
        raise _invalid("payload") from exc
    if not isinstance(data, dict):
        raise _invalid("payload")
    envelope = None
    if data.keys() & {"schema_version", "command_id", "expected_revision", "payload"}:
        envelope = parse_command_envelope(data)
        if envelope.expected_revision is not None:
            raise _invalid("expected_revision")
        data = envelope.payload
    if path_field in data:
        raise _invalid(path_field)
    try:
        parsed = model.model_validate(data)
    except ValidationError as exc:
        raise _invalid("payload") from exc
    return envelope, parsed


def _id(payload: dict[str, Any], field: str) -> uuid.UUID:
    value = payload[field]
    if not isinstance(value, str):
        raise _invalid(field)
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise _invalid(field) from exc


async def dispatch(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    command_id: uuid.UUID,
    action: str,
    payload: dict[str, Any],
    correlation_id: uuid.UUID | None = None,
) -> CommandResult:
    """Execute one explicit DB operation using the existing owner command ledger.

    ``owner_id`` is authenticated server context, never a body field. Route path
    identifiers must be merged into ``payload`` by the caller, not overridden by
    the client. The full payload (including target) and action are hash-bound;
    exact retries return the stored result even if the target has since changed.
    Use the existing GET /api/commands/{command_id} after a lost response.
    """
    if action not in _ACTION_FIELDS:
        raise SwarmError(ErrorCode.unsupported_feature)
    if not isinstance(payload, dict):
        raise _invalid("payload")
    body = deepcopy(payload)
    spec = commands.CommandSpec(
        principal_id=owner_id,
        principal_kind=commands.PrincipalKind.owner,
        command_kind=f"roy.{action}",
        target_scope="roy:operations",
        command_id=command_id,
        expected_revision=None,
        target_id=None,
        payload=body,
        correlation_id=correlation_id,
    )

    async def handle(s: AsyncSession) -> commands.Outcome:
        required, optional = _ACTION_FIELDS[action]
        if not required <= body.keys() or body.keys() - required - optional:
            raise _invalid("payload")
        if "role" in body and not isinstance(body["role"], str):
            raise _invalid("role")

        if action == "role.launch":
            if not isinstance(body["goal"], str):
                raise _invalid("goal")
            if type(body.get("important", False)) is not bool:
                raise _invalid("important")
            result = await swarm_ops.launch_role(
                s, owner_id, body["role"], body["goal"], body.get("important", False),
            )
            entity_id = uuid.UUID(result["task_id"])
        elif action == "finding.task":
            finding_id = _id(body, "finding_id")
            # The service locks the finding for both receipted and legacy callers.
            result = await royal_extras.finding_to_task(
                s, owner_id, finding_id, body.get("role", "researcher"),
            )
            entity_id = uuid.UUID(result["task_id"])
        else:
            task_id = _id(body, "task_id")
            task = await tasks.require_owner(s, task_id, owner_id)
            if action == "task.replay":
                # Match the existing royal route: copying a harness context is not replay.
                if is_harness(task.params):
                    raise SwarmError(ErrorCode.unsupported_feature)
                result = await swarm_ops.replay_task(s, owner_id, task_id, body["model"])
                entity_id = uuid.UUID(result["task_id"])
            elif action == "task.pause_branch":
                result = await swarm_ops.pause_branch(s, task_id)
                entity_id = task_id
            else:  # task.resume_branch; no dynamic service/function dispatch
                result = await swarm_ops.resume_branch(s, task_id)
                entity_id = task_id
        return commands.Outcome(entity_type="task", entity_id=entity_id, result=result)

    return await commands.execute(session, spec, handle)
