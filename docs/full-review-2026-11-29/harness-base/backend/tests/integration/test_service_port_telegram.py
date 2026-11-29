"""Telegram-инструменты агента через `ServicePort.telegram_action`: права по назначению, формат, чужая задача, СТОП."""

import json
import uuid

import pytest
from sqlalchemy import select
from test_telegram_assignments import running_task
from test_telegram_integration import BODY, OWNER, SIGNATURE, fixture_route

from swarmdeck.agents.loop import RunStopped, ToolRefused
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.telegram import TelegramDraft
from swarmdeck.services import telegram as svc
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.wire import telegram as dto

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=0x7E1E)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def chat(messages):
    raise AssertionError("модель не нужна")


async def agent(sm, tmp_path, actions):
    bot, target = await fixture_route(sm)
    task_id, run_id = await running_task(sm)
    async with transaction(sm) as session:
        await svc.assign(session, OWNER, dto.AssignmentInput(task_id=task_id, bot_id=bot.id, targets=[target.id], actions=actions))
    port = ServicePort(sm, task_id=task_id, run_id=run_id, run_token="synthetic", owner_id=OWNER, capabilities=("task.control", "llm.free"),
                       chat_fn=chat, storage=ArtifactStorage(tmp_path / "blobs"), producer_id=PRODUCER)
    return port, bot, target, task_id


def draft_data(bot, target, **extra):
    return {"bot_id": str(bot.id), "target_id": str(target.id), "text": BODY, "rubric": "#находка", "signature": SIGNATURE, **extra}


async def test_status_lists_only_this_tasks_assignments_and_the_registry_entries_it_names(sessionmaker, tmp_path):
    port, bot, target, task_id = await agent(sessionmaker, tmp_path, ["draft"])
    other_bot, other_target = await fixture_route(sessionmaker)  # чужой бот и чат этого владельца: в ответ не попадают
    result = json.loads((await port.telegram_action("telegram_status", {})).text)
    assert [a["task_id"] for a in result["assignments"]] == [str(task_id)]
    assert {r["id"] for r in result["registry"]} == {str(bot.id), str(target.id)} and str(other_bot.id) not in json.dumps(result)


async def test_a_draft_is_saved_only_for_an_assigned_action_and_never_for_another_task(sessionmaker, tmp_path):
    port, bot, target, task_id = await agent(sessionmaker, tmp_path, ["draft"])
    saved = json.loads((await port.telegram_action("telegram_draft", draft_data(bot, target))).text)
    assert saved["status"] == "draft" and saved["task_id"] == str(task_id)
    with pytest.raises(ToolRefused) as foreign:
        await port.telegram_action("telegram_draft", draft_data(bot, target, task_id=str(uuid.uuid4())))
    assert foreign.value.code == "forbidden"
    async with transaction(sessionmaker) as session:
        assert len(list((await session.execute(select(TelegramDraft))).scalars())) == 1


async def test_actions_outside_the_assignment_unknown_kinds_and_malformed_payloads_are_refused_with_a_short_reason(sessionmaker, tmp_path):
    port, bot, target, _ = await agent(sessionmaker, tmp_path, ["draft"])  # назначено только «draft»
    refusals = {
        "unsupported_feature": ("telegram_publish", {}),
        "validation_error": ("telegram_draft", {"bot_id": "не-uuid", "text": 5}),
    }
    for code, (kind, payload) in refusals.items():
        with pytest.raises(ToolRefused) as error:
            await port.telegram_action(kind, payload)
        assert error.value.code == code
    with pytest.raises(ToolRefused) as not_assigned:
        await port.telegram_action("telegram_sources", {"bot_id": str(bot.id), "target_id": str(target.id)})  # «read» не назначено
    assert not_assigned.value.code == "forbidden" and "назначения" in str(not_assigned.value)
    with pytest.raises(ToolRefused) as media:
        await port.telegram_action("telegram_media", {"bot_id": str(bot.id), "target_id": str(target.id), "kind": "image", "prompt": "картинка"})
    assert media.value.code in {"forbidden", "validation_error"}
    with pytest.raises(ToolRefused) as bad_ids:
        await port.telegram_action("telegram_sources", {"bot_id": "x", "target_id": "y"})
    assert bad_ids.value.code == "validation_error"


async def test_a_stop_ends_the_run_instead_of_returning_a_refusal(sessionmaker, tmp_path):
    port, bot, target, _ = await agent(sessionmaker, tmp_path, ["draft"])
    async with transaction(sessionmaker) as session:
        (await session.get(SystemControl, 1)).paused = True
    with pytest.raises(RunStopped):
        await port.telegram_action("telegram_status", {})
    with pytest.raises(RunStopped):
        await port.telegram_action("telegram_draft", draft_data(bot, target))
