"""GatewayAuthor: черновик, ответ в чате и ревью через шлюз моделей — проверки до вызова модели и разбор ответа."""

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from test_telegram_assignments import running_task
from test_telegram_integration import BODY, OWNER, SIGNATURE, fixture_draft, fixture_route

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import LeaderLease
from swarmdeck.core.models.telegram import (
    TelegramDraft,
    TelegramDraftVersion,
    TelegramEffect,
    TelegramReview,
)
from swarmdeck.services import telegram as svc
from swarmdeck.services.telegram_author import GatewayAuthor
from swarmdeck.testing.factories import make_run, make_task
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Gateway:
    def __init__(self, content=BODY, raw=None):
        self.content, self.raw, self.calls = content, raw, []

    async def chat(self, **kwargs):
        self.calls.append(kwargs)
        body = self.raw if self.raw is not None else json.dumps({"choices": [{"message": {"content": self.content}}]}, ensure_ascii=False).encode()
        return SimpleNamespace(body=body)


def auth_for(task_id, run_id):
    return SimpleNamespace(task_id=task_id, run_id=run_id)


async def assigned(sm, actions, *, bot_target=None):
    bot, target = bot_target or await fixture_route(sm)
    task_id, run_id = await running_task(sm)
    async with transaction(sm) as session:
        await svc.assign(session, OWNER, dto.AssignmentInput(task_id=task_id, bot_id=bot.id, targets=[target.id], actions=actions))
    return bot, target, task_id, run_id


def draft_input(bot, target, task_id, text="сырой материал"):
    return dto.DraftInput(bot_id=bot.id, target_id=target.id, text=text, rubric="#находка", signature=SIGNATURE, task_id=task_id)


async def count(sm, model):
    async with transaction(sm) as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_a_draft_is_generated_from_the_material_and_the_model_answer_is_saved_without_code_fences(sessionmaker):
    bot, target, task_id, run_id = await assigned(sessionmaker, ["draft"])
    gateway = Gateway(content="```\n" + BODY + "\n```")
    command = uuid.uuid4()
    result = await GatewayAuthor(sessionmaker, gateway).generate(
        OWNER, draft_input(bot, target, task_id), auth=auth_for(task_id, run_id), run_token="run-token", model="m", command_id=command)
    (call,) = gateway.calls
    request = json.loads(call["raw_body"])
    assert call["run_token"] == "run-token" and call["idempotency_key"] == command and request["model"] == "m" and request["stream"] is False
    assert json.loads(request["messages"][1]["content"])["source_material"] == "сырой материал"
    assert set(request) == {"model", "messages", "stream"}
    assert result["status"] == "draft" and await count(sessionmaker, TelegramDraft) == 1
    async with transaction(sessionmaker) as session:
        (version,) = (await session.execute(select(TelegramDraftVersion))).scalars()
    assert version.body == BODY.strip() and "```" not in version.body


async def test_a_draft_for_another_task_or_without_an_assignment_never_reaches_the_model(sessionmaker):
    bot, target, task_id, run_id = await assigned(sessionmaker, ["draft"])
    gateway = Gateway()
    author = GatewayAuthor(sessionmaker, gateway)
    with pytest.raises(SwarmError) as foreign:
        await author.generate(OWNER, draft_input(bot, target, uuid.uuid4()), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert foreign.value.code is ErrorCode.forbidden
    other_bot, other_target = await fixture_route(sessionmaker)  # бот и чат без назначения этой задаче
    with pytest.raises(SwarmError):
        await author.generate(OWNER, draft_input(other_bot, other_target, task_id), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert gateway.calls == [] and await count(sessionmaker, TelegramDraft) == 0


@pytest.mark.parametrize(
    "gateway",
    [Gateway(raw=b"not json"), Gateway(raw=b'{"choices": []}'), Gateway(content=""), Gateway(content="   "), Gateway(content="Ключ " + "sk-" + "Ab3dE6gH" * 5)],
    ids=["not-json", "no-choices", "empty", "blank", "secret-in-answer"],
)
async def test_a_broken_or_unsafe_model_answer_creates_nothing(sessionmaker, gateway):
    bot, target, task_id, run_id = await assigned(sessionmaker, ["draft"])
    with pytest.raises(SwarmError) as error:
        await GatewayAuthor(sessionmaker, gateway).generate(
            OWNER, draft_input(bot, target, task_id), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert error.value.code in {ErrorCode.dependency_unavailable, ErrorCode.validation_error}
    assert await count(sessionmaker, TelegramDraft) == 0


def chat_input(bot, target, task_id, **changes):
    return dto.ChatInput(**{"bot_id": bot.id, "target_id": target.id, "task_id": task_id, "message_id": 5, "text": "@swarmbot привет", "mentioned": True, **changes})


async def quiet_free_route(sm):
    bot, target = await fixture_route(sm)
    async with transaction(sm) as session:
        row = await session.get(type(bot), bot.id)
        row.settings = {**row.settings, "persona": {"quiet_start": 0, "quiet_end": 0}}  # без «тихих часов»: результат не зависит от времени запуска
    return bot, target


async def test_an_eligible_chat_message_gets_a_short_reply_preview_and_not_a_send(sessionmaker):
    bot, target, task_id, run_id = await assigned(sessionmaker, ["chat"], bot_target=await quiet_free_route(sessionmaker))
    gateway = Gateway(content="Ответ " + "я" * 1000)
    result = await GatewayAuthor(sessionmaker, gateway).chat_reply(
        OWNER, chat_input(bot, target, task_id), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert result["eligible"] is True and result["effect"]["state"] == "preview"
    async with transaction(sessionmaker) as session:
        (effect,) = (await session.execute(select(TelegramEffect))).scalars()
    assert effect.kind == "chat" and effect.payload["method"] == "sendMessage" and effect.payload["reply_to_message_id"] == 5
    assert len(effect.payload["text"]) == 800 and effect.binding["assignment_action"] == "chat"
    request = json.loads(gateway.calls[0]["raw_body"])
    assert set(request) == {"model", "messages", "stream"}
    assert json.loads(request["messages"][1]["content"])[0]["text"] == "@swarmbot привет"


async def test_an_ineligible_chat_message_is_not_sent_to_the_model(sessionmaker):
    bot, target, task_id, run_id = await assigned(sessionmaker, ["chat"], bot_target=await quiet_free_route(sessionmaker))
    gateway = Gateway()
    author = GatewayAuthor(sessionmaker, gateway)
    cases = [chat_input(bot, target, task_id, mentioned=False, message_id=6), chat_input(bot, target, task_id, sender_is_bot=True, message_id=7)]
    for data in cases:
        result = await author.chat_reply(OWNER, data, auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
        assert result == {"eligible": False, "reason": "quiet_or_chain_or_trigger"}
    first = await author.chat_reply(OWNER, chat_input(bot, target, task_id, message_id=8), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    repeat = await author.chat_reply(OWNER, chat_input(bot, target, task_id, message_id=8), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert first["eligible"] is True and repeat["eligible"] is False  # тот же message_id второй раз не отвечает
    assert len(gateway.calls) == 1 and await count(sessionmaker, TelegramEffect) == 1
    with pytest.raises(SwarmError) as foreign:
        await author.chat_reply(OWNER, chat_input(bot, target, uuid.uuid4()), auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert foreign.value.code is ErrorCode.forbidden


async def reviewer_task(sm, bot, target, *, role="reviewer"):
    async with transaction(sm) as session:
        conn = await session.connection()
        task_id = await make_task(conn, created_by=OWNER, state="running", run_epoch=1, role=role)
        holder = (await session.execute(select(LeaderLease.holder_id))).scalar_one()
        run_id = await make_run(conn, task_id, holder_id=holder)
        await session.execute(text("UPDATE tasks SET active_run_id=:run WHERE id=:task"), {"run": run_id, "task": task_id})
        await svc.assign(session, OWNER, dto.AssignmentInput(task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["draft"]))
    return task_id, run_id


async def test_a_reviewer_verdict_from_the_model_is_recorded_and_a_malformed_one_is_refused(sessionmaker):
    await running_task(sessionmaker)  # лизинг лидера для запусков
    bot, target, draft = await fixture_draft(sessionmaker)
    task_id, run_id = await reviewer_task(sessionmaker, bot, target)
    verdict = json.dumps({"verdict": "changes_requested", "notes": "уточнить цифры"}, ensure_ascii=False)
    gateway = Gateway(content=verdict)
    result = await GatewayAuthor(sessionmaker, gateway).review(
        OWNER, draft.id, 1, auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
    assert result["status"] == "changes_requested"
    async with transaction(sessionmaker) as session:
        (review,) = (await session.execute(select(TelegramReview).where(TelegramReview.verdict == "changes_requested"))).scalars()
    assert review.reviewer_task_id == task_id and review.notes == "уточнить цифры"
    request = json.loads(gateway.calls[0]["raw_body"])
    assert set(request) == {"model", "messages", "stream"}
    assert json.loads(request["messages"][1]["content"])["text"] == BODY
    for answer in ("не json вообще", json.dumps({"verdict": "approved-by-me", "notes": "x"}), json.dumps({"verdict": "accepted"})):
        with pytest.raises(SwarmError) as error:
            await GatewayAuthor(sessionmaker, Gateway(content=answer)).review(
                OWNER, draft.id, 1, auth=auth_for(task_id, run_id), run_token="t", model="m", command_id=uuid.uuid4())
        assert error.value.code is ErrorCode.validation_error


async def test_only_a_reviewer_role_task_other_than_the_author_may_review(sessionmaker):
    await running_task(sessionmaker)
    bot, target, draft = await fixture_draft(sessionmaker)
    researcher_id, researcher_run = await reviewer_task(sessionmaker, bot, target, role="researcher")
    gateway = Gateway(content=json.dumps({"verdict": "accepted", "notes": "ок"}))
    with pytest.raises(SwarmError) as error:
        await GatewayAuthor(sessionmaker, gateway).review(
            OWNER, draft.id, 1, auth=auth_for(researcher_id, researcher_run), run_token="t", model="m", command_id=uuid.uuid4())
    assert error.value.code is ErrorCode.forbidden and gateway.calls == []
    with pytest.raises(SwarmError) as ghost:
        await GatewayAuthor(sessionmaker, gateway).review(
            OWNER, draft.id, 1, auth=auth_for(uuid.uuid4(), uuid.uuid4()), run_token="t", model="m", command_id=uuid.uuid4())
    assert ghost.value.code is ErrorCode.forbidden
    with pytest.raises(SwarmError) as stale:
        await GatewayAuthor(sessionmaker, gateway).review(
            OWNER, draft.id, 9, auth=auth_for(researcher_id, researcher_run), run_token="t", model="m", command_id=uuid.uuid4())
    assert stale.value.code is ErrorCode.stale_revision
