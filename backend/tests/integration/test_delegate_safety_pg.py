"""L10 на настоящем PostgreSQL: остановка дерева с квитанциями, повторная отмена, ребёнок после смерти
родителя, steer из сессии-прародителя, HMAC-хэндл ребёнка и честный UNKNOWN без квитанции quiescence.

Реально: PostgreSQL, tasks.spawn_child/cancel_task, leases.start_task, квитанции 0099, права runtime.
Подставлено только: events.emit (recorded_events) и harness-контекст задачи (синтетика, как в соседних тестах)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.delegate_safety import DelegateCancelReceipt
from swarmdeck.core.models.harness_children import HarnessChildDelivery
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.services import delegate_safety as ds
from swarmdeck.services import harness_bindings, harness_control, leases, steering, tasks
from swarmdeck.services import harness_children as hc
from swarmdeck.testing.factories import digest
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_api_tasks import command
from tests.integration.test_harness_children_pg import start_child_run

pytestmark = pytest.mark.pg
KEY = b"k" * 32
CTX = {"execution": "harness", "server_id": str(uuid.uuid4()), "chat_session_id": str(uuid.uuid4()),
       "workspace_revision": "registry:synthetic"}


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def harness_parent(sessionmaker, owner_sessionmaker, **kw):
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn", "llm.free"), **kw)
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET params = :p, role = 'coder' WHERE id = :i"),
                              {"p": json.dumps({"harness_v1": CTX}), "i": uuid.UUID(run.task_id)})
    return run


async def spawn(sessionmaker, run, key, role="coder"):
    async with transaction(sessionmaker) as session:
        return await hc.spawn(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                              run_token=run.run_token, key=key, role=role, goal="цель")


async def state_of(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return (await session.get(Task, task_id, populate_existing=True)).state


async def test_owner_http_steers_and_stops_child_of_terminal_parent(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    root = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, root)
        stopped = await tasks.cancel_task(session, root, expected_revision=snap.revision)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(run.owner_id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/v1/royal/tasks/{root}"
        steer = {"text": "проверь результат", "override_id": str(uuid.uuid4())}
        first_steer = await client.post(f"{path}/steer", json=steer)
        assert first_steer.status_code == 200, first_steer.text
        assert (await client.post(f"{path}/steer", json=steer)).json() == first_steer.json()
        child_steer = await client.get(f"/api/v1/royal/tasks/{child.child_task_id}/steer")
        assert child_steer.status_code == 200
        items = child_steer.json()["items"]
        assert len(items) == 1 and items[0]["pending"] and not items[0]["applied"]
        body = command({"subtree": False}, revision=stopped.revision)
        cancel = await client.post(f"/api/tasks/{root}/cancel", json=body)
        assert cancel.status_code == 200, cancel.text
        replay = await client.post(f"/api/tasks/{root}/cancel", json=body)
        assert replay.status_code == 200 and replay.json()["replayed"]
        view = await client.get(f"{path}/delegation", params={"request_id": body["command_id"]})
        assert view.status_code == 200, view.text
        states = {v["task_id"]: v["status"] for v in view.json()["statuses"]}
        assert states[str(child.child_task_id)] == "CANCELLED"
        assert states[str(root)] == "CANCEL_REQUESTED"
        receipts = {r["task_id"]: r for r in view.json()["cancel_receipts"]}
        assert len(receipts) == 2 and receipts[str(child.child_task_id)]["final_state"] == "cancelled"
        assert receipts[str(root)]["already_terminal"]


async def test_owner_http_delivers_steer_and_waits_for_running_child_stop_ack(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    started = await start_child_run(sessionmaker, owner_sessionmaker, child.child_task_id)
    root = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, root)
        stopped = await tasks.cancel_task(session, root, expected_revision=snap.revision)
    run_ref = dict(task_id=child.child_task_id, run_id=uuid.UUID(started.run_id), run_token=started.run_token)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(run.owner_id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/v1/royal/tasks/{root}"
        steer = await client.post(f"{path}/steer", json={"text": "проверь результат"})
        assert steer.status_code == 200, steer.text
        override_id = uuid.UUID(steer.json()["override_id"])
        async with transaction(sessionmaker) as session:
            (instruction,) = await harness_control.deliver(session, **run_ref)
            assert (instruction.override_id, instruction.text) == (override_id, "проверь результат")
            assert await harness_control.acknowledge_applied(session, **run_ref, override_ids=[override_id]) == 1
        listing = await client.get(f"/api/v1/royal/tasks/{child.child_task_id}/steer")
        assert listing.status_code == 200, listing.text
        (item,) = listing.json()["items"]
        assert (item["pending"], item["delivered"], item["applied"]) == (False, True, True)
        body = command({"subtree": False}, revision=stopped.revision)
        cancel = await client.post(f"/api/tasks/{root}/cancel", json=body)
        assert cancel.status_code == 200, cancel.text

        async def child_view():
            response = await client.get(f"{path}/delegation", params={"request_id": body["command_id"]})
            assert response.status_code == 200, response.text
            delegation = response.json()
            status = next(v["status"] for v in delegation["statuses"] if v["task_id"] == str(child.child_task_id))
            receipt = next(r for r in delegation["cancel_receipts"] if r["task_id"] == str(child.child_task_id))
            return status, receipt

        status, receipt = await child_view()
        assert status == "CANCEL_REQUESTED"
        assert receipt["revoked_run_id"] == started.run_id and receipt["final_state"] == "cancelled"
        async with transaction(sessionmaker) as session:
            await leases.confirm_run_stopped(session, started.run_id)
        assert await child_view() == ("CANCELLED", receipt)


# ---- остановка дерева: квитанции, а не надежда -----------------------------------------------------------

async def test_stop_subtree_cancels_children_and_confirms_each_with_a_receipt(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    c1 = await spawn(sessionmaker, run, "root.1")
    c2 = await spawn(sessionmaker, run, "root.2", role="researcher")
    owner = run.owner_id
    async with transaction(sessionmaker) as session:
        result = await ds.stop_subtree(session, owner_id=owner, root_task_id=uuid.UUID(run.task_id),
                                       reason="СТОП владельца")
    assert result.cancelled_now == 3
    assert {r.task_id for r in result.receipts} == {uuid.UUID(run.task_id), c1.child_task_id, c2.child_task_id}
    for tid in (uuid.UUID(run.task_id), c1.child_task_id, c2.child_task_id):
        assert await state_of(sessionmaker, tid) == "cancelled"
    by_task = {r.task_id: r for r in result.receipts}
    assert by_task[uuid.UUID(run.task_id)].revoked_run_id == uuid.UUID(run.run_id)  # запуск родителя отозван
    assert by_task[uuid.UUID(run.task_id)].from_state == "running"
    assert by_task[c1.child_task_id].from_state == "queued" and by_task[c1.child_task_id].revoked_run_id is None
    async with transaction(sessionmaker) as session:
        stored = await ds.cancel_receipts(session, owner_id=owner, root_task_id=uuid.UUID(run.task_id))
        run_row = await session.get(AgentRun, uuid.UUID(run.run_id), populate_existing=True)
    assert {r.task_id for r in stored} == set(by_task)
    assert run_row.status == "stopping" and run_row.lease_state == "revoked"
    # статусы: дети без запусков — CANCELLED; родитель с неподтверждённой остановкой runtime — CANCEL_REQUESTED
    async with transaction(sessionmaker) as session:
        views = {v.task_id: v for v in await ds.tree_statuses(session, owner_id=owner, root_task_id=uuid.UUID(run.task_id))}
    assert views[c1.child_task_id].status is ds.ChildStatus.CANCELLED
    assert views[c2.child_task_id].status is ds.ChildStatus.CANCELLED
    assert views[uuid.UUID(run.task_id)].status is ds.ChildStatus.CANCEL_REQUESTED


async def test_repeat_stop_with_same_request_is_idempotent_and_new_request_confirms_without_recancelling(
    sessionmaker, owner_sessionmaker
):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    request = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        first = await ds.stop_subtree(session, owner_id=owner, root_task_id=root, request_id=request)
    async with transaction(sessionmaker) as session:
        revisions = {t.id: t.revision for t in (await session.scalars(select(Task).where(Task.root_id == root))).all()}
    async with transaction(sessionmaker) as session:
        again = await ds.stop_subtree(session, owner_id=owner, root_task_id=root, request_id=request)
    assert again.receipts == first.receipts and again.request_id == request
    async with transaction(sessionmaker) as session:
        count = len((await session.scalars(select(DelegateCancelReceipt).where(
            DelegateCancelReceipt.root_task_id == root))).all())
        after = {t.id: t.revision for t in (await session.scalars(select(Task).where(Task.root_id == root))).all()}
    assert count == 2 and after == revisions  # ни новых квитанций, ни новых ревизий
    async with transaction(sessionmaker) as session:
        other = await ds.stop_subtree(session, owner_id=owner, root_task_id=root)  # новый запрос после смерти дерева
    assert other.request_id != request and other.cancelled_now == 0
    assert all(r.already_terminal for r in other.receipts)
    assert await state_of(sessionmaker, child.child_task_id) == "cancelled"


async def test_stop_request_id_is_scoped_to_the_target_subtree(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    request = uuid.uuid4()

    async def stop(target):
        async with transaction(sessionmaker) as session:
            return await ds.stop_subtree(session, owner_id=owner, root_task_id=target, request_id=request)

    child_stop = await stop(child.child_task_id)
    assert child_stop.cancelled_now == 1
    (original,) = child_stop.receipts
    assert original.from_state == "queued" and not original.already_terminal
    assert await state_of(sessionmaker, root) == "running"

    root_stop = await stop(root)
    assert root_stop.cancelled_now == 1
    receipts = {r.task_id: r for r in root_stop.receipts}
    assert set(receipts) == {root, child.child_task_id}
    assert receipts[child.child_task_id].already_terminal
    assert receipts[child.child_task_id].from_state == "cancelled"
    for result in (child_stop, root_stop):
        replay = await stop(result.root_task_id)
        assert replay.cancelled_now == 0 and replay.receipts == result.receipts


async def test_child_after_parent_death_is_still_stopped_and_readable(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, root)
        await tasks.cancel_task(session, root, expected_revision=snap.revision, subtree=False)  # родитель умер, ребёнок жив
    assert await state_of(sessionmaker, child.child_task_id) == "queued"
    async with transaction(sessionmaker) as session:
        view = await ds.status(session, owner_id=owner, task_id=child.child_task_id)
    assert view.status is ds.ChildStatus.PENDING  # статус ребёнка читается и после смерти родителя
    async with transaction(sessionmaker) as session:
        result = await ds.stop_subtree(session, owner_id=owner, root_task_id=root)
    assert result.cancelled_now == 1
    receipt = next(r for r in result.receipts if r.task_id == child.child_task_id)
    assert receipt.from_state == "queued" and receipt.final_state == "cancelled" and not receipt.already_terminal
    assert await state_of(sessionmaker, child.child_task_id) == "cancelled"
    root_receipt = next(r for r in result.receipts if r.task_id == root)
    assert root_receipt.already_terminal and root_receipt.final_state == "cancelled"


async def test_stop_and_steer_reach_grandchild_when_both_ancestors_are_dead(sessionmaker, owner_sessionmaker):
    """Глубина 2: корень и промежуточный родитель терминальны, внук жив — остановка и указание доходят до него."""
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn", "llm.free"))
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, root)
        mid = await tasks.spawn_child(session, root, run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                                      expected_revision=snap.revision, child_request_id=uuid.uuid4(), role="coder",
                                      goal="промежуточный", capabilities=("task.control", "children.spawn"))
    mid_id = uuid.UUID(mid.child_task.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, mid_id)
        started = await leases.start_task(session, mid_id, expected_revision=snap.revision, holder_id=run.holder_id,
                                          prompt_bundle_id=uuid.uuid4(), adapter_digest=digest("test-adapter"),
                                          capabilities=("task.control", "children.spawn"))
        await leases.heartbeat(session, started.run_token)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, mid_id)
        leaf = await tasks.spawn_child(session, mid_id, run_id=uuid.UUID(started.run_id), run_token=started.run_token,
                                       expected_revision=snap.revision, child_request_id=uuid.uuid4(),
                                       role="researcher", goal="внук")
    leaf_id = uuid.UUID(leaf.child_task.task_id)
    async with transaction(sessionmaker) as session:  # оба предка умирают, внук остаётся жить
        snap = await tasks.get_task_snapshot(session, root)
        await tasks.cancel_task(session, root, expected_revision=snap.revision, subtree=False)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, mid_id)
        await tasks.cancel_task(session, mid_id, expected_revision=snap.revision, subtree=False)
    assert await state_of(sessionmaker, leaf_id) == "queued"
    async with transaction(sessionmaker) as session:
        delivered = await ds.steer_subtree(session, owner_id=owner, root_task_id=root, kind="steer", text="внук, живи")
    by_task = {d.task_id: d for d in delivered}
    assert by_task[root].override_id is None and by_task[mid_id].override_id is None
    assert by_task[leaf_id].override_id is not None
    async with transaction(sessionmaker) as session:
        rows = (await session.scalars(select(TaskOverride).where(TaskOverride.task_id == leaf_id))).all()
    assert len(rows) == 1 and rows[0].text == "внук, живи"
    async with transaction(sessionmaker) as session:
        result = await ds.stop_subtree(session, owner_id=owner, root_task_id=root)
    assert result.cancelled_now == 1
    assert {r.task_id for r in result.receipts} == {root, mid_id, leaf_id}
    receipt = next(r for r in result.receipts if r.task_id == leaf_id)
    assert receipt.from_state == "queued" and receipt.final_state == "cancelled" and not receipt.already_terminal
    assert all(r.already_terminal for r in result.receipts if r.task_id != leaf_id)
    assert await state_of(sessionmaker, leaf_id) == "cancelled"


async def test_receipts_are_immutable_for_runtime(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        await ds.stop_subtree(session, owner_id=owner, root_task_id=root)
    # первый пояс: у runtime нет прав UPDATE/DELETE вовсе
    for sql in ("UPDATE delegate_cancel_receipts SET reason = 'x' WHERE root_task_id = :r",
                "DELETE FROM delegate_cancel_receipts WHERE root_task_id = :r"):
        with pytest.raises(Exception, match="permission denied"):
            async with transaction(sessionmaker) as session:
                await session.execute(text(sql), {"r": root})
    # второй пояс: даже привилегированная сессия не меняет квитанции (триггер неизменяемости)
    for sql in ("UPDATE delegate_cancel_receipts SET reason = 'x' WHERE root_task_id = :r",
                "DELETE FROM delegate_cancel_receipts WHERE root_task_id = :r"):
        with pytest.raises(Exception, match="immutable"):
            async with owner_sessionmaker.begin() as session:
                await session.execute(text(sql), {"r": root})


async def test_stop_of_foreign_tree_is_not_found(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:
            await ds.stop_subtree(session, owner_id=uuid.uuid4(), root_task_id=uuid.UUID(run.task_id))
    assert caught.value.code is ErrorCode.not_found
    assert await state_of(sessionmaker, uuid.UUID(run.task_id)) == "running"


# ---- steer из сессии-прародителя ------------------------------------------------------------------------

async def test_owner_steer_reaches_live_children_and_skips_the_dead_one(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    live = await spawn(sessionmaker, run, "root.1")
    dead = await spawn(sessionmaker, run, "root.2")
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, dead.child_task_id)
        await tasks.cancel_task(session, dead.child_task_id, expected_revision=snap.revision)
    async with transaction(sessionmaker) as session:
        delivered = await ds.steer_subtree(session, owner_id=owner, root_task_id=root, kind="steer",
                                           text="смени фокус на проверку")
    by_task = {d.task_id: d for d in delivered}
    assert by_task[root].override_id is not None and by_task[live.child_task_id].override_id is not None
    assert by_task[dead.child_task_id].override_id is None  # мёртвому указание не доставляется
    async with transaction(sessionmaker) as session:
        rows = (await session.scalars(select(TaskOverride).where(TaskOverride.task_id == live.child_task_id))).all()
        pending_root = await steering.list_for_task(session, root, owner_id=owner)
    assert len(rows) == 1 and rows[0].text == "смени фокус на проверку" and rows[0].consumed_at is None
    assert any(r["override_id"] == str(by_task[root].override_id) and r["pending"] for r in pending_root)


async def test_steer_after_parent_death_still_reaches_the_live_child(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    owner, root = run.owner_id, uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, root)
        await tasks.cancel_task(session, root, expected_revision=snap.revision, subtree=False)
    async with transaction(sessionmaker) as session:
        delivered = await ds.steer_subtree(session, owner_id=owner, root_task_id=root, kind="steer", text="живи")
    by_task = {d.task_id: d for d in delivered}
    assert by_task[root].override_id is None and by_task[child.child_task_id].override_id is not None
    async with transaction(sessionmaker) as session:
        rows = (await session.scalars(select(TaskOverride).where(TaskOverride.task_id == child.child_task_id))).all()
    assert len(rows) == 1 and rows[0].text == "живи"


# ---- capability-хэндл ребёнка ----------------------------------------------------------------------------

async def test_child_handle_is_issued_to_the_parent_run_and_reads_the_child(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1", role="researcher")
    async with transaction(sessionmaker) as session:
        handle = await ds.issue_child_handle(session, KEY, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                             run_token=run.run_token, child_task_id=child.child_task_id)
    claims = ds.verify_handle(KEY, handle, parent_task_id=uuid.UUID(run.task_id), child_task_id=child.child_task_id)
    assert claims.role == "researcher" and "children.spawn" not in claims.capabilities
    async with transaction(sessionmaker) as session:
        view = await ds.collect_with_handle(session, KEY, handle=handle, parent_task_id=uuid.UUID(run.task_id),
                                            child_task_id=child.child_task_id)
    assert view.task_id == child.child_task_id and view.status is ds.ChildStatus.PENDING


async def test_foreign_or_tampered_handle_is_rejected_at_the_service(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    c1 = await spawn(sessionmaker, run, "root.1")
    c2 = await spawn(sessionmaker, run, "root.2")
    async with transaction(sessionmaker) as session:
        h1 = await ds.issue_child_handle(session, KEY, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                         run_token=run.run_token, child_task_id=c1.child_task_id)
    # подделка подписи: меняем ПЕРВЫЙ символ — он целиком кодирует старшие биты первого байта,
    # тогда как последний символ base64url несёт незначащие биты и может не менять байты вовсе
    body, sig = h1[len("dh1."):].split(".")
    tampered = "dh1." + body + "." + ("A" if sig[0] != "A" else "B") + sig[1:]
    for bad_handle, bad_child in ((h1, c2.child_task_id), (tampered, c1.child_task_id)):
        async with transaction(sessionmaker) as session:
            with pytest.raises(SwarmError) as caught:
                await ds.collect_with_handle(session, KEY, handle=bad_handle, parent_task_id=uuid.UUID(run.task_id),
                                             child_task_id=bad_child)
        assert caught.value.code is ErrorCode.forbidden
    # хэндл, выданный другому родителю, не читает этого ребёнка даже с верной парой (parent, child)
    other = await harness_parent(sessionmaker, owner_sessionmaker, holder_id=run.holder_id, prepare_dispatch=False)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:
            await ds.collect_with_handle(session, KEY, handle=h1, parent_task_id=uuid.UUID(other.task_id),
                                         child_task_id=c1.child_task_id)
    assert caught.value.code is ErrorCode.forbidden


async def test_handle_requires_a_live_parent_run_and_a_real_spawn_receipt(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    other = await harness_parent(sessionmaker, owner_sessionmaker, holder_id=run.holder_id, prepare_dispatch=False)
    other_child = await spawn(sessionmaker, other, "root.1")
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:  # чужой токен запуска
            await ds.issue_child_handle(session, KEY, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                        run_token="wrong-token", child_task_id=child.child_task_id)
    assert caught.value.code is ErrorCode.stale_run
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:  # ребёнок другого дерева
            await ds.issue_child_handle(session, KEY, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                        run_token=run.run_token, child_task_id=other_child.child_task_id)
    assert caught.value.code is ErrorCode.forbidden
    async with transaction(sessionmaker) as session:
        await ds.stop_subtree(session, owner_id=run.owner_id, root_task_id=uuid.UUID(run.task_id))
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as caught:  # отозванный запуск родителя хэндл не получает
            await ds.issue_child_handle(session, KEY, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                        run_token=run.run_token, child_task_id=child.child_task_id)
    assert caught.value.code is ErrorCode.stale_run


# ---- неизвестность не маскируется под успех --------------------------------------------------------------

@pytest.mark.parametrize("cancelled_attempt", [False, True], ids=["no-attempt", "cancelled-attempt"])
async def test_done_child_without_successful_attempt_is_not_reported_or_delivered_as_success(
    sessionmaker, owner_sessionmaker, cancelled_attempt
):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    if cancelled_attempt:
        started = await start_child_run(sessionmaker, owner_sessionmaker, child.child_task_id)
        async with transaction(sessionmaker) as session:
            snap = await tasks.get_task_snapshot(session, child.child_task_id)
            await tasks.cancel_task(session, child.child_task_id, expected_revision=snap.revision)
            await leases.confirm_run_stopped(session, started.run_id)
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET state = 'done', result_outcome = 'completed' WHERE id = :i"),
                              {"i": child.child_task_id})
    app = create_app(sessionmaker, FixedOwnerAuthenticator(run.owner_id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/royal/tasks/{run.task_id}/delegation")
    assert response.status_code == 200, response.text
    status = next(v for v in response.json()["statuses"] if v["task_id"] == str(child.child_task_id))
    assert (status["logical_state"], status["status"]) == ("done", "UNKNOWN")
    assert status["outcome"] is None
    assert status["physical"]["state"] in ({"not_entered", "quiescent"} if cancelled_attempt else {"none"})

    async with transaction(sessionmaker) as session:
        (collected,) = await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                        run_token=run.run_token, child_ids=[child.child_task_id])
    assert (collected.status, collected.terminal, collected.outcome) == (ds.ChildStatus.UNKNOWN, False, None)
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(HarnessChildDelivery.child_run_id).where(
            HarnessChildDelivery.child_task_id == child.child_task_id)) is None


async def test_done_child_without_quiescence_receipt_is_unknown_until_confirmed(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    owner = run.owner_id
    now = datetime.now(UTC)
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET state = 'done', result_outcome = 'completed' WHERE id = :i"),
                              {"i": child.child_task_id})
        session.add(AgentRun(run_id=uuid.uuid4(), task_id=child.child_task_id, attempt_no=1, lease_id=uuid.uuid4(),
                             holder_id=uuid.uuid4(), status="finished", lease_state="revoked", run_epoch=1,
                             leader_epoch=7, stop_epoch=0, restore_epoch=0, policy_revision=1,
                             token_hash="sha256:" + hashlib.sha256(b"synthetic").hexdigest(),
                             expires_at=now + timedelta(hours=1), finished_at=now,
                             adapter={harness_bindings.NAMESPACE: {"state": "execution_unknown"}}))
    async with transaction(sessionmaker) as session:
        view = await ds.status(session, owner_id=owner, task_id=child.child_task_id)
        (collected,) = await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id),
                                        run_token=run.run_token, child_ids=[child.child_task_id])
    assert view.logical_state == "done" and view.status is ds.ChildStatus.UNKNOWN  # успех не маскирует неизвестность
    assert view.outcome is None
    assert (collected.status, collected.terminal, collected.outcome) == (ds.ChildStatus.UNKNOWN, False, None)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/v1/royal/tasks/{run.task_id}/delegation")
    assert response.status_code == 200, response.text
    status = next(v for v in response.json()["statuses"] if v["task_id"] == str(child.child_task_id))
    assert (status["logical_state"], status["status"], status["physical"]["state"]) == ("done", "UNKNOWN", "unknown")
    assert status["outcome"] is None
    async with owner_sessionmaker.begin() as session:
        await session.execute(text(
            "UPDATE agent_runs SET adapter = jsonb_build_object(CAST(:ns AS text), '{\"state\": \"quiescent\"}'::jsonb) "
            "WHERE task_id = :i"),
            {"i": child.child_task_id, "ns": harness_bindings.NAMESPACE})
    async with transaction(sessionmaker) as session:
        view = await ds.status(session, owner_id=owner, task_id=child.child_task_id)
    assert view.status is ds.ChildStatus.SUCCEEDED  # квитанция подтвердила отсутствие runtime — теперь успех виден
    assert view.outcome == "completed"
