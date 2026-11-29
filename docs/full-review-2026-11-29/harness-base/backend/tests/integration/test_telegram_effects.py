"""Вложения, пересылка и ручная сверка неизвестного исхода (services/telegram_effects.py) на изолированном PostgreSQL."""

import uuid

import pytest
from sqlalchemy import func, select
from test_telegram_integration import OWNER, fixture_preview, fixture_route

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramEffect, TelegramMessage, TelegramRegistry
from swarmdeck.core.models.telegram_runtime import TelegramReconciliation
from swarmdeck.services import telegram as svc
from swarmdeck.services import telegram_effects as effects
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
def storage(tmp_path):
    return ArtifactStorage(tmp_path / "blobs")


async def artifact(sm, storage, *, mime="image/png", classification="owner_private", content=b"\x89PNG-synthetic"):
    async with sm() as session:
        stored = await put_artifact(session, storage, owner_id=OWNER, created_by=OWNER, content=content, mime_type=mime, classification=classification)
        await session.commit()
    return stored


async def count(sm, model):
    async with transaction(sm) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_an_image_attachment_becomes_a_typed_photo_preview_pinned_to_the_digest_and_is_not_duplicated(sessionmaker, storage):
    bot, target = await fixture_route(sessionmaker)
    image = await artifact(sessionmaker, storage)
    data = dto.AttachmentInput(bot_id=bot.id, target_id=target.id, artifact_id=uuid.UUID(image.artifact_id), caption="подпись")
    async with transaction(sessionmaker) as session:
        first = await effects.preview_attachment(session, OWNER, data)
    assert first.kind == "attachment" and first.state == "preview"
    assert first.payload["method"] == "sendPhoto" and first.payload["chat_id"] == "-100123456"
    assert first.payload["attachment"] == {"artifact_id": image.artifact_id, "digest": image.content_digest, "field": "photo", "mime_type": "image/png"}
    assert first.binding["attachment_digest"] == image.content_digest
    async with transaction(sessionmaker) as session:
        again = await effects.preview_attachment(session, OWNER, data)
    assert again.id == first.id and await count(sessionmaker, TelegramEffect) == 1


async def test_unsupported_or_secret_artifacts_are_not_attached(sessionmaker, storage):
    bot, target = await fixture_route(sessionmaker)
    html = await artifact(sessionmaker, storage, mime="text/html", content=b"<p>x</p>")
    secret = await artifact(sessionmaker, storage, classification="secret", content=b"synthetic-secret-blob")
    for item, code in ((html, ErrorCode.unsupported_feature), (secret, ErrorCode.not_found)):
        data = dto.AttachmentInput(bot_id=bot.id, target_id=target.id, artifact_id=uuid.UUID(item.artifact_id))
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as error:
                await effects.preview_attachment(session, OWNER, data)
        assert error.value.code is code
    assert await count(sessionmaker, TelegramEffect) == 0


async def source_with_messages(sm, bot, *, messages):
    async with transaction(sm) as session:
        source = await svc.register(session, OWNER, dto.RegistryInput(kind="source", label="Источник", parent_id=bot.id, remote_id="-100777"))
        row = await session.get(TelegramRegistry, source.id)
        row.enabled = True
        for remote_id, metrics in messages:
            session.add(TelegramMessage(id=uuid.uuid4(), source_id=source.id, remote_id=str(remote_id), content_hash=f"h{remote_id}", body="текст", metrics=metrics))
    return source


async def test_forwarding_checks_the_source_messages_and_albums_and_pins_their_hashes(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    source = await source_with_messages(sessionmaker, bot, messages=[(1, {}), (2, {"grouped_id": "g"}), (3, {"grouped_id": "g"}), (4, {"credentials_in_post": True}), (5, {"grouped_id": "g"})])

    def forward(ids):
        return dto.ForwardInput(bot_id=bot.id, target_id=target.id, source_id=source.id, message_ids=ids)

    async with transaction(sessionmaker) as session:
        single = await effects.preview_forward(session, OWNER, forward([1]))
        album = await effects.preview_forward(session, OWNER, forward([5, 3, 2]))
    assert single.payload["method"] == "forwardMessages" and single.payload["message_ids"] == [1] and single.binding["message_hashes"] == {"1": "h1"}
    assert album.payload["message_ids"] == [2, 3, 5]  # порядок нормализован
    for bad in ([9], [4], [1, 2], [2, 3]):  # нет сообщения; в посте был ключ; разные группы; неполный альбом (есть ещё сообщение 5)
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as error:
                await effects.preview_forward(session, OWNER, forward(bad))
        assert error.value.code is ErrorCode.validation_error, bad


async def test_a_disabled_source_or_one_of_another_bot_cannot_be_forwarded(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    source = await source_with_messages(sessionmaker, bot, messages=[(1, {})])
    async with transaction(sessionmaker) as session:
        (await session.get(TelegramRegistry, source.id)).enabled = False
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as error:
            await effects.preview_forward(session, OWNER, dto.ForwardInput(bot_id=bot.id, target_id=target.id, source_id=source.id, message_ids=[1]))
    assert error.value.code is ErrorCode.validation_error


async def unknown_effect(sm):
    _, _, _, effect = await fixture_preview(sm)
    async with transaction(sm) as session:
        row = await session.get(TelegramEffect, effect.id)
        row.state = "unknown"
        revision = row.revision
    return effect.id, revision


async def test_reconciling_an_unknown_effect_records_the_owners_evidence_and_moves_it_to_sent_or_failed(sessionmaker, storage):
    evidence = await artifact(sessionmaker, storage, mime="text/plain", content=b"screenshot-notes")
    for outcome, state, ids, stored_ids in (("sent", "sent", [11, 12], "11,12"), ("not_sent", "failed", [], None)):
        effect_id, revision = await unknown_effect(sessionmaker)
        data = dto.ReconcileInput(expected_revision=revision, outcome=outcome, evidence_artifact_id=uuid.UUID(evidence.artifact_id), notes="проверил канал", remote_message_ids=ids)
        async with transaction(sessionmaker) as session:
            row = await effects.reconcile(session, OWNER, effect_id, data)
        assert row.state == state and row.remote_message_id == stored_ids and row.revision == revision + 1
        async with transaction(sessionmaker) as session:
            record = (await session.execute(select(TelegramReconciliation).where(TelegramReconciliation.effect_id == effect_id))).scalar_one()
        assert record.outcome == outcome and record.evidence_artifact_id == uuid.UUID(evidence.artifact_id)


async def test_reconciliation_refuses_a_known_state_a_stale_revision_and_secret_evidence(sessionmaker, storage):
    evidence = await artifact(sessionmaker, storage, mime="text/plain", content=b"notes")
    secret = await artifact(sessionmaker, storage, classification="secret", mime="text/plain", content=b"synthetic-secret-notes")
    effect_id, revision = await unknown_effect(sessionmaker)

    def data(**changes):
        values = {"expected_revision": revision, "outcome": "sent", "evidence_artifact_id": uuid.UUID(evidence.artifact_id), "notes": "n", "remote_message_ids": [1]}
        return dto.ReconcileInput(**{**values, **changes})

    for payload, code in ((data(expected_revision=revision + 7), ErrorCode.stale_revision), (data(evidence_artifact_id=uuid.UUID(secret.artifact_id)), ErrorCode.not_found)):
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as error:
                await effects.reconcile(session, OWNER, effect_id, payload)
        assert error.value.code is code
    _, _, _, preview = await fixture_preview(sessionmaker)  # состояние `preview`, не `unknown`
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as error:
            await effects.reconcile(session, OWNER, preview.id, dto.ReconcileInput(expected_revision=preview.revision, outcome="sent", evidence_artifact_id=uuid.UUID(evidence.artifact_id), notes="n", remote_message_ids=[1]))
    assert error.value.code is ErrorCode.state_conflict
    assert await count(sessionmaker, TelegramReconciliation) == 0
