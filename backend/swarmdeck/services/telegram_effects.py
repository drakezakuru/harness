"""Typed attachment, forwarding and owner reconciliation workflows using central C05."""
import uuid

from sqlalchemy import select

from swarmdeck.core.models.telegram import TelegramEffect, TelegramMessage, TelegramRegistry
from swarmdeck.services import telegram as svc
from swarmdeck.services.artifacts import get_artifact_meta
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError


async def preview_attachment(session, owner_id, data: dto.AttachmentInput):
    ctl = await svc.control(session, dispatch=True)
    _, target, topic = await svc.route(session, owner_id, data.bot_id, data.target_id, data.topic_id)
    artifact = await get_artifact_meta(session, owner_id=owner_id, artifact_id=data.artifact_id)
    supported = {"image/png": ("sendPhoto", "photo"), "image/jpeg": ("sendPhoto", "photo"),
                 "video/mp4": ("sendVideo", "video"), "audio/ogg": ("sendVoice", "voice"),
                 "audio/mpeg": ("sendAudio", "audio")}
    if artifact.mime_type not in supported or artifact.classification.value == "secret":
        raise SwarmError(ErrorCode.unsupported_feature)
    method, field = supported[artifact.mime_type]
    payload = {"method": method, "chat_id": target.remote_id, "caption": data.caption,
               "attachment": {"artifact_id": str(data.artifact_id), "digest": artifact.content_digest,
                              "field": field, "mime_type": artifact.mime_type}}
    if topic:
        payload["message_thread_id"] = int(topic.remote_id)
    pins = await svc.binding(session, owner_id, data.bot_id, data.target_id, data.topic_id)
    pins["attachment_digest"] = artifact.content_digest
    return await unique_preview(session, owner_id, data.bot_id, data.target_id, "attachment", payload, pins, ctl)


async def unique_preview(session, owner_id, bot_id, target_id, kind, payload, pins, ctl):
    key = svc.digest({"payload": payload, "binding": pins})
    pins = {**pins, "logical_key": key}
    existing = await session.scalar(select(TelegramEffect).where(TelegramEffect.owner_id == owner_id,
        TelegramEffect.binding["logical_key"].astext == key,
        TelegramEffect.state.in_(("preview", "queued", "dispatched", "sent", "unknown"))))
    return existing or await svc.create_preview(session, owner_id, bot_id, target_id, kind, payload, pins, ctl)


async def preview_forward(session, owner_id, data: dto.ForwardInput):
    ctl = await svc.control(session, dispatch=True)
    _, target, topic = await svc.route(session, owner_id, data.bot_id, data.target_id, data.topic_id)
    source = await svc.owned(session, TelegramRegistry, data.source_id, owner_id, lock=True)
    if source.kind != "source" or not source.enabled or source.parent_id != data.bot_id or not source.remote_id:
        raise SwarmError(ErrorCode.validation_error)
    messages = list(await session.scalars(select(TelegramMessage).where(
        TelegramMessage.source_id == source.id, TelegramMessage.remote_id.in_([str(i) for i in data.message_ids]))))
    if len(messages) != len(data.message_ids) or any(m.metrics.get("credentials_in_post") for m in messages):
        raise SwarmError(ErrorCode.validation_error)
    groups = {m.metrics.get("grouped_id") for m in messages}
    if len(messages) > 1 and (len(groups) != 1 or None in groups):
        raise SwarmError(ErrorCode.validation_error)
    if len(messages) > 1:
        all_group = list(await session.scalars(select(TelegramMessage).where(
            TelegramMessage.source_id == source.id, TelegramMessage.metrics["grouped_id"].astext == str(next(iter(groups))))))
        if {m.remote_id for m in all_group} != {m.remote_id for m in messages}:
            raise SwarmError(ErrorCode.validation_error)
    payload = {"method": "forwardMessages", "chat_id": target.remote_id,
               "from_chat_id": source.remote_id, "message_ids": sorted(data.message_ids)}
    if topic:
        payload["message_thread_id"] = int(topic.remote_id)
    pins = await svc.binding(session, owner_id, data.bot_id, data.target_id, data.topic_id)
    pins.update({"source_id": str(source.id), "source_revision": source.revision,
                 "message_hashes": {m.remote_id: m.content_hash for m in messages}})
    return await unique_preview(session, owner_id, data.bot_id, data.target_id, "forward", payload, pins, ctl)


async def reconcile(session, owner_id, effect_id, data: dto.ReconcileInput):
    await svc.control(session)
    row = await svc.owned(session, TelegramEffect, effect_id, owner_id, lock=True)
    svc.require_revision(row, data.expected_revision)
    if row.state != "unknown":
        raise SwarmError(ErrorCode.state_conflict)
    evidence = await get_artifact_meta(session, owner_id=owner_id, artifact_id=data.evidence_artifact_id)
    if evidence.classification.value == "secret":
        raise SwarmError(ErrorCode.validation_error)
    svc.checked(data.notes)
    from swarmdeck.core.models.telegram_runtime import TelegramReconciliation
    record = TelegramReconciliation(id=uuid.uuid4(), owner_id=owner_id, effect_id=row.id,
        outcome=data.outcome, notes=data.notes, evidence_artifact_id=data.evidence_artifact_id,
        remote_message_ids=data.remote_message_ids)
    session.add(record)
    row.state = "sent" if data.outcome == "sent" else "failed"
    row.remote_message_id = ",".join(str(i) for i in data.remote_message_ids) or None
    row.revision += 1
    await session.flush()
    await svc.emit(session, row, "telegram.effect_reconciled")
    return row
