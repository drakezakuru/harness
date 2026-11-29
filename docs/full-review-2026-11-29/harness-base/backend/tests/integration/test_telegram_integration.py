"""Offline Telegram integration acceptance on isolated PostgreSQL."""

import uuid

import pytest
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramDraftVersion, TelegramEffect
from swarmdeck.services import approvals
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_worker import TelegramWorker
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.c05_approval import Decision
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)
SIGNATURE = "— Пост собран ИИ, проверен владельцем"
BODY = (
    "Проверяем редакционный маршрут\n"
    + "Данные получены из источника и проверены перед публикацией. " * 6
    + "\nЧто думаете?\n#находка\n"
    + SIGNATURE
)


async def fixture_route(sm):
    async with transaction(sm) as s:
        bot = await svc.register(s, OWNER, dto.RegistryInput(kind="bot", label="Редактор"))
        target = await svc.register(
            s,
            OWNER,
            dto.RegistryInput(
                kind="entity", label="Канал", parent_id=bot.id, remote_id="-100123456"
            ),
        )
    return bot, target


async def fixture_draft(sm):
    bot, target = await fixture_route(sm)
    async with transaction(sm) as s:
        draft = await svc.create_draft(
            s,
            OWNER,
            dto.DraftInput(
                bot_id=bot.id,
                target_id=target.id,
                text=BODY,
                rubric="#находка",
                signature=SIGNATURE,
            ),
        )
        await svc.review_draft(
            s,
            OWNER,
            draft.id,
            dto.ReviewInput(expected_revision=1, verdict="accepted", notes="Факты проверены"),
        )
    return bot, target, draft


async def fixture_preview(sm):
    bot, target, draft = await fixture_draft(sm)
    async with transaction(sm) as s:
        effect = await svc.preview_publish(s, OWNER, draft.id, 1)
    return bot, target, draft, effect


async def approve_queue(sm, effect):
    async with transaction(sm) as s:
        await approvals.decide(
            s,
            owner_id=OWNER,
            approval_id=effect.approval_id,
            expected_revision=1,
            decision=Decision.approve,
        )
        row = await svc.queue_effect(
            s, OWNER, effect.id, dto.QueueInput(expected_revision=1, approval_id=effect.approval_id)
        )
    return row


async def test_editorial_version_review_approval_queue_and_cancel(sessionmaker):
    bot, target, draft, effect = await fixture_preview(sessionmaker)
    assert effect.payload["chat_id"] == target.remote_id
    assert effect.binding["bot_id"] == str(bot.id)
    assert effect.binding["draft_revision"] == 1
    queued = await approve_queue(sessionmaker, effect)
    assert queued.state == "queued"
    async with transaction(sessionmaker) as s:
        cancelled = await svc.cancel_effect(s, OWNER, effect.id, queued.revision)
        assert cancelled.state == "cancelled"
        version = await s.get(TelegramDraftVersion, (draft.id, 1))
        assert version.quality["passed"]
        assert version.body == BODY


async def test_draft_edit_preserves_history_and_invalidates_preview(sessionmaker):
    _, _, draft, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.edit_draft(
            s,
            OWNER,
            draft.id,
            dto.DraftEdit(
                expected_revision=1, text=BODY.replace("маршрут", "процесс"), provenance=[]
            ),
        )
    async with transaction(sessionmaker) as s:
        versions = list(
            await s.scalars(
                select(TelegramDraftVersion).where(TelegramDraftVersion.draft_id == draft.id)
            )
        )
        assert len(versions) == 2
        row = await s.get(TelegramEffect, effect.id)
        assert not await svc.current_effect(s, row)


async def test_owner_and_route_isolation(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    async with transaction(sessionmaker) as s:
        other_bot = await svc.register(s, OWNER, dto.RegistryInput(kind="bot", label="Другой"))
    with pytest.raises(SwarmError) as exc:
        async with transaction(sessionmaker) as s:
            await svc.route(s, OWNER, other_bot.id, target.id)
    assert exc.value.code == ErrorCode.validation_error
    with pytest.raises(SwarmError) as exc:
        async with transaction(sessionmaker) as s:
            await svc.owned(s, type(bot), bot.id, uuid.uuid4())
    assert exc.value.code == ErrorCode.not_found


async def test_registry_change_invalidates_approval_binding(sessionmaker):
    _, target, _, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.patch_registry(s, OWNER, target.id, target.revision, enabled=True)
        row = await s.get(TelegramEffect, effect.id)
        assert not await svc.current_effect(s, row)


async def test_quality_failure_never_accepts_review(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    async with transaction(sessionmaker) as s:
        draft = await svc.create_draft(
            s,
            OWNER,
            dto.DraftInput(
                bot_id=bot.id,
                target_id=target.id,
                text="Коротко",
                rubric="#находка",
                signature=SIGNATURE,
            ),
        )
    with pytest.raises(SwarmError) as exc:
        async with transaction(sessionmaker) as s:
            await svc.review_draft(
                s,
                OWNER,
                draft.id,
                dto.ReviewInput(expected_revision=1, verdict="accepted", notes="ok"),
            )
    assert exc.value.code == ErrorCode.state_conflict


class FakeTransport:
    def __init__(self):
        self.calls = []

    async def call(self, *args):
        self.calls.append(args)
        return {"message_id": 42}

    async def aclose(self):
        pass


async def test_default_worker_never_sends_even_approved_queue(sessionmaker):
    _, _, _, effect = await fixture_preview(sessionmaker)
    await approve_queue(sessionmaker, effect)
    transport = FakeTransport()
    worker = TelegramWorker(sessionmaker, transport)
    await worker.start()
    await worker.tick()
    assert transport.calls == []
    async with transaction(sessionmaker) as s:
        assert (await s.get(TelegramEffect, effect.id)).state == "queued"
    await worker.aclose()


async def test_infrastructure_preview_is_real_typed_payload(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    async with transaction(sessionmaker) as s:
        effect = await svc.preview_infrastructure(
            s,
            OWNER,
            dto.InfrastructureInput(
                bot_id=bot.id,
                target_id=target.id,
                action="createForumTopic",
                parameters={"name": "Находки"},
            ),
        )
        assert effect.payload == {
            "method": "createForumTopic",
            "name": "Находки",
            "chat_id": target.remote_id,
        }
        approval = await approvals.get_approval(s, owner_id=OWNER, approval_id=effect.approval_id)
        assert approval.action_kind.value == "telegram_configure"


async def test_repeat_queue_is_idempotent(sessionmaker):
    _, _, _, effect = await fixture_preview(sessionmaker)
    row = await approve_queue(sessionmaker, effect)
    async with transaction(sessionmaker) as s:
        replay = await svc.queue_effect(
            s, OWNER, row.id, dto.QueueInput(expected_revision=1, approval_id=row.approval_id)
        )
        assert replay.id == row.id and replay.state == "queued"


async def test_duplicate_preview_returns_one_effect(sessionmaker):
    _, _, draft, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as session:
        repeat = await svc.preview_publish(session, OWNER, draft.id, 1)
        assert repeat.id == effect.id


async def test_unknown_is_not_requeued_after_restart(sessionmaker):
    _, _, _, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as s:
        row = await s.get(TelegramEffect, effect.id)
        row.state = "dispatched"
    worker = TelegramWorker(sessionmaker, FakeTransport())
    await worker.start()
    async with transaction(sessionmaker) as s:
        assert (await s.get(TelegramEffect, effect.id)).state == "unknown"
    await worker.aclose()
