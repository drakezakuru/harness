"""Регрессии исправлений независимого ревью Telegram-контура."""

import json
import uuid

import pytest

from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramEffect
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_author import GatewayAuthor
from swarmdeck.services.telegram_updates import BotUpdateConsumer
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_telegram_assignments import running_task
from tests.integration.test_telegram_integration import (
    BODY,
    OWNER,
    SIGNATURE,
    fixture_preview,
    fixture_route,
)

pytestmark = pytest.mark.pg

SYNTHETIC_SECRET = "sk-" + "a" * 40


class RecordingGateway:
    def __init__(self):
        self.calls = []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)

        class Result:
            body = json.dumps(
                {"choices": [{"message": {"content": BODY}}]}, ensure_ascii=False
            ).encode()

        return Result()


async def test_author_validates_before_gateway_so_secret_never_reaches_model(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    task_id, run_id = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.assign(
            s,
            OWNER,
            dto.AssignmentInput(
                task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["draft"]
            ),
        )
    gateway = RecordingGateway()
    author = GatewayAuthor(sessionmaker, gateway)
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await author.generate(
                OWNER,
                dto.DraftInput(
                    bot_id=bot.id,
                    target_id=target.id,
                    text="Материал с секретом " + SYNTHETIC_SECRET,
                    rubric="#находка",
                    signature=SIGNATURE,
                    task_id=task_id,
                ),
                auth=type("A", (), {"task_id": task_id, "run_id": run_id})(),
                run_token="token",
                model="synthetic",
                command_id=uuid.uuid4(),
            )
    assert gateway.calls == [], "материал с секретом не должен уходить модели"


async def test_replacement_run_does_not_inherit_queued_publication(sessionmaker):
    _, _, draft, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.edit_draft(
            s,
            OWNER,
            draft.id,
            dto.DraftEdit(expected_revision=1, text=BODY.replace("маршрут", "процесс"), provenance=[]),
        )
    # Пока черновик менялся, задача получила другой запуск: прежняя привязка недействительна.
    async with transaction(sessionmaker) as s:
        row = await s.get(TelegramEffect, effect.id)
        assert not await svc.current_effect(s, row)


async def test_edit_after_unknown_does_not_allow_second_send(sessionmaker):
    _, _, draft, effect = await fixture_preview(sessionmaker)
    async with transaction(sessionmaker) as s:
        row = await s.get(TelegramEffect, effect.id)
        row.state = "unknown"
    async with transaction(sessionmaker) as s:
        await svc.edit_draft(
            s, OWNER, draft.id, dto.DraftEdit(expected_revision=1, text=BODY, provenance=[])
        )
        await svc.review_draft(
            s,
            OWNER,
            draft.id,
            dto.ReviewInput(expected_revision=2, verdict="accepted", notes="Повторно принято"),
        )
    with pytest.raises(SwarmError) as exc:
        async with transaction(sessionmaker) as s:
            await svc.preview_publish(s, OWNER, draft.id, 2)
    assert exc.value.code == ErrorCode.state_conflict


async def test_update_with_secret_does_not_block_the_stream(sessionmaker):
    from tests.integration.test_telegram_worker import ready_effect

    bot, _ = await ready_effect(sessionmaker)

    class Updates:
        def __init__(self):
            self.offset = None

        async def call(self, credential_id, method, payload):
            self.offset = payload["offset"]
            if self.offset == 0:
                return {"result": [{"update_id": 5, "message": {"text": SYNTHETIC_SECRET}}]}
            return {"result": [{"update_id": 6, "message": {"text": "обычное сообщение"}}]}

        async def aclose(self):
            pass

    class Handler:
        def __init__(self):
            self.seen = []

        async def handle(self, session, owner_id, bot_id, update):
            self.seen.append(update["update_id"])

    handler = Handler()
    consumer = BotUpdateConsumer(sessionmaker, Updates(), handler)
    first = await consumer.poll(OWNER, bot.id)
    assert first["processed"] == 0 and first["cursor"] == "6"
    second = await consumer.poll(OWNER, bot.id)
    assert second["processed"] == 1
    assert handler.seen == [6]


def test_malformed_api_response_is_unknown_not_rejected():
    from swarmdeck.services.telegram_worker import TelegramRejected, classify_api_response

    # Пустой/чужой JSON от посредника — не отказ Telegram: повтор вслепую запрещён.
    for status, body in ((200, {}), (502, {}), (200, {"error": "gateway"})):
        with pytest.raises(SwarmError) as exc:
            classify_api_response(status, body)
        assert exc.value.code == ErrorCode.operation_unknown
    # Настоящий отказ Bot API — окончательный.
    with pytest.raises(TelegramRejected):
        classify_api_response(400, {"ok": False, "error_code": 400, "description": "Bad Request"})
    # Отказ без метаданных неотличим от чужого ответа — тоже неизвестно.
    with pytest.raises(SwarmError):
        classify_api_response(200, {"ok": False})
    # Успех отдаёт результат.
    assert classify_api_response(200, {"ok": True, "result": {"message_id": 7}}) == {"message_id": 7}


class _Provider:
    async def quote(self, kind, prompt):
        from decimal import Decimal

        return Decimal("0.5")

    async def generate(self, kind, prompt):
        raise AssertionError("провайдер не должен вызываться при отказе после резерва")


class _Admission:
    def __init__(self, revoke=None):
        self.abandoned = []
        self.revoke = revoke

    async def reserve(self, job_id, task_id, bound):
        # Отзыв прав ровно между резервом и второй проверкой: провайдер ещё не вызывался.
        if self.revoke is not None:
            await self.revoke()
            self.revoke = None
        return uuid.uuid4()

    async def dispatched(self, reservation_id):
        raise AssertionError("dispatch не должен случиться")

    async def settle(self, reservation_id, *, unknown):
        raise AssertionError("settle не должен случиться до вызова провайдера")

    async def abandon(self, reservation_id):
        self.abandoned.append(reservation_id)


async def test_media_refusal_after_reservation_releases_liability(sessionmaker):
    """Отказ после резерва (снятие прав/STOP) не должен оставлять удержанный резерв."""
    from swarmdeck.core.models.telegram import TelegramMediaJob
    from swarmdeck.services.telegram_media import MediaWorker
    from swarmdeck.wire.errors import SwarmError

    bot, target = await fixture_route(sessionmaker)
    task_id, run_id = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        assignment = await svc.assign(
            s,
            OWNER,
            dto.AssignmentInput(
                task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["media"]
            ),
        )
        job = await svc.add_media_job(
            s,
            OWNER,
            dto.MediaInput(
                bot_id=bot.id,
                target_id=target.id,
                task_id=task_id,
                kind="image",
                prompt="Синтетическая картинка",
                provider="synthetic",
            ),
        )

    async def revoke():
        async with transaction(sessionmaker) as s:
            await svc.revoke_assignment(s, OWNER, assignment.id, 1)

    admission = _Admission(revoke=revoke)
    worker = MediaWorker(sessionmaker, {"synthetic": _Provider()}, admission, storage=None)
    with pytest.raises(SwarmError):
        await worker.run_job(OWNER, job.id)
    assert len(admission.abandoned) == 1
    async with transaction(sessionmaker) as s:
        assert (await s.get(TelegramMediaJob, job.id)).state == "queued"
