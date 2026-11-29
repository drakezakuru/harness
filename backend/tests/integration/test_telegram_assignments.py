"""Task authority is checked at each Telegram action, not inherited from a prompt."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import LeaderLease, SystemControl
from swarmdeck.services import telegram as svc
from swarmdeck.testing.factories import make_run, make_task
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import SwarmError
from tests.integration.test_telegram_integration import OWNER, fixture_route

pytestmark = pytest.mark.pg


async def running_task(sm):
    async with transaction(sm) as s:
        conn = await s.connection()
        task_id = await make_task(conn, created_by=OWNER, state="running", run_epoch=1)
        holder = uuid.uuid4()
        run_id = await make_run(conn, task_id, holder_id=holder)
        await s.execute(
            text("UPDATE tasks SET active_run_id=:run WHERE id=:task"),
            {"run": run_id, "task": task_id},
        )
        # Полномочие Telegram опирается на те же условия, что и канонический запуск:
        # готовность диспетчеризации и живой лизинг лидера того же держателя.
        control = await s.get(SystemControl, 1, with_for_update=True)
        control.dispatch_ready = True
        control.revision += 1
        s.add(
            LeaderLease(
                name="orchestrator",
                holder_id=holder,
                leader_epoch=1,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                revision=1,
            )
        )
        await s.flush()
    return task_id, run_id


async def test_assignment_exact_target_revoke_and_running_task(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    task_id, run_id = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        assignment = await svc.assign(
            s,
            OWNER,
            dto.AssignmentInput(
                task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["draft", "chat"]
            ),
        )
        assert (
            await svc.authorize_task(s, OWNER, task_id, bot.id, target.id, "draft", run_id=run_id)
        ).id == assignment.id
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await svc.authorize_task(s, OWNER, task_id, bot.id, target.id, "publish", run_id=run_id)
    async with transaction(sessionmaker) as s:
        await svc.revoke_assignment(s, OWNER, assignment.id, 1)
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await svc.authorize_task(s, OWNER, task_id, bot.id, target.id, "draft", run_id=run_id)


async def test_chat_context_has_quiet_chains_dedup_and_bounds(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    task_id, run_id = await running_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await svc.patch_registry(
            s,
            OWNER,
            bot.id,
            1,
            settings={
                "persona": {
                    "quiet_start": 0,
                    "quiet_end": 0,
                    "context_messages": 2,
                    "context_chars": 100,
                    "chain_limit": 1,
                }
            },
        )
        await svc.assign(
            s,
            OWNER,
            dto.AssignmentInput(
                task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["chat"]
            ),
        )
        message = dto.ChatInput(
            bot_id=bot.id,
            target_id=target.id,
            task_id=task_id,
            message_id=1,
            text="Привет",
            mentioned=True,
        )
        first = await svc.chat_context(s, OWNER, message)
        assert first["eligible"]
        repeat = await svc.chat_context(s, OWNER, message)
        assert not repeat["eligible"]
        another = await svc.chat_context(
            s, OWNER, message.model_copy(update={"message_id": 2, "text": "Что дальше?"})
        )
        assert not another["eligible"]
        assert len(another["messages"]) <= 2


async def test_stop_epoch_fences_assignment(sessionmaker):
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
        ctl = await svc.control(s)
        ctl.stop_epoch += 1
    with pytest.raises(SwarmError):
        async with transaction(sessionmaker) as s:
            await svc.authorize_task(s, OWNER, task_id, bot.id, target.id, "draft", run_id=run_id)
