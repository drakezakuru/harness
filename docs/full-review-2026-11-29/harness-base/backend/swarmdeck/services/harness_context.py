"""Harness admission boundary and persisted execution discriminator (G1-partial)."""

import uuid
from collections.abc import Mapping

from sqlalchemy import select

from dontdo.guards import harness_workspace as guard
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.royal import ChatSession
from swarmdeck.services import roy_nodes, workspace_revisions
from swarmdeck.wire.errors import ErrorCode, SwarmError


def is_harness(params) -> bool:
    # The reserved namespace, even malformed, selects the harness path.
    return isinstance(params, Mapping) and "harness_v1" in params


async def validate(session, *, owner_id, execution="default", server_id=None,
                   chat_session_id=None, workspace_revision=None):
    refs = (server_id, chat_session_id, workspace_revision)
    if execution == "default":
        if any(value is not None for value in refs):
            raise SwarmError(ErrorCode.validation_error)
        return None
    if execution != "harness" or any(value is None for value in refs):
        raise SwarmError(ErrorCode.validation_error)
    try:
        node_id, chat_id = uuid.UUID(str(server_id)), uuid.UUID(str(chat_session_id))
    except (ValueError, TypeError):
        raise SwarmError(ErrorCode.validation_error) from None
    if not isinstance(workspace_revision, str) or not workspace_revision.strip() or len(workspace_revision) > 128:
        raise SwarmError(ErrorCode.validation_error)
    node = await roy_nodes.get_node_profile(session, node_id, owner_id=owner_id)
    registry = guard.parse_registry_ref(workspace_revision) is not None
    if registry and node["enabled"] and node["approval_state"] == "active":
        # Порядок блокировок общий с verify/activate/cleanup: node (S) → chat (S) → upload (S); revision неизменяема и только читается.
        # Состояние узла читается заново под блокировкой: между профилем и ею его могли выключить.
        locked = await session.scalar(select(RoyNode.node_id).where(
            RoyNode.node_id == node_id, RoyNode.owner_id == owner_id, RoyNode.enabled.is_(True),
            RoyNode.approval_state == "active").with_for_update(read=True))
        if locked is None:
            raise SwarmError(ErrorCode.state_conflict)
    chat = await session.scalar(select(ChatSession).where(
        ChatSession.id == chat_id, ChatSession.created_by == owner_id,
    ).with_for_update(read=True))
    if chat is None:
        raise SwarmError(ErrorCode.not_found)
    if not node["enabled"] or node["approval_state"] != "active" or chat.archived_at is not None:
        raise SwarmError(ErrorCode.state_conflict)
    if not registry:
        # Локальный receipt клиента и любая иная строка не ссылаются на реестр: входа нет (поведение stage01).
        raise SwarmError(ErrorCode.unsupported_feature, "harness workspace registry unavailable")
    # Блокировки остаются до конца транзакции создания: ссылка пишется в Task, пока cleanup не может убрать вход.
    revision = await workspace_revisions.lock_active_revision(
        session, owner_id=owner_id, node_id=node_id, ref=workspace_revision)
    return {"execution": "harness", "server_id": str(node_id), "chat_session_id": str(chat_id),
            "workspace_revision": revision.revision_ref}
