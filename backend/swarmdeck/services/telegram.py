"""Telegram registry and editorial workflows. Transactions belong to the caller."""

from __future__ import annotations

import hashlib
import re
import uuid
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards import telegram as guards
from dontdo.guards.base import GuardViolation
from swarmdeck.core.models.core import AgentRun, LeaderLease, SystemControl, Task, TaskHold
from swarmdeck.core.models.credentials import CredentialRow
from swarmdeck.core.models.telegram import (
    TelegramAssignment,
    TelegramBrokerLease,
    TelegramChatContext,
    TelegramDraft,
    TelegramDraftVersion,
    TelegramEffect,
    TelegramMediaJob,
    TelegramMessage,
    TelegramRegistry,
    TelegramReview,
)
from swarmdeck.services import approvals, collectors, events
from swarmdeck.services.telegram_digest import build_digest, channel_report
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.canonical import canonical_json
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard


def checked(values) -> None:
    try:
        guards.metadata(values)
    except GuardViolation as exc:
        raise error_from_guard(exc) from None


def digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value)).hexdigest()


async def clock(session: AsyncSession) -> datetime:
    return await session.scalar(select(func.clock_timestamp()))


async def control(session: AsyncSession, *, dispatch: bool = False) -> SystemControl:
    row = await session.get(SystemControl, 1, with_for_update=True, populate_existing=True)
    if row is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    if dispatch and (row.paused or row.restore_id is not None):
        raise SwarmError(ErrorCode.system_paused)
    return row


async def owned(session, model, id, owner_id, *, lock=False):
    row = await session.get(model, id, with_for_update=lock, populate_existing=True)
    if row is None or row.owner_id != owner_id:
        raise SwarmError(ErrorCode.not_found)
    return row


def require_revision(row, revision: int) -> None:
    if row.revision != revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=str(row.revision))


async def emit(session, row, event_type: str) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type=event_type,
            entity_type="telegram",
            entity_id=row.id,
            entity_revision=row.revision,
            correlation_id=uuid.uuid4(),
            payload={},
        ),
    )


async def register(
    session: AsyncSession, owner_id: uuid.UUID, data: dto.RegistryInput
) -> TelegramRegistry:
    checked(data.model_dump(mode="json"))
    if data.kind in {dto.RegistryKind.bot, dto.RegistryKind.account}:
        if data.credential_id is not None:
            credential = await session.get(CredentialRow, data.credential_id)
            if credential is None or credential.zone != "owner":
                raise SwarmError(ErrorCode.not_found)
            if data.kind == dto.RegistryKind.bot and credential.kind != "api_key":
                raise SwarmError(ErrorCode.validation_error)
    elif data.credential_id is not None:
        raise SwarmError(ErrorCode.validation_error)
    if data.parent_id is not None:
        parent = await owned(session, TelegramRegistry, data.parent_id, owner_id)
        expected = {"topic": {"entity"}, "source": {"account", "bot"}, "entity": {"bot", "account"}}
        if parent.kind not in expected.get(data.kind.value, set()):
            raise SwarmError(ErrorCode.validation_error)
    elif data.kind in {dto.RegistryKind.topic, dto.RegistryKind.source}:
        raise SwarmError(ErrorCode.validation_error)
    if data.kind == dto.RegistryKind.topic and (
        not data.remote_id or not data.remote_id.isdecimal()
    ):
        raise SwarmError(ErrorCode.validation_error)
    validate_settings(data.kind.value, data.settings)
    row = TelegramRegistry(id=uuid.uuid4(), owner_id=owner_id, **data.model_dump(mode="python"))
    row.kind = data.kind.value
    session.add(row)
    await session.flush()
    if row.kind == "source":
        await collectors.register_source(session, str(row.id), "telegram")
    await emit(session, row, "telegram.registry_created")
    return row


def validate_settings(kind: str, settings: dict) -> None:
    checked(settings)
    if kind == "bot" and "persona" in settings:
        persona = dto.Persona.model_validate(settings["persona"])
        try:
            ZoneInfo(persona.timezone)
        except ZoneInfoNotFoundError:
            raise SwarmError(ErrorCode.validation_error) from None
    allowed = {
        "bot": {"username", "persona"},
        "account": {"protected_file_ref", "authorization_status"},
        "entity": {"type", "owned", "rubric_topics"},
        "topic": {"rubric"},
        "source": {"mode", "keywords", "hot_reactions", "poll_seconds"},
    }
    if set(settings) - allowed[kind]:
        raise SwarmError(ErrorCode.validation_error)
    if kind == "source" and settings.get("mode", "watch") not in {
        "watch",
        "competitor",
        "own",
        "discovery",
        "feed",
    }:
        raise SwarmError(ErrorCode.validation_error)
    if kind == "source":
        keywords = settings.get("keywords", [])
        if (
            not isinstance(keywords, list)
            or len(keywords) > 50
            or any(not isinstance(k, str) or not 1 <= len(k) <= 100 for k in keywords)
        ):
            raise SwarmError(ErrorCode.validation_error)
        for key, low, high in (("hot_reactions", 0, 1000000), ("poll_seconds", 10, 86400)):
            if key in settings and (
                type(settings[key]) is not int or not low <= settings[key] <= high
            ):
                raise SwarmError(ErrorCode.validation_error)


async def patch_registry(session, owner_id, id, revision, *, enabled=None, settings=None):
    await control(session)
    row = await owned(session, TelegramRegistry, id, owner_id, lock=True)
    require_revision(row, revision)
    if enabled is not None:
        row.enabled = enabled
    if settings is not None:
        validate_settings(row.kind, settings)
        row.settings = settings
    row.revision += 1
    await session.flush()
    await emit(session, row, "telegram.registry_changed")
    return row


async def assign(session, owner_id, data: dto.AssignmentInput):
    ctl = await control(session, dispatch=True)
    task = await session.get(Task, data.task_id)
    if task is None or task.created_by != owner_id:
        raise SwarmError(ErrorCode.not_found)
    bot = await owned(session, TelegramRegistry, data.bot_id, owner_id)
    if bot.kind not in {"bot", "account"}:
        raise SwarmError(ErrorCode.validation_error)
    try:
        for action in data.actions:
            guards.require_owner_account_read(bot.kind, action)
    except GuardViolation as exc:
        raise error_from_guard(exc) from None
    for id in data.targets:
        target = await owned(session, TelegramRegistry, id, owner_id)
        if target.parent_id != bot.id or target.kind not in {"entity", "source"}:
            raise SwarmError(ErrorCode.validation_error)
    row = TelegramAssignment(
        id=uuid.uuid4(),
        owner_id=owner_id,
        task_id=data.task_id,
        bot_id=data.bot_id,
        targets=[str(x) for x in data.targets],
        actions=data.actions,
        stop_epoch=ctl.stop_epoch,
        restore_epoch=ctl.restore_epoch,
    )
    session.add(row)
    await session.flush()
    await emit(session, row, "telegram.assignment_created")
    return row


async def revoke_assignment(session, owner_id, id, revision):
    await control(session)
    row = await owned(session, TelegramAssignment, id, owner_id, lock=True)
    require_revision(row, revision)
    row.revoked = True
    row.revision += 1
    await session.flush()
    await emit(session, row, "telegram.assignment_revoked")
    return row


async def _active_run_locked(session, ctl, task, run_id, now):
    """Тот же набор условий, что и каноническая `leases._authorize_run_locked`, без run-токена.

    Действие Telegram авторизуется не промптом и не «задачей вообще», а конкретным живым запуском:
    удержание задачи, готовность диспетчеризации и живой лизинг лидера — часть этого решения.
    """
    run = await session.get(AgentRun, run_id, populate_existing=True)
    if (
        run is None
        or run.task_id != task.id
        or run.run_id != task.active_run_id
        or run.status != "running"
        or run.lease_state != "active"
        or run.expires_at <= now
        or run.run_epoch != task.run_epoch
        or run.stop_epoch != ctl.stop_epoch
        or run.restore_epoch != ctl.restore_epoch
        or not ctl.dispatch_ready
    ):
        return None
    held = await session.scalar(
        select(func.count()).select_from(TaskHold).where(TaskHold.task_id == task.id)
    )
    if held:
        return None
    leader = await session.scalar(
        select(LeaderLease).where(
            LeaderLease.name == "orchestrator",
            LeaderLease.holder_id == run.holder_id,
            LeaderLease.leader_epoch == run.leader_epoch,
            LeaderLease.expires_at > now,
        )
    )
    return run if leader is not None else None


async def authorize_task(session, owner_id, task_id, bot_id, target_id, action, *, run_id=None):
    ctl = await control(session, dispatch=True)
    now = await clock(session)
    task = await session.get(Task, task_id, populate_existing=True)
    if task is None or task.created_by != owner_id or task.state not in {"running", "starting"}:
        raise SwarmError(ErrorCode.stale_run)
    active = (
        await _active_run_locked(session, ctl, task, run_id or task.active_run_id, now) is not None
    )
    rows = list(
        await session.scalars(
            select(TelegramAssignment)
            .where(
                TelegramAssignment.owner_id == owner_id,
                TelegramAssignment.task_id == task_id,
                TelegramAssignment.bot_id == bot_id,
                TelegramAssignment.revoked.is_(False),
            )
            .with_for_update()
        )
    )
    matching = [
        a
        for a in rows
        if action in a.actions
        and str(target_id) in a.targets
        and a.stop_epoch == ctl.stop_epoch
        and a.restore_epoch == ctl.restore_epoch
    ]
    try:
        guards.require_assignment(
            active=active and bool(matching),
            action=action,
            actions=matching[0].actions if matching else [],
            target=str(target_id),
            targets=matching[0].targets if matching else [],
        )
    except GuardViolation as exc:
        raise error_from_guard(exc) from None
    return matching[0]


async def route(session, owner_id, bot_id, target_id, topic_id=None, *, enabled=False):
    bot = await owned(session, TelegramRegistry, bot_id, owner_id, lock=True)
    target = await owned(session, TelegramRegistry, target_id, owner_id, lock=True)
    if bot.kind != "bot" or target.kind != "entity" or target.parent_id != bot.id:
        raise SwarmError(ErrorCode.validation_error)
    if not target.remote_id or not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{5,32}", target.remote_id):
        raise SwarmError(ErrorCode.validation_error)
    if enabled and (not bot.enabled or not target.enabled):
        raise SwarmError(ErrorCode.state_conflict)
    topic = None
    if topic_id:
        topic = await owned(session, TelegramRegistry, topic_id, owner_id, lock=True)
        if topic.kind != "topic" or topic.parent_id != target.id or (enabled and not topic.enabled):
            raise SwarmError(ErrorCode.validation_error)
    return bot, target, topic


def quality(text: str, rubric: str, signature: str) -> dict:
    checked(text)
    lines = [x.strip() for x in text.strip().splitlines() if x.strip()]
    failures = []
    if not lines or lines[-1] != signature:
        failures.append("signature")
    if rubric not in dto.RUBRICS or len(lines) < 2 or lines[-2] != rubric:
        failures.append("rubric")
    body = "\n".join(lines[:-2])
    if not 200 <= len(body) <= 1500:
        failures.append("body_length")
    warnings = []
    if not 350 <= len(body) <= 900:
        warnings.append("style_length")
    if not re.search(r"\?|напиш|сохран|коммент|проверь|голосуй", " ".join(lines[-4:-2]), re.I):
        warnings.append("cta")
    if re.search(r"\d+%|\$\s?\d", body) and not (
        "[ФАКТ?]" in body or "[проверено]" in body.lower()
    ):
        warnings.append("fact_check")
    return {
        "passed": not failures,
        "failures": failures,
        "warnings": warnings,
        "body_chars": len(body),
    }


async def create_draft(session, owner_id, data: dto.DraftInput):
    await route(session, owner_id, data.bot_id, data.target_id, data.topic_id)
    checked(data.model_dump(mode="json"))
    if data.task_id:
        task = await session.get(Task, data.task_id)
        if task is None or task.created_by != owner_id:
            raise SwarmError(ErrorCode.not_found)
    row = TelegramDraft(
        id=uuid.uuid4(),
        owner_id=owner_id,
        bot_id=data.bot_id,
        target_id=data.target_id,
        topic_id=data.topic_id,
        task_id=data.task_id,
        rubric=data.rubric,
        signature=data.signature,
        revision=1,
        status="draft",
    )
    session.add(row)
    await session.flush()
    session.add(
        TelegramDraftVersion(
            draft_id=row.id,
            revision=1,
            body=data.text,
            provenance=data.provenance,
            quality=quality(data.text, data.rubric, data.signature),
        )
    )
    await session.flush()
    await emit(session, row, "telegram.draft_created")
    return row


async def edit_draft(session, owner_id, id, data: dto.DraftEdit):
    await control(session)
    row = await owned(session, TelegramDraft, id, owner_id, lock=True)
    require_revision(row, data.expected_revision)
    checked(data.model_dump(mode="json"))
    row.revision += 1
    row.status = "draft"
    session.add(
        TelegramDraftVersion(
            draft_id=id,
            revision=row.revision,
            body=data.text,
            provenance=data.provenance,
            quality=quality(data.text, row.rubric, row.signature),
        )
    )
    await session.flush()
    await emit(session, row, "telegram.draft_changed")
    return row


async def review_draft(session, owner_id, id, data: dto.ReviewInput):
    await control(session)
    row = await owned(session, TelegramDraft, id, owner_id, lock=True)
    require_revision(row, data.expected_revision)
    checked(data.notes)
    if data.reviewer_task_id:
        reviewer = await session.get(Task, data.reviewer_task_id)
        if (
            reviewer is None
            or reviewer.created_by != owner_id
            or reviewer.role != "reviewer"
            or reviewer.id == row.task_id
        ):
            raise SwarmError(ErrorCode.validation_error)
    version = await session.get(TelegramDraftVersion, (id, row.revision))
    if data.verdict == "accepted" and not version.quality["passed"]:
        raise SwarmError(ErrorCode.state_conflict)
    session.add(
        TelegramReview(
            id=uuid.uuid4(),
            draft_id=id,
            draft_revision=row.revision,
            reviewer_task_id=data.reviewer_task_id,
            verdict=data.verdict,
            notes=data.notes,
        )
    )
    row.status = data.verdict
    await session.flush()
    await emit(session, row, "telegram.draft_reviewed")
    return row


async def binding(session, owner_id, bot_id, target_id, topic_id=None):
    bot, target, topic = await route(session, owner_id, bot_id, target_id, topic_id)
    cred = await session.get(CredentialRow, bot.credential_id) if bot.credential_id else None
    return {
        "bot_id": str(bot.id),
        "bot_revision": bot.revision,
        "credential_id": str(bot.credential_id) if bot.credential_id else None,
        "credential_revision": cred.revision if cred else None,
        "secret_version": cred.secret_version if cred else None,
        "target_id": str(target.id),
        "target_revision": target.revision,
        "topic_id": str(topic.id) if topic else None,
        "topic_revision": topic.revision if topic else None,
    }


async def preview_publish(session, owner_id, id, revision):
    ctl = await control(session, dispatch=True)
    draft = await owned(session, TelegramDraft, id, owner_id, lock=True)
    require_revision(draft, revision)
    if draft.status != "accepted":
        raise SwarmError(ErrorCode.state_conflict)
    version = await session.get(TelegramDraftVersion, (id, revision))
    if not version.quality["passed"]:
        raise SwarmError(ErrorCode.state_conflict)
    _, target, topic = await route(session, owner_id, draft.bot_id, draft.target_id, draft.topic_id)
    payload = {"method": "sendMessage", "chat_id": target.remote_id, "text": version.body}
    if topic:
        payload["message_thread_id"] = int(topic.remote_id)
    pins = await binding(session, owner_id, draft.bot_id, draft.target_id, draft.topic_id)
    existing = await session.scalar(
        select(TelegramEffect).where(
            TelegramEffect.draft_id == id,
            TelegramEffect.draft_revision == revision,
            TelegramEffect.state.in_(("preview", "queued", "dispatched", "sent", "unknown")),
        )
    )
    if existing is not None:
        return existing
    unresolved = await session.scalar(
        select(TelegramEffect.id).where(
            TelegramEffect.owner_id == owner_id,
            TelegramEffect.draft_id == id,
            TelegramEffect.draft_revision != revision,
            TelegramEffect.state.in_(("dispatched", "unknown")),
        ).limit(1)
    )
    if unresolved is not None:
        # Прошлая отправка того же логического черновика не подтверждена: сначала сверка владельцем,
        # иначе новая версия уйдёт вторым сообщением (→ п. B30).
        raise SwarmError(ErrorCode.state_conflict)
    pins.update({"draft_revision": revision, "body_hash": digest({"text": version.body})})
    if draft.task_id:
        task = await session.get(Task, draft.task_id, populate_existing=True)
        assignment = await authorize_task(
            session, owner_id, draft.task_id, draft.bot_id, draft.target_id, "publish"
        )
        pins.update(
            {
                "task_id": str(draft.task_id),
                "assignment_id": str(assignment.id),
                "assignment_revision": assignment.revision,
                # Полномочие выдано конкретному запуску: смена active_run_id его не наследует.
                "origin_run_id": str(task.active_run_id),
                "origin_run_epoch": task.run_epoch,
            }
        )
    return await create_preview(
        session,
        owner_id,
        draft.bot_id,
        draft.target_id,
        "publish",
        payload,
        pins,
        ctl,
        draft_id=id,
        draft_revision=revision,
    )


async def create_preview(session, owner_id, bot_id, target_id, kind, payload, pins, ctl, **kwargs):
    checked(payload)
    row = TelegramEffect(
        id=uuid.uuid4(),
        owner_id=owner_id,
        bot_id=bot_id,
        target_id=target_id,
        kind=kind,
        payload=payload,
        binding=pins,
        stop_epoch=ctl.stop_epoch,
        restore_epoch=ctl.restore_epoch,
        state="preview",
        revision=1,
        **kwargs,
    )
    session.add(row)
    await session.flush()
    target = action_target(row)
    approval = await approvals.create_approval(
        session, owner_id=owner_id, target=target, ttl=timedelta(days=7)
    )
    row.approval_id = approval.approval_id
    await session.flush()
    await emit(session, row, "telegram.effect_previewed")
    return row


def action_target(row):
    kind = (
        ApprovalKind.telegram_configure
        if row.kind == "configure"
        else ApprovalKind.telegram_publish
    )
    return approvals.ActionTarget(
        kind,
        row.id,
        1,
        approvals.hash_action(kind, row.id, 1, {"binding": row.binding, "payload": row.payload}),
    )


async def current_effect(session, row):
    topic_id = uuid.UUID(row.binding["topic_id"]) if row.binding.get("topic_id") else None
    current = await binding(session, row.owner_id, row.bot_id, row.target_id, topic_id)
    if any(current.get(k) != v for k, v in row.binding.items() if k in current):
        return False
    if row.draft_id:
        draft = await session.get(TelegramDraft, row.draft_id, populate_existing=True)
        if draft is None or draft.revision != row.draft_revision or draft.status != "accepted":
            return False
        version = await session.get(TelegramDraftVersion, (draft.id, draft.revision))
        if (
            version is None
            or digest({"text": version.body}) != row.binding.get("body_hash")
            or row.payload.get("text") != version.body
        ):
            return False
    if row.binding.get("assignment_id"):
        origin = row.binding.get("origin_run_id")
        try:
            assignment = await authorize_task(
                session,
                row.owner_id,
                uuid.UUID(row.binding["task_id"]),
                row.bot_id,
                row.target_id,
                row.binding.get("assignment_action", "publish"),
                run_id=uuid.UUID(origin) if origin else None,
            )
        except SwarmError:
            return False
        if (
            str(assignment.id) != row.binding["assignment_id"]
            or assignment.revision != row.binding["assignment_revision"]
        ):
            return False
        # Запуск, выдавший полномочие, должен остаться тем же: новый запуск его не наследует.
        if origin is not None:
            task = await session.get(
                Task, uuid.UUID(row.binding["task_id"]), populate_existing=True
            )
            if (
                task is None
                or str(task.active_run_id) != origin
                or task.run_epoch != row.binding.get("origin_run_epoch")
            ):
                return False
    return True


async def queue_effect(session, owner_id, id, data: dto.QueueInput):
    ctl = await control(session, dispatch=True)
    row = await owned(session, TelegramEffect, id, owner_id, lock=True)
    if row.state == "queued" and row.approval_id == data.approval_id:
        return row
    require_revision(row, data.expected_revision)
    if (
        row.state != "preview"
        or row.approval_id != data.approval_id
        or not await current_effect(session, row)
    ):
        raise SwarmError(ErrorCode.state_conflict)
    approval = await approvals.get_approval(
        session, owner_id=owner_id, approval_id=data.approval_id
    )
    if approval.status.value != "approved":
        raise SwarmError(ErrorCode.approval_required)
    now = await clock(session)
    when = data.scheduled_at or now
    if when.tzinfo is None or when < now - timedelta(seconds=5):
        raise SwarmError(ErrorCode.validation_error)
    if when >= datetime.fromisoformat(approval.expires_at.replace("Z", "+00:00")):
        raise SwarmError(ErrorCode.approval_required)
    row.scheduled_at = when
    row.stop_epoch, row.restore_epoch = ctl.stop_epoch, ctl.restore_epoch
    row.state = "queued"
    row.revision += 1
    await session.flush()
    await emit(session, row, "telegram.effect_queued")
    return row


async def cancel_effect(session, owner_id, id, revision):
    await control(session)
    row = await owned(session, TelegramEffect, id, owner_id, lock=True)
    require_revision(row, revision)
    if row.state not in {"preview", "queued"}:
        raise SwarmError(ErrorCode.state_conflict)
    row.state = "cancelled"
    row.revision += 1
    await session.flush()
    await emit(session, row, "telegram.effect_cancelled")
    return row


async def acquire_broker(session, credential_id, holder_id, *, ttl=timedelta(seconds=90)):
    ctl = await control(session, dispatch=True)
    if not timedelta(seconds=5) <= ttl <= timedelta(minutes=5):
        raise SwarmError(ErrorCode.validation_error)
    now = await clock(session)
    await session.execute(
        insert(TelegramBrokerLease)
        .values(
            credential_id=credential_id,
            holder_id=holder_id,
            epoch=0,
            expires_at=now,
            stop_epoch=ctl.stop_epoch,
            restore_epoch=ctl.restore_epoch,
        )
        .on_conflict_do_nothing()
    )
    lease = await session.get(
        TelegramBrokerLease, credential_id, with_for_update=True, populate_existing=True
    )
    if lease.expires_at > now and lease.holder_id != holder_id:
        raise SwarmError(ErrorCode.resource_wait)
    if (
        lease.expires_at <= now
        or lease.holder_id != holder_id
        or lease.stop_epoch != ctl.stop_epoch
        or lease.restore_epoch != ctl.restore_epoch
    ):
        lease.epoch += 1
    lease.holder_id = holder_id
    lease.expires_at = now + ttl
    lease.stop_epoch, lease.restore_epoch = ctl.stop_epoch, ctl.restore_epoch
    await session.flush()
    return lease


async def require_broker(session, credential_id, holder_id, epoch):
    ctl = await control(session, dispatch=True)
    lease = await session.get(
        TelegramBrokerLease, credential_id, with_for_update=True, populate_existing=True
    )
    if (
        lease is None
        or lease.holder_id != holder_id
        or lease.epoch != epoch
        or lease.expires_at <= await clock(session)
        or lease.stop_epoch != ctl.stop_epoch
        or lease.restore_epoch != ctl.restore_epoch
    ):
        raise SwarmError(ErrorCode.stale_run)
    return lease


_INFRA_FIELDS = {
    "setMyCommands": {"commands", "language_code"},
    "setMyDescription": {"description", "language_code"},
    "setMyShortDescription": {"short_description", "language_code"},
    "setChatTitle": {"title"},
    "setChatDescription": {"description"},
    "createForumTopic": {"name", "icon_color", "icon_custom_emoji_id"},
    "editForumTopic": {"message_thread_id", "name", "icon_custom_emoji_id"},
    "closeForumTopic": {"message_thread_id"},
    "reopenForumTopic": {"message_thread_id"},
    "createNewStickerSet": {
        "user_id",
        "name",
        "title",
        "stickers",
        "sticker_type",
        "needs_repainting",
    },
    "addStickerToSet": {"user_id", "name", "sticker"},
    "setChatPhoto": {"photo"},
}


async def preview_infrastructure(session, owner_id, data: dto.InfrastructureInput):
    ctl = await control(session, dispatch=True)
    _, target, _ = await route(session, owner_id, data.bot_id, data.target_id)
    checked(data.parameters)
    allowed = _INFRA_FIELDS[data.action]
    if set(data.parameters) - allowed or not data.parameters:
        raise SwarmError(ErrorCode.validation_error)
    required = {
        "setMyCommands": {"commands"},
        "setMyDescription": {"description"},
        "setMyShortDescription": {"short_description"},
        "setChatTitle": {"title"},
        "setChatDescription": {"description"},
        "createForumTopic": {"name"},
        "editForumTopic": {"message_thread_id"},
        "closeForumTopic": {"message_thread_id"},
        "reopenForumTopic": {"message_thread_id"},
        "createNewStickerSet": {"user_id", "name", "title", "stickers"},
        "addStickerToSet": {"user_id", "name", "sticker"},
        "setChatPhoto": {"photo"},
    }
    if not required[data.action] <= set(data.parameters):
        raise SwarmError(ErrorCode.validation_error)
    if data.action == "setMyCommands":
        commands = data.parameters["commands"]
        if (
            not isinstance(commands, list)
            or len(commands) > 100
            or any(
                not isinstance(c, dict)
                or set(c) != {"command", "description"}
                or not re.fullmatch(r"[a-z0-9_]{1,32}", str(c["command"]))
                or not isinstance(c["description"], str)
                or not 1 <= len(c["description"]) <= 256
                for c in commands
            )
        ):
            raise SwarmError(ErrorCode.validation_error)
    for field in {"title", "name", "description", "short_description"} & set(data.parameters):
        if (
            not isinstance(data.parameters[field], str)
            or len(data.parameters[field])
            > {"title": 128, "name": 128, "description": 512, "short_description": 120}[field]
        ):
            raise SwarmError(ErrorCode.validation_error)
    if "message_thread_id" in data.parameters and (
        type(data.parameters["message_thread_id"]) is not int
        or data.parameters["message_thread_id"] < 1
    ):
        raise SwarmError(ErrorCode.validation_error)
    payload = {"method": data.action, **data.parameters}
    if not data.action.startswith("setMy") and data.action not in {
        "createNewStickerSet",
        "addStickerToSet",
    }:
        payload["chat_id"] = target.remote_id
    return await create_preview(
        session,
        owner_id,
        data.bot_id,
        data.target_id,
        "configure",
        payload,
        await binding(session, owner_id, data.bot_id, data.target_id),
        ctl,
    )


async def add_media_job(session, owner_id, data: dto.MediaInput):
    ctl = await control(session, dispatch=True)
    await route(session, owner_id, data.bot_id, data.target_id)
    task = await session.get(Task, data.task_id, populate_existing=True)
    if task is None or task.created_by != owner_id:
        raise SwarmError(ErrorCode.not_found)
    checked(data.model_dump(mode="json"))
    row = TelegramMediaJob(
        id=uuid.uuid4(),
        owner_id=owner_id,
        **data.model_dump(),
        origin_run_id=task.active_run_id,
        origin_run_epoch=task.run_epoch,
        stop_epoch=ctl.stop_epoch,
        restore_epoch=ctl.restore_epoch,
    )
    session.add(row)
    await session.flush()
    await emit(session, row, "telegram.media_created")
    return row


async def chat_context(session, owner_id, data: dto.ChatInput):
    await authorize_task(session, owner_id, data.task_id, data.bot_id, data.target_id, "chat")
    bot, _, _ = await route(session, owner_id, data.bot_id, data.target_id)
    checked(data.text)
    persona = dto.Persona.model_validate(bot.settings.get("persona", {}))
    now = await clock(session)
    await session.execute(
        insert(TelegramChatContext)
        .values(bot_id=data.bot_id, target_id=data.target_id)
        .on_conflict_do_nothing()
    )
    ctx = await session.get(
        TelegramChatContext,
        (data.bot_id, data.target_id),
        with_for_update=True,
        populate_existing=True,
    )
    messages = ctx.messages[:]
    seen = list(ctx.seen_ids or [])
    duplicate = data.message_id in seen
    if not duplicate:
        messages.append({"message_id": data.message_id, "text": data.text[:2000]})
        seen.append(data.message_id)
    messages = messages[-persona.context_messages :]
    while sum(len(m["text"]) for m in messages) > persona.context_chars:
        messages.pop(0)
    ctx.messages = messages
    # Дедуп не привязан к размеру контекста: список id заметно длиннее и обрезается отдельно.
    ctx.seen_ids = seen[-1000:]
    times = [
        t
        for t in ctx.reply_times
        if (now - datetime.fromisoformat(t)).total_seconds() < persona.chain_window_seconds
    ]
    hour = now.astimezone(ZoneInfo(persona.timezone)).hour
    quiet = (
        persona.quiet_start <= hour < persona.quiet_end
        if persona.quiet_start < persona.quiet_end
        else hour >= persona.quiet_start or hour < persona.quiet_end
        if persona.quiet_start != persona.quiet_end
        else False
    )
    eligible = (
        not duplicate
        and not data.sender_is_bot
        and not quiet
        and len(times) < persona.chain_limit
        and ((persona.mention and data.mentioned) or (persona.reply and data.replied))
    )
    if eligible:
        times.append(now.isoformat())
    ctx.reply_times = times
    ctx.revision += 1
    await session.flush()
    return {
        "eligible": eligible,
        "persona": persona.prompt,
        "messages": messages,
        "reason": "eligible" if eligible else "quiet_or_chain_or_trigger",
    }


async def analytics(session, owner_id, source_id):
    source = await owned(session, TelegramRegistry, source_id, owner_id)
    if source.kind != "source":
        raise SwarmError(ErrorCode.validation_error)
    from swarmdeck.services.telegram_ingestion import classify

    now = await clock(session)
    rows = list(
        await session.scalars(
            select(TelegramMessage)
            .where(TelegramMessage.source_id == source_id)
            .order_by(TelegramMessage.observed_at.desc())
            .limit(5000)
        )
    )
    views = [m.metrics["views"] for m in rows if m.metrics.get("views") is not None]
    reacts = [m.metrics.get("reactions", 0) for m in rows]
    return {
        "sample_limit": 5000,
        "posts": len(rows),
        "avg_views": sum(views) // len(views) if views else None,
        "max_views": max(views) if views else None,
        "total_reactions": sum(reacts),
        "mode": source.settings.get("mode", "watch"),
        "hot_posts": [
            {"remote_id": m.remote_id, "metrics": m.metrics, "classification": classify(m.body)}
            for m in rows
            if m.metrics.get("reactions", 0) >= source.settings.get("hot_reactions", 20)
            or any(str(k).lower() in m.body.lower() for k in source.settings.get("keywords", []))
        ][:50],
        "own_mature_posts": [
            {"remote_id": m.remote_id, "metrics": m.metrics}
            for m in rows
            if m.published_at and (now - m.published_at) >= timedelta(hours=48)
        ]
        if source.settings.get("mode") == "own"
        else [],
        "media_mix": dict(Counter(m.metrics.get("media", "text") for m in rows)),
        "hashtags": dict(
            Counter(h for m in rows for h in re.findall(r"#[\w]+", m.body)).most_common(15)
        ),
        "top_posts": [
            {"remote_id": m.remote_id, "metrics": m.metrics}
            for m in sorted(rows, key=lambda m: m.metrics.get("reactions", 0), reverse=True)[:10]
        ],
    }


def serialize(row) -> dict:
    result = {}
    for column in row.__table__.columns:
        value = getattr(row, column.name)
        result[column.name] = (
            str(value)
            if isinstance(value, uuid.UUID)
            else value.isoformat()
            if isinstance(value, datetime)
            else value
        )
    return result


FILTER_SAMPLE = 100  # сколько последних постов канала смотреть при оценке доли отброшенного фильтром


async def source_health(session, owner_id) -> list[dict]:
    """Состояние чтения каждого источника: курсор/пауза, число постов, последний обход (без текста постов)."""
    from swarmdeck.core.models.source_items import SourceCursorRow
    from swarmdeck.core.models.telegram_runtime import TelegramSchedule

    sources = list(
        await session.scalars(
            select(TelegramRegistry)
            .where(TelegramRegistry.owner_id == owner_id, TelegramRegistry.kind == "source")
            .order_by(TelegramRegistry.label)
            .limit(200)
        )
    )
    stats = {r[0]: (r[1], r[2]) for r in (await session.execute(
        select(TelegramMessage.source_id, func.count(), func.max(TelegramMessage.observed_at)).group_by(TelegramMessage.source_id)
    )).all()}
    result = []
    for source in sources:
        cursor = await session.get(SourceCursorRow, str(source.id))
        schedule = await session.scalar(
            select(TelegramSchedule).where(TelegramSchedule.subject_id == source.id, TelegramSchedule.kind == "watch")
        )
        posts, seen = stats.get(source.id, (0, None))
        bodies = list(
            await session.scalars(
                select(TelegramMessage.body)
                .where(TelegramMessage.source_id == source.id)
                .order_by(TelegramMessage.observed_at.desc())
                .limit(FILTER_SAMPLE)
            )
        )
        share = None
        if bodies:  # доля постов, которые фильтр выжимки отбрасывает (карточный мусор, абуз, не по теме), по последним постам канала
            sample: dict[str, dict[str, int]] = {}
            build_digest(((source.label, body) for body in bodies), max_chars=10**9, channels=sample)
            share = channel_report(sample)[0]["filtered_share"]
        result.append({
            "source_id": str(source.id),
            "label": source.label,
            "enabled": source.enabled,
            "cursor_status": cursor.status if cursor else None,
            "paused_until": cursor.not_before.isoformat() if cursor and cursor.not_before else None,
            "posts": posts,
            "last_observed": seen.isoformat() if seen else None,
            "filtered_share": share,
            "sampled": len(bodies),
            "last_run_status": schedule.last_status if schedule else None,
            "next_due_at": schedule.next_due_at.isoformat() if schedule else None,
        })
    return result


async def snapshot(session, owner_id):
    result = {}
    for name, model in (
        ("registry", TelegramRegistry),
        ("assignments", TelegramAssignment),
        ("drafts", TelegramDraft),
        ("queue", TelegramEffect),
        ("media", TelegramMediaJob),
    ):
        rows = list(
            await session.scalars(
                select(model).where(model.owner_id == owner_id).order_by(model.id).limit(200)
            )
        )
        result[name] = [serialize(r) for r in rows]
    result["source_health"] = await source_health(session, owner_id)
    for draft in result["drafts"]:
        version = await session.get(
            TelegramDraftVersion, (uuid.UUID(draft["id"]), draft["revision"])
        )
        draft["version"] = serialize(version)
    return result
