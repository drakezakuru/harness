"""B3 на настоящем PostgreSQL: steer (accepted → delivered → applied раздельно), fence запуска, физическая остановка, живой runtime.

Реально: PostgreSQL (0085, права runtime, триггеры), tasks/leases C01, HarnessActuator + поток harness.loop + диспетчер, шлюз моделей.
Подставлено только: источник модели (httpx.MockTransport, детерминированный СИНТЕТИЧЕСКИЙ endpoint).
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.harness_control import HarnessOverrideEvidence
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.services import (
    harness_control,
    harness_events,
    leases,
    steering,
    tasks,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_harness_children_pg import harness_parent, spawn
from tests.integration.test_harness_runtime_pg import (  # noqa: F401 — фикстуры и помощники того же стенда
    OWNER,
    SCRIPT,
    _recorded,
    act,
    new_task,
    owner_sessions,
    runs_of,
    settle,
    store,
    task_row,
)
from tests.integration.test_harness_runtime_pg import (
    app_client as app_client,
)
from tests.integration.test_harness_runtime_pg import (
    chat_id as chat_id,
)
from tests.integration.test_harness_runtime_pg import (
    make_stack as make_stack,
)
from tests.integration.test_harness_runtime_pg import (
    node_id as node_id,
)
from tests.integration.test_harness_runtime_pg import (
    ready as ready,
)

pytestmark = pytest.mark.pg


async def parent(sessionmaker, owner_sessionmaker, **kw):
    return await harness_parent(sessionmaker, owner_sessionmaker, **kw)


async def add(sessionmaker, run, text_="не трогай README", kind="steer", **kw):
    async with transaction(sessionmaker) as s:
        return await steering.add(s, uuid.UUID(run.task_id), kind, text_, **kw)


async def deliver(sessionmaker, run):
    async with transaction(sessionmaker) as s:
        return await harness_control.deliver(s, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token)


async def ack(sessionmaker, run, ids):
    async with transaction(sessionmaker) as s:
        return await harness_control.acknowledge_applied(
            s, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, override_ids=[uuid.UUID(i) for i in ids])


async def listing(sessionmaker, run):
    async with transaction(sessionmaker) as s:
        return await steering.list_for_task(s, uuid.UUID(run.task_id))


async def phases(sessionmaker):
    async with transaction(sessionmaker) as s:
        return sorted((await s.execute(select(HarnessOverrideEvidence.phase, HarnessOverrideEvidence.run_id))).all())


# ---- accepted / delivered / applied раздельно -------------------------------------------------------------------------------

async def test_accepted_delivered_applied_are_separate_and_pending_is_not_an_ack(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    receipt = await add(sessionmaker, run)
    assert receipt["pending"] is True
    assert (await listing(sessionmaker, run))[0] | {"text": None} == {
        "override_id": receipt["override_id"], "kind": "steer", "text": None, "pending": True, "delivered": False, "applied": False}
    (item,) = await deliver(sessionmaker, run)
    assert str(item.override_id) == receipt["override_id"] and item.text == "не трогай README"
    row = (await listing(sessionmaker, run))[0]
    assert (row["pending"], row["delivered"], row["applied"]) == (True, True, False)  # чтение не consumed
    assert await ack(sessionmaker, run, [receipt["override_id"]]) == 1
    row = (await listing(sessionmaker, run))[0]
    assert (row["pending"], row["delivered"], row["applied"]) == (False, True, True)


async def test_repeated_read_and_repeated_ack_do_not_repeat_the_effect(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    receipt = await add(sessionmaker, run)
    first, again = await deliver(sessionmaker, run), await deliver(sessionmaker, run)
    assert [i.override_id for i in first] == [i.override_id for i in again]  # до ACK доставляется снова: эффекта ещё не было
    assert await ack(sessionmaker, run, [receipt["override_id"]]) == 1
    assert await ack(sessionmaker, run, [receipt["override_id"]]) == 0  # повторный ACK — не ошибка и не второе применение
    assert await deliver(sessionmaker, run) == ()  # после применения не выдаётся никогда
    kinds = [i["kind"] for i in (await page_events(sessionmaker, run))]
    assert kinds.count("steer_applied") == 1
    assert [p for p, _ in await phases(sessionmaker)].count("applied") == 1


async def page_events(sessionmaker, run):
    async with transaction(sessionmaker) as s:
        return (await harness_events.read(s, owner_id=run.owner_id, task_id=uuid.UUID(run.task_id))).items


async def test_explicit_applied_event_exists_and_pending_false_is_not_a_substitute(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    receipt = await add(sessionmaker, run)
    await deliver(sessionmaker, run)
    async with transaction(sessionmaker) as s:  # старый путь: чтение «потребило» указание
        s_task = await s.get(Task, uuid.UUID(run.task_id))
        assert s_task is not None
        await s.execute(text("UPDATE task_overrides SET consumed_at = now()"))
    row = (await listing(sessionmaker, run))[0]
    assert row["pending"] is False and row["applied"] is False  # consumed_at без доказательства применения — не applied
    assert [i for i in await page_events(sessionmaker, run) if i["kind"] == "steer_applied"] == []
    await ack(sessionmaker, run, [receipt["override_id"]])
    assert (await listing(sessionmaker, run))[0]["applied"] is True
    assert [i["kind"] for i in await page_events(sessionmaker, run)] == ["steer_applied"]


async def test_take_pending_does_not_consume_harness_overrides_but_still_serves_legacy(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await add(sessionmaker, run)
    async with transaction(sessionmaker) as s:
        assert await steering.take_pending(s, uuid.UUID(run.task_id)) is None
    assert (await listing(sessionmaker, run))[0]["pending"] is True  # чтение старым путём ничего не «применило»
    plain = await start_run(sessionmaker, owner_id=OWNER, holder_id=run.holder_id, prepare_dispatch=False)
    await add(sessionmaker, plain, "legacy")
    async with transaction(sessionmaker) as s:
        assert "legacy" in await steering.take_pending(s, uuid.UUID(plain.task_id))


# ---- fence запуска ---------------------------------------------------------------------------------------------------------

async def test_ack_requires_a_delivery_to_the_exact_run_and_a_live_token(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    receipt = await add(sessionmaker, run)
    with pytest.raises(SwarmError) as undelivered:
        await ack(sessionmaker, run, [receipt["override_id"]])
    assert undelivered.value.code is ErrorCode.not_found  # не доставлено — применить нельзя
    await deliver(sessionmaker, run)
    bad = type(run)(run.task_id, run.run_id, "wrong-token", run.holder_id, run.owner_id)
    for call in (deliver, lambda sm, r: ack(sm, r, [receipt["override_id"]])):
        with pytest.raises(SwarmError) as caught:
            await call(sessionmaker, bad)
        assert caught.value.code is ErrorCode.stale_run
    assert (await listing(sessionmaker, run))[0]["applied"] is False
    with pytest.raises(SwarmError) as empty:
        await ack(sessionmaker, run, [])
    assert empty.value.code is ErrorCode.validation_error


async def test_late_ack_of_a_revoked_old_run_is_refused_and_the_new_attempt_redelivers(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    receipt = await add(sessionmaker, run)
    await deliver(sessionmaker, run)
    async with transaction(sessionmaker) as s:  # отзыв lease (отмена/пауза/СТОП): старый запуск больше не владеет задачей
        assert await leases.revoke_lease(s, uuid.UUID(run.run_id))
    with pytest.raises(SwarmError) as late:
        await ack(sessionmaker, run, [receipt["override_id"]])
    assert late.value.code is ErrorCode.stale_run
    row = (await listing(sessionmaker, run))[0]
    assert (row["delivered"], row["applied"], row["pending"]) == (True, False, True)  # поздний ACK ничего не закрыл
    assert await phases(sessionmaker) == [("delivered", uuid.UUID(run.run_id))]


async def test_non_harness_task_cannot_use_the_control_path(sessionmaker):
    plain = await start_run(sessionmaker, owner_id=OWNER)
    await add(sessionmaker, plain)
    with pytest.raises(SwarmError) as caught:
        await deliver(sessionmaker, plain)
    assert caught.value.code is ErrorCode.unsupported_feature


async def test_evidence_is_immutable_and_runtime_cannot_update_or_delete(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await add(sessionmaker, run)
    await deliver(sessionmaker, run)
    async with transaction(sessionmaker) as s:
        with pytest.raises(Exception, match="permission denied"):
            await s.execute(text("UPDATE harness_override_evidence SET phase = 'applied'"))
    async with transaction(sessionmaker) as s:
        with pytest.raises(Exception, match="permission denied"):
            await s.execute(text("DELETE FROM harness_override_evidence"))
    async with transaction(owner_sessionmaker) as s:
        with pytest.raises(Exception, match="immutable"):
            await s.execute(text("UPDATE harness_override_evidence SET phase = 'applied'"))
    async with transaction(owner_sessionmaker) as s:  # applied один на override даже для другого запуска
        await s.execute(text("INSERT INTO harness_override_evidence SELECT override_id, 'applied', task_id, run_id, attempt_no, run_epoch, now() "
                             "FROM harness_override_evidence"))
    async with transaction(owner_sessionmaker) as s:
        with pytest.raises(Exception, match="uq_harness_override_applied|duplicate"):
            await s.execute(text("INSERT INTO harness_override_evidence SELECT override_id, 'applied', task_id, run_id, attempt_no, run_epoch, now() "
                                 "FROM harness_override_evidence WHERE phase = 'delivered'"))


# ---- идемпотентный override_id и обратная совместимость ---------------------------------------------------------------------------

async def test_client_override_id_makes_a_repeat_safe_and_a_different_body_a_conflict(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    oid = uuid.uuid4()
    a = await add(sessionmaker, run, override_id=oid)
    b = await add(sessionmaker, run, override_id=oid)
    assert a == b and a["override_id"] == str(oid)
    with pytest.raises(SwarmError) as caught:
        await add(sessionmaker, run, "другой текст", override_id=oid)
    assert caught.value.code is ErrorCode.idempotency_conflict
    other = await start_run(sessionmaker, owner_id=OWNER, holder_id=run.holder_id, prepare_dispatch=False)
    with pytest.raises(SwarmError):  # тот же id для другой задачи — конфликт, не чтение чужой записи
        await add(sessionmaker, other, override_id=oid)
    async with transaction(sessionmaker) as s:
        assert await s.scalar(select(func.count()).select_from(TaskOverride)) == 1


async def test_legacy_post_without_override_id_keeps_the_old_contract(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    one, two = await add(sessionmaker, run), await add(sessionmaker, run)
    assert set(one) == {"override_id", "kind", "pending"} and one["override_id"] != two["override_id"]  # повтор = новое указание


# ---- cancel/pause родителя при живом ребёнке, физическое состояние --------------------------------------------------------------------

async def test_cancel_of_parent_with_live_child_is_logical_first_and_physical_state_stays_unconfirmed(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    tid = uuid.UUID(run.task_id)
    async with owner_sessionmaker.begin() as s:  # runtime входил: квитанция записана, но физический выход не подтверждён
        await s.execute(text("UPDATE agent_runs SET adapter = COALESCE(adapter,'{}'::jsonb) || jsonb_build_object('harness_binding_v1', "
                             "jsonb_build_object('state','execution_unknown')) WHERE run_id = :r"), {"r": uuid.UUID(run.run_id)})
    async with transaction(sessionmaker) as s:
        snap = await tasks.get_task_snapshot(s, tid)
        await tasks.cancel_task(s, tid, expected_revision=snap.revision, subtree=True)
    async with transaction(sessionmaker) as s:
        view = await harness_control.control_view(s, owner_id=run.owner_id, task_id=tid)
        child_row = await s.get(Task, child.child_task_id)
    assert view["logical"]["state"] == "cancelled" and child_row.state == "cancelled"
    assert view["physical"]["state"] == "stopping" and view["physical"]["state"] not in harness_control.SETTLED_PHYSICAL
    events = await page_events(sessionmaker, run)
    # событие пишется от имени запуска: у ребёнка, который ещё не запускался, запуска нет и записи в потоке тоже нет
    assert [i["kind"] for i in events].count("task_cancelled") == 1


async def test_physical_state_follows_the_receipt_not_the_logical_cancel(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    tid = uuid.UUID(run.task_id)

    async def set_receipt(state, status="cancelled"):
        async with owner_sessionmaker.begin() as s:
            await s.execute(text("UPDATE agent_runs SET status = :st, finished_at = now(), adapter = COALESCE(adapter,'{}'::jsonb) || "
                                 "jsonb_build_object('harness_binding_v1', jsonb_build_object('state', CAST(:s AS text))) WHERE run_id = :r"),
                            {"r": uuid.UUID(run.run_id), "s": state, "st": status})
            await s.execute(text("UPDATE tasks SET active_run_id = NULL WHERE id = :t"), {"t": tid})

    async def state():
        async with transaction(sessionmaker) as s:
            runs = list((await s.scalars(select(AgentRun).where(AgentRun.task_id == tid).execution_options(populate_existing=True))).all())
            return harness_control.physical_state(runs)["state"], await _has_unreconciled(s, tid)

    await set_receipt("execution_unknown")
    assert await state() == ("unknown", True)  # run завершён, но отсутствие runtime не подтверждено — повторный bind заблокирован
    await set_receipt("quiescent")
    assert await state() == ("quiescent", False)


async def _has_unreconciled(session, tid):
    from swarmdeck.services import harness_runtime

    return await harness_runtime.has_unreconciled_run(session, tid)


async def test_pause_branch_keeps_the_tree_and_resume_returns_same_tasks_with_events(sessionmaker, owner_sessionmaker):
    from swarmdeck.services import swarm_ops

    run = await parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    tid = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as s:
        paused = await swarm_ops.pause_branch(s, tid)
    assert paused["paused"] == 2
    async with transaction(sessionmaker) as s:
        states = {r.id: r.state for r in (await s.scalars(select(Task).where(Task.root_id == tid))).all()}
        assert set(states.values()) == {"paused"} and set(states) == {tid, child.child_task_id}
        resumed = await swarm_ops.resume_branch(s, tid)
    assert resumed["resumed"] == 2
    async with transaction(sessionmaker) as s:
        again = {r.id: r.state for r in (await s.scalars(select(Task).where(Task.root_id == tid))).all()}
    assert set(again) == set(states) and "paused" not in again.values()  # те же Task, а не новые
    kinds = [i["kind"] for i in await page_events(sessionmaker, run)]
    assert kinds.count("task_paused") == 1 and kinds.count("task_resumed") == 1  # ребёнок без запуска записи не имеет


# ---- живой runtime: настоящий поток harness.loop, указание применяется ровно один раз, события в общем журнале ----------------------

async def _entered(stack, n=1):
    for _ in range(200):
        if stack.model.entered >= n:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("модель не вызвана")


async def test_live_runtime_applies_a_steer_once_acks_it_and_projects_events(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker, tmp_path
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await stack.worker.tick()
    await _entered(stack)
    posted = await app_client.post(f"/api/v1/royal/tasks/{task_id}/steer", json={"text": "пиши только в src/"}, headers=headers)
    assert posted.status_code == 200 and posted.json()["pending"] is True
    stack.model.gate.set()

    async def finished():
        return (await task_row(sessionmaker, task_id)).state == "done"

    await settle(stack.worker, finished)
    (run,) = await runs_of(sessionmaker, task_id)
    items = (await app_client.get(f"/api/v1/royal/tasks/{task_id}/steer", headers=headers)).json()["items"]
    assert [(i["pending"], i["delivered"], i["applied"]) for i in items] == [(False, True, True)]
    async with transaction(sessionmaker) as s:
        evidence = (await s.execute(select(HarnessOverrideEvidence.phase, HarnessOverrideEvidence.run_id))).all()
    assert sorted(evidence) == [("applied", run.run_id), ("delivered", run.run_id)]  # ровно один запуск, по разу
    # Каталог попытки: runs/<task_id>/attempt-<N>, имя сессии постоянное (см. HARNESS_SESSION_ID).
    checkpoint = json.loads(
        (tmp_path / "runs" / str(task_id) / f"attempt-{run.attempt_no}" / "session" / "session" / "checkpoint.json")
        .read_text("utf-8")
    )
    assert sum("пиши только в src/" in m["content"] for m in checkpoint["messages"]) == 1 and checkpoint["unacked_steers"] == []
    page = (await app_client.get(f"/api/v1/royal/tasks/{task_id}/events?limit=500", headers=headers)).json()
    kinds = [i["kind"] for i in page["items"]]
    assert kinds.count("steer_applied") == 1 and "steer_in_context" in kinds and "run_start" in kinds and "agent_report" in kinds and kinds.count("step_done") >= 2
    runtime = [i["source_seq"] for i in page["items"] if i["source"] == "runtime"]
    assert runtime == sorted(set(runtime)) and runtime[0] == 1  # стабильные seq источника без дублей
    assert {i["run_id"] for i in page["items"]} == {str(run.run_id)}
    await settle(stack.worker, lambda: _quiescent(sessionmaker, task_id))
    control = (await app_client.get(f"/api/v1/royal/tasks/{task_id}/control", headers=headers)).json()
    assert control["logical"]["state"] == "done" and control["physical"]["state"] == "quiescent"


async def _quiescent(sessionmaker, task_id):
    async with transaction(sessionmaker) as s:
        runs = list((await s.scalars(select(AgentRun).where(AgentRun.task_id == task_id).execution_options(populate_existing=True))).all())
    return bool(runs) and harness_control.physical_state(runs)["state"] == "quiescent"


async def test_live_cancel_stops_before_the_next_model_call_and_the_last_event_is_delivered(
    make_stack, ready, app_client, node_id, chat_id, sessionmaker
):
    headers, ref = ready
    stack = await make_stack(SCRIPT)
    stack.model.gate = asyncio.Event()
    task_id = await new_task(app_client, headers, node_id, chat_id, ref)
    await stack.worker.tick()
    await _entered(stack)
    async with transaction(sessionmaker) as s:
        snap = await tasks.get_task_snapshot(s, task_id)
        await tasks.cancel_task(s, task_id, expected_revision=snap.revision)
    assert (await task_row(sessionmaker, task_id)).state == "cancelled"  # логически — сразу
    control = (await app_client.get(f"/api/v1/royal/tasks/{task_id}/control", headers=headers)).json()
    assert control["logical"]["state"] == "cancelled" and control["physical"]["state"] != "quiescent"  # физически — отдельно
    stack.model.gate.set()
    await settle(stack.worker, lambda: _quiescent(sessionmaker, task_id), wait_seconds=30)
    assert stack.model.entered == 1  # после отмены вторая модель не вызывалась
    page = (await app_client.get(f"/api/v1/royal/tasks/{task_id}/events?limit=500", headers=headers)).json()
    kinds = [i["kind"] for i in page["items"]]
    assert "task_cancelled" in kinds and kinds[-1] == "agent_report"  # последнее событие runtime дописано ПОСЛЕ логической отмены
    stream = await app_client.get(f"/api/v1/royal/tasks/{task_id}/stream", headers=headers)
    assert stream.text.count("event: end") == 1 and "agent_report" in stream.text
