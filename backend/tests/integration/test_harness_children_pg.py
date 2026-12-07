"""B2 на настоящем PostgreSQL: долговечные дети harness — порождение через C01, ключи, ожидание, доставка, дерево, слияние.

Реально: PostgreSQL, tasks.spawn_child/wait_for_children/finish_task, квитанции 0084, права runtime, диспетчер, HarnessActuator,
потоки harness.loop, отдельные рабочие каталоги, публикация результатов. Подставлено только: источник модели
(httpx.MockTransport, детерминированный СИНТЕТИЧЕСКИЙ endpoint). Проводка ChildBridge в HarnessActuator — на уровне теста
(подкласс + обёртка run_server_task): `runtime/harness.py` вне scope этого этапа.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import func, select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.harness_children import HarnessChild, HarnessChildDelivery
from swarmdeck.services import harness_bindings, harness_results, harness_runtime, leases, tasks
from swarmdeck.services import harness_children as hc
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_harness_runtime_pg import (  # noqa: F401 — фикстуры и помощники того же стенда
    OWNER,
    Model,
    _recorded,
    act,
    app_client,
    chat_id,
    make_stack,
    new_task,
    node_id,
    owner_sessions,
    ready,
    runs_of,
    settle,
    store,
    task_row,
)

pytestmark = pytest.mark.pg
CTX = {"execution": "harness", "server_id": str(uuid.uuid4()), "chat_session_id": str(uuid.uuid4()),
       "workspace_revision": "registry:synthetic"}


@pytest.fixture(autouse=True)
def delegation_key(tmp_path, monkeypatch):
    path = tmp_path / "delegation.key"
    path.touch(mode=0o600)
    path.write_bytes(b"t" * 32)
    monkeypatch.setenv("SWARMDECK_HMAC_KEY_FILE", str(path))


async def harness_parent(sessionmaker, owner_sessionmaker, **kw):
    """Работающая корневая harness-задача с правом порождения (синтетика; контекст прописан в обход, как в соседних тестах)."""
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn", "llm.free"), **kw)
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET params = :p, role = 'coder' WHERE id = :i"),
                              {"p": json.dumps({"harness_v1": CTX}), "i": uuid.UUID(run.task_id)})
    return run


async def spawn(sessionmaker, run, key, goal="цель", role="coder"):
    async with transaction(sessionmaker) as session:
        return await hc.spawn(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                              key=key, role=role, goal=goal)


async def counts(sessionmaker, root):
    async with transaction(sessionmaker) as session:
        tasks_n = await session.scalar(select(func.count()).select_from(Task).where(Task.root_id == uuid.UUID(root), Task.parent_id.is_not(None)))
        receipts = await session.scalar(select(func.count()).select_from(HarnessChild))
        return tasks_n, receipts


async def test_missing_capability_key_rolls_back_spawn(sessionmaker, owner_sessionmaker, monkeypatch):
    from sqwidix.port import ToolError

    monkeypatch.delenv("SWARMDECK_HMAC_KEY_FILE")
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    bridge = hc.ChildBridge(sessionmaker, asyncio.get_running_loop(), task_id=uuid.UUID(run.task_id),
                            run_id=uuid.UUID(run.run_id), run_token=run.run_token)
    with pytest.raises(ToolError, match="authority_unavailable"):
        await asyncio.to_thread(bridge.spawn, "root.1", "coder", "цель")
    assert await counts(sessionmaker, run.task_id) == (0, 0)


async def test_bridge_requires_capability_key_on_resume(sessionmaker, owner_sessionmaker, monkeypatch):
    from sqwidix.port import ToolError

    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    bridge = hc.ChildBridge(sessionmaker, asyncio.get_running_loop(), task_id=uuid.UUID(run.task_id),
                            run_id=uuid.UUID(run.run_id), run_token=run.run_token)
    ids = [str(child.child_task_id)]
    monkeypatch.delenv("SWARMDECK_HMAC_KEY_FILE")
    for operation in (bridge.collect, bridge.wait):
        with pytest.raises(ToolError, match="authority_unavailable"):
            await asyncio.to_thread(operation, ids)
    async with transaction(sessionmaker) as session:
        parent = await session.get(Task, uuid.UUID(run.task_id))
        assert parent.state == "running" and parent.active_run_id == uuid.UUID(run.run_id)


# ---- порождение: ключ, параллельный повтор, падения -------------------------------------------------------------------

async def test_concurrent_repeats_of_one_spawn_key_create_exactly_one_child(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    results = await asyncio.gather(*[spawn(sessionmaker, run, "root.1", goal=f"цель {i}") for i in range(6)],
                                   return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    assert ok and len({r.child_task_id for r in ok}) == 1  # все видят одну и ту же задачу
    assert sum(1 for r in ok if not r.existing) == 1  # создал ровно один
    assert all(r.goal == next(x.goal for x in ok if not x.existing) for r in ok)  # прежняя цель главнее новой
    assert await counts(sessionmaker, run.task_id) == (1, 1)
    second = await spawn(sessionmaker, run, "root.2")
    assert second.child_task_id != ok[0].child_task_id and await counts(sessionmaker, run.task_id) == (2, 2)


async def test_child_carries_the_harness_context_and_cannot_spawn(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    async with transaction(sessionmaker) as session:
        row = await session.get(Task, child.child_task_id)
        assert row.params["harness_v1"] == CTX and "children.spawn" not in row.params["capability_ceiling"]
        assert (row.parent_id, row.depth, row.source) == (uuid.UUID(run.task_id), 1, "spawn")
        caps = harness_runtime.harness_capabilities(row.role, important=False, ceiling=row.params["capability_ceiling"])
    assert caps is not None and "children.spawn" not in caps and "task.control" in caps


async def test_crash_between_child_insert_and_receipt_leaves_nothing_and_the_retry_creates_one(
    sessionmaker, owner_sessionmaker, monkeypatch
):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    real = hc.pg_insert

    def boom(*a, **kw):
        raise RuntimeError("процесс упал после INSERT ребёнка")

    monkeypatch.setattr(hc, "pg_insert", boom)
    with pytest.raises(RuntimeError):
        await spawn(sessionmaker, run, "root.1")
    monkeypatch.setattr(hc, "pg_insert", real)
    assert await counts(sessionmaker, run.task_id) == (0, 0)  # транзакция откатила и ребёнка, и квитанцию
    first = await spawn(sessionmaker, run, "root.1")
    # падение после commit, до чекпоинта родителя: повтор того же ключа возвращает ту же задачу
    again = await spawn(sessionmaker, run, "root.1")
    assert (again.child_task_id, again.existing) == (first.child_task_id, True)
    assert await counts(sessionmaker, run.task_id) == (1, 1)


async def test_spawn_refuses_foreign_roles_bad_keys_and_non_harness_parents(sessionmaker, owner_sessionmaker):
    holder = uuid.uuid4()
    plain = await start_run(sessionmaker, capabilities=("task.control", "children.spawn"), holder_id=holder)
    run = await harness_parent(sessionmaker, owner_sessionmaker, holder_id=holder, prepare_dispatch=False)
    for key, role in (("bad key", "coder"), ("root.1", "browser"), ("root.1", "lead")):
        with pytest.raises(SwarmError) as caught:
            await spawn(sessionmaker, run, key, role=role)
        assert caught.value.code is ErrorCode.validation_error
    with pytest.raises(SwarmError) as caught:
        await spawn(sessionmaker, plain, "root.1")
    assert caught.value.code is ErrorCode.unsupported_feature
    assert await counts(sessionmaker, run.task_id) == (0, 0)


async def test_records_are_immutable_and_runtime_can_only_insert_and_select(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    await spawn(sessionmaker, run, "root.1")
    async with transaction(sessionmaker) as session:
        with pytest.raises(Exception, match="permission denied"):
            await session.execute(text("UPDATE harness_children SET goal = 'x'"))
    async with transaction(sessionmaker) as session:
        with pytest.raises(Exception, match="permission denied"):
            await session.execute(text("DELETE FROM harness_child_deliveries"))
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(Exception, match="immutable"):
            await session.execute(text("UPDATE harness_children SET goal = 'x'"))


# ---- ожидание, итоги, доставка ---------------------------------------------------------------------------------------

async def run_child(sessionmaker, owner_sessionmaker, child_id, *, outcome="completed", summary="готово", reason=None):
    """Ребёнок как настоящая задача C01: start_task → heartbeat → finish_task. Возвращает (run_id, token)."""
    async with owner_sessionmaker.begin() as session:  # тот же лидер, что и у запуска родителя (его не подменяем)
        holder = (await session.execute(text("SELECT holder_id FROM leader_leases"))).scalar_one()
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, child_id)
        started = await leases.start_task(session, child_id, expected_revision=snap.revision, holder_id=holder,
                                          prompt_bundle_id=uuid.uuid4(), adapter_digest="sha256:" + "a" * 64,
                                          capabilities=["task.control", "llm.free"])
        await leases.heartbeat(session, started.run_token)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, child_id)
        if outcome == "cancelled":
            await tasks.cancel_task(session, child_id, expected_revision=snap.revision)
        else:
            await tasks.finish_task(session, child_id, run_id=started.run_id, run_token=started.run_token,
                                    expected_revision=snap.revision, outcome=outcome, summary=summary, reason=reason)
    return uuid.UUID(started.run_id)


async def wait_view(sessionmaker, run, ids):
    async with transaction(sessionmaker) as session:
        return await hc.wait(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                             child_ids=ids)


async def test_result_parts_requires_confirmed_success_of_published_attempt(
    sessionmaker, owner_sessionmaker, node_id,  # noqa: F811 — imported fixture
):
    from sqwidix.workspace_manifest import ManifestEntry

    parent = await harness_parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, parent, "root.1")
    run_id = await run_child(sessionmaker, owner_sessionmaker, child.child_task_id)
    file = ManifestEntry("result.txt", 1, "a" * 64, 0o644)
    async with transaction(sessionmaker) as session:
        await harness_results.record_result(
            session, owner_id=parent.owner_id, node_id=node_id, task_id=child.child_task_id, run_id=run_id,
            input_revision="registry:synthetic", input_digest="b" * 64, files=(file,), deleted=(), evidence={},
        )

    async def set_binding(state):
        async with owner_sessionmaker.begin() as session:
            await session.execute(text("UPDATE agent_runs SET adapter = :adapter WHERE run_id = :id"),
                                  {"adapter": json.dumps({harness_bindings.NAMESPACE: {"state": state}}), "id": run_id})

    await set_binding("execution_unknown")
    async with transaction(sessionmaker) as session:
        assert await hc.result_parts(session, uuid.UUID(parent.task_id)) == ()
    unknown = (await wait_view(sessionmaker, parent, [child.child_task_id])).children[0]
    assert unknown.status == "UNKNOWN" and not unknown.terminal
    assert (unknown.outcome, unknown.summary, unknown.limitations, unknown.result_id) == (None, "", (), None)
    await set_binding("quiescent")
    async with transaction(sessionmaker) as session:
        (part,) = await hc.result_parts(session, uuid.UUID(parent.task_id))
    assert (part.run_id, part.files) == (run_id, (file,))
    confirmed = (await wait_view(sessionmaker, parent, [child.child_task_id])).children[0]
    assert (confirmed.status, confirmed.outcome, confirmed.summary) == ("SUCCEEDED", "completed", "готово")
    assert confirmed.result_id is not None


async def test_wait_suspends_the_parent_then_children_finish_and_the_parent_is_requeued_with_exactly_once_delivery(
    sessionmaker, owner_sessionmaker
):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    a, b = await spawn(sessionmaker, run, "root.1"), await spawn(sessionmaker, run, "root.2")
    ids = [a.child_task_id, b.child_task_id]
    view = await wait_view(sessionmaker, run, ids)
    assert view.suspended and not any(v.terminal for v in view.children)
    parent = await task_row(sessionmaker, uuid.UUID(run.task_id))
    assert parent.state == "waiting" and parent.active_run_id is None  # запуск родителя отозван
    await run_child(sessionmaker, owner_sessionmaker, a.child_task_id, summary="первый")
    assert (await task_row(sessionmaker, uuid.UUID(run.task_id))).state == "waiting"  # второй ещё работает
    await run_child(sessionmaker, owner_sessionmaker, b.child_task_id, outcome="failed", summary="упал", reason="сломалось")
    assert (await task_row(sessionmaker, uuid.UUID(run.task_id))).state == "queued"  # общее ожидание сработало
    # отозванный запуск родителя не забирает итоги и квитанции доставки
    for call in (
        lambda session: hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, child_ids=ids),
        lambda session: hc.wait(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token, child_ids=ids),
        lambda session: hc.spawn(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                                 key="root.1", role="coder", goal="x"),
    ):
        with pytest.raises(SwarmError) as stale:
            async with transaction(sessionmaker) as session:
                await call(session)
        assert stale.value.code is ErrorCode.stale_run
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(HarnessChildDelivery)) == 0
    # новая попытка родителя собирает итоги; повторный сбор идемпотентен (одна квитанция на (ребёнок, запуск ребёнка))
    async with transaction(sessionmaker) as session:
        await leases.confirm_run_stopped(session, run.run_id, expected_revision=None)
    second = await start_child_run(sessionmaker, owner_sessionmaker, uuid.UUID(run.task_id))
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as wrong_token:  # чужой токен новой попытки не годится
            await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(second.run_id), run_token=run.run_token, child_ids=ids)
        assert wrong_token.value.code is ErrorCode.stale_run
    async with transaction(sessionmaker) as session:
        views = await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(second.run_id), run_token=second.run_token, child_ids=ids)
    assert [(v.key, v.outcome, v.summary) for v in views] == [("root.1", "completed", "первый"), ("root.2", "failed", "упал")]
    async with transaction(sessionmaker) as session:
        await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(second.run_id), run_token=second.run_token, child_ids=ids)
        n = await session.scalar(select(func.count()).select_from(HarnessChildDelivery))
    assert n == 2


async def test_wait_with_all_children_terminal_returns_results_without_touching_the_parent(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    a = await spawn(sessionmaker, run, "root.1")
    await run_child(sessionmaker, owner_sessionmaker, a.child_task_id, outcome="partial", summary="часть")
    view = await wait_view(sessionmaker, run, [a.child_task_id])
    assert not view.suspended and view.children[0].outcome == "partial"
    assert (await task_row(sessionmaker, uuid.UUID(run.task_id))).state == "running"


async def test_children_of_another_parent_or_unknown_ids_are_refused(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    a = await spawn(sessionmaker, run, "root.1")
    with pytest.raises(SwarmError):
        await wait_view(sessionmaker, run, [a.child_task_id, uuid.uuid4()])
    with pytest.raises(SwarmError):
        await wait_view(sessionmaker, run, [])
    with pytest.raises(SwarmError) as stale:  # чужой запуск не ждёт и не собирает
        async with transaction(sessionmaker) as session:
            await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.uuid4(), run_token=run.run_token,
                             child_ids=[a.child_task_id])
    assert stale.value.code is ErrorCode.stale_run


async def start_child_run(sessionmaker, owner_sessionmaker, child_id):
    async with owner_sessionmaker.begin() as session:  # тот же лидер, что и у запуска родителя (его не подменяем)
        holder = (await session.execute(text("SELECT holder_id FROM leader_leases"))).scalar_one()
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, child_id)
        started = await leases.start_task(session, child_id, expected_revision=snap.revision, holder_id=holder,
                                          prompt_bundle_id=uuid.uuid4(), adapter_digest="sha256:" + "a" * 64,
                                          capabilities=["task.control", "llm.free"])
        await leases.heartbeat(session, started.run_token)
    return started


async def test_late_result_of_an_old_attempt_is_fenced_and_never_mixed_with_the_new_attempt(sessionmaker, owner_sessionmaker):
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    a = await spawn(sessionmaker, run, "root.1")
    old = await start_child_run(sessionmaker, owner_sessionmaker, a.child_task_id)
    async with transaction(sessionmaker) as session:  # исполнитель пропал: запуск потерян, задача снова в очереди
        snap = await tasks.get_task_snapshot(session, a.child_task_id)
        await leases.recover_lost_run(session, old.run_id, expected_revision=snap.revision)
    new = await start_child_run(sessionmaker, owner_sessionmaker, a.child_task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, a.child_task_id)
    with pytest.raises(SwarmError) as late:  # поздний итог старой попытки отвергнут сервером
        async with transaction(sessionmaker) as session:
            await tasks.finish_task(session, a.child_task_id, run_id=old.run_id, run_token=old.run_token,
                                    expected_revision=snap.revision, outcome="completed", summary="СТАРЫЙ")
    assert late.value.code is ErrorCode.stale_run
    async with transaction(sessionmaker) as session:  # пока новая попытка идёт, ребёнок не терминален, результата нет
        (view,) = await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                                      child_ids=[a.child_task_id])
    assert not view.terminal and view.outcome is None
    async with transaction(sessionmaker) as session:
        await tasks.finish_task(session, a.child_task_id, run_id=new.run_id, run_token=new.run_token,
                                expected_revision=snap.revision, outcome="completed", summary="НОВЫЙ")
    async with transaction(sessionmaker) as session:
        (view,) = await hc.collect(session, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token,
                                      child_ids=[a.child_task_id])
        rows = (await session.scalars(select(HarnessChildDelivery))).all()
    assert (view.summary, view.attempt_no, str(view.run_id)) == ("НОВЫЙ", 2, new.run_id)
    assert [(str(r.child_run_id), r.attempt_no) for r in rows] == [(new.run_id, 2)]  # квитанция только у актуальной попытки


# ---- живой runtime: настоящий поток harness.loop через ChildBridge, падение и возобновление -------------------------

def scripted(replies):
    seq = list(replies)
    seen = []

    def chat(messages):
        from sqwidix.server_model import ServerChatReply

        seen.append(messages)
        return ServerChatReply(seq.pop(0) if seq else act("finish", summary="конец", partial=True), 10, 5)

    return chat, seen


async def in_thread(_unused, **kw):
    from sqwidix.server_runtime import run_server_task

    kw.setdefault("approval_mode", "ultra")
    return await asyncio.to_thread(run_server_task, **kw)


async def test_root_with_two_live_children_waits_is_suspended_resumes_and_sees_each_outcome_once(
    sessionmaker, owner_sessionmaker, tmp_path
):
    work, sess = tmp_path / "work", tmp_path / "session"
    work.mkdir()
    loop = asyncio.get_running_loop()
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    bridge = hc.ChildBridge(sessionmaker, loop, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token)
    chat, seen = scripted([act("spawn", role="coder", goal="часть А"), act("spawn", role="coder", goal="часть Б"),
                           act("wait_children")])
    first = await in_thread(None, goal="корень", role="coder", workdir=work, session_dir=sess, session_id="s", chat=chat, children=bridge)
    assert first.stop_reason == "waiting_children" and first.partial
    assert await counts(sessionmaker, run.task_id) == (2, 2)  # два настоящих ребёнка на сервере
    parent = await task_row(sessionmaker, uuid.UUID(run.task_id))
    assert parent.state == "waiting" and parent.result is None  # родитель приостановлен сервером, итога нет
    async with transaction(sessionmaker) as session:
        kids = (await session.scalars(select(HarnessChild).order_by(HarnessChild.spawn_key))).all()
    assert [k.spawn_key for k in kids] == ["root.1", "root.2"]
    with pytest.raises(SwarmError) as revoked:  # запуск родителя отозван: даже известный ключ ему больше не отдаётся
        await spawn(sessionmaker, run, "root.1")
    assert revoked.value.code is ErrorCode.stale_run
    await run_child(sessionmaker, owner_sessionmaker, kids[0].child_task_id, summary="А готово")
    await run_child(sessionmaker, owner_sessionmaker, kids[1].child_task_id, outcome="partial", summary="Б частично")
    assert (await task_row(sessionmaker, uuid.UUID(run.task_id))).state == "queued"
    # новая попытка родителя: свой run/токен, тот же каталог сессии; запуск возобновляется и получает итоги один раз
    async with owner_sessionmaker.begin() as session:  # тот же лидер, что и у запуска родителя (его не подменяем)
        (await session.execute(text("SELECT holder_id FROM leader_leases"))).scalar_one()
    async with transaction(sessionmaker) as session:  # actuator.reap подтверждает остановку отозванного запуска родителя
        await tasks.get_task_snapshot(session, run.task_id)
        await leases.confirm_run_stopped(session, run.run_id, expected_revision=None)
    second = await start_child_run(sessionmaker, owner_sessionmaker, uuid.UUID(run.task_id))
    bridge2 = hc.ChildBridge(sessionmaker, loop, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(second.run_id), run_token=second.run_token)
    # повтор ключа новой попыткой после «падения до чекпоинта»: та же задача (дублей нет)
    again = await asyncio.to_thread(bridge2.spawn, "root.1", "coder", "иная цель")
    assert (again.child_id, again.existing) == (str(kids[0].child_task_id), True)
    assert again.capability_handle and again.capability_handle.startswith("dh1.")
    collected = await asyncio.to_thread(bridge2.collect, [again.child_id], handles={again.child_id: again.capability_handle})
    assert collected[0].status == "SUCCEEDED"
    from sqwidix.port import ToolError

    with pytest.raises(ToolError, match="forbidden"):
        await asyncio.to_thread(bridge2.collect, [str(kids[1].child_task_id)],
                                handles={str(kids[1].child_task_id): again.capability_handle})
    chat2, seen2 = scripted([act("finish", summary="собрал всё")])
    done = await in_thread(None, goal="корень", role="coder", workdir=work, session_dir=sess, session_id="s", chat=chat2,
                           children=bridge2, resume=True)
    assert done.stop_reason == "finish" and not done.partial
    text_seen = "\n".join(m["content"] for m in seen2[0])
    assert "А готово" in text_seen and "Б частично" in text_seen and text_seen.count("А готово") == 1
    assert "итог детей: partial" in text_seen
    assert await counts(sessionmaker, run.task_id) == (2, 2)  # возобновление не создало задач
    async with transaction(sessionmaker) as session:
        deliveries = (await session.scalars(select(HarnessChildDelivery))).all()
    assert len(deliveries) == 2 and {d.parent_run_id for d in deliveries} == {uuid.UUID(second.run_id)}
    # повторное возобновление из того же (уже завершённого) чекпоинта не проецирует итоги заново
    from sqwidix.server_runtime import ServerRuntimeError, run_server_task
    chat3, seen3 = scripted([])
    with pytest.raises(ServerRuntimeError):  # сессия завершена штатно: возобновлять нечего, модель не вызывалась
        await asyncio.to_thread(run_server_task, goal="корень", role="coder", workdir=work, session_dir=sess, session_id="s",
                                chat=chat3, children=bridge2, resume=True)
    assert seen3 == []


async def test_crash_before_checkpoint_resume_reissues_the_same_spawn_and_creates_no_second_child(
    sessionmaker, owner_sessionmaker, tmp_path
):
    """Процесс упал после создания ребёнка на сервере и ДО чекпоинта: без чекпоинта запуск идёт с нуля, тот же ключ → та же задача."""
    work, sess = tmp_path / "work", tmp_path / "session"
    work.mkdir()
    loop = asyncio.get_running_loop()
    run = await harness_parent(sessionmaker, owner_sessionmaker)
    bridge = hc.ChildBridge(sessionmaker, loop, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), run_token=run.run_token)
    created = await asyncio.to_thread(bridge.spawn, "root.1", "coder", "часть")  # создан на сервере, чекпоинта нет
    chat, _ = scripted([act("spawn", role="coder", goal="часть"), act("finish", summary="ок")])
    report = await in_thread(None, goal="корень", role="coder", workdir=work, session_dir=sess, session_id="s", chat=chat, children=bridge)
    assert report.stop_reason == "finish"
    assert await counts(sessionmaker, run.task_id) == (1, 1)
    async with transaction(sessionmaker) as session:
        (kid,) = (await session.scalars(select(HarnessChild))).all()
    assert str(kid.child_task_id) == created.child_id


async def test_tree_read_api_sums_each_node_once_and_hides_other_owners(sessionmaker, owner_sessionmaker):
    from decimal import Decimal

    run = await harness_parent(sessionmaker, owner_sessionmaker)
    a, b = await spawn(sessionmaker, run, "root.1"), await spawn(sessionmaker, run, "root.2")
    async with transaction(sessionmaker) as session:
        owner = (await session.get(Task, uuid.UUID(run.task_id))).created_by
    async with owner_sessionmaker.begin() as s:
        await s.execute(text("SET session_replication_role = replica"))
        for tid, cost in ((uuid.UUID(run.task_id), "0.1"), (a.child_task_id, "0.2"), (b.child_task_id, "0.3")):
            att, ev = uuid.uuid4(), uuid.uuid4()
            await s.execute(text(
                "INSERT INTO usage_events (event_id, event_key, entry_kind, accounting_revision, attempt_id, task_id, service, purpose, kind,"
                " sent, cost_basis, occurred_at, model) VALUES (:e, :k, 'attempt_final', 1, :a, :t, 'svc', 'task', 'llm_request', 'yes',"
                " 'tariff_calculated', now(), 'm')"), {"e": ev, "k": str(ev), "a": att, "t": tid})
            await s.execute(text(
                "INSERT INTO usage_settlements (attempt_id, initial_event_id, latest_event_id, accounting_revision, service, purpose, kind,"
                " initial_sent, cost_basis, effective_cost_usd, effective_cost_at, occurred_at, observed_at, model) VALUES (:a, :e, :e, 1, 'svc', 'task',"
                " 'llm_request', 'yes', 'tariff_calculated', :c, now(), now(), now(), 'm')"), {"a": att, "e": ev, "c": Decimal(cost)})
        await s.execute(text("SET session_replication_role = DEFAULT"))
    async with transaction(sessionmaker) as session:
        tree = await hc.tree(session, owner_id=owner, root_task_id=uuid.UUID(run.task_id))
        assert [n.depth for n in tree.nodes] == [0, 1, 1] and tree.total_cost_usd == Decimal("0.6")
        assert {n.task_id: n.cost_usd for n in tree.nodes}[a.child_task_id] == Decimal("0.2")  # каждая попытка — один раз
        with pytest.raises(SwarmError) as foreign:
            await hc.tree(session, owner_id=uuid.uuid4(), root_task_id=uuid.UUID(run.task_id))
    assert foreign.value.code is ErrorCode.not_found


async def test_child_bridge_propagates_usage_metrics_and_cancel_v007(sessionmaker, owner_sessionmaker, node_id):
    from sqwidix.workspace_manifest import ManifestEntry

    parent = await harness_parent(sessionmaker, owner_sessionmaker)
    c1 = await spawn(sessionmaker, parent, "root.1")
    c2 = await spawn(sessionmaker, parent, "root.2")
    run1 = await run_child(sessionmaker, owner_sessionmaker, c1.child_task_id, summary="done 1")
    file = ManifestEntry("out.txt", 2, "c" * 64, 0o644)
    async with transaction(sessionmaker) as session:
        await harness_results.record_result(
            session, owner_id=parent.owner_id, node_id=node_id, task_id=c1.child_task_id, run_id=run1,
            input_revision="registry:synthetic", input_digest="d" * 64, files=(file,), deleted=(), evidence={},
            tokens_in=120, tokens_out=45, unknown_usage=False, usd=0.02, elapsed_s=1.5, model_profile="mini",
        )
    async with owner_sessionmaker.begin() as session:
        await session.execute(text("UPDATE agent_runs SET adapter = :adapter WHERE run_id = :id"),
                              {"adapter": json.dumps({harness_bindings.NAMESPACE: {"state": "quiescent"}}), "id": run1})

    bridge = hc.ChildBridge(sessionmaker, asyncio.get_running_loop(), task_id=uuid.UUID(parent.task_id),
                            run_id=uuid.UUID(parent.run_id), run_token=parent.run_token)
    (out1,) = await asyncio.to_thread(bridge.collect, [str(c1.child_task_id)])
    assert out1.tokens_in == 120 and out1.tokens_out == 45
    assert out1.unknown_usage is False and out1.usd == 0.02
    assert out1.elapsed_s == 1.5 and out1.model_profile == "mini"

    await asyncio.to_thread(bridge.cancel, str(c2.child_task_id))
    cancelled_row = await task_row(sessionmaker, c2.child_task_id)
    assert cancelled_row.state == "cancelled"


async def test_child_bridge_partial_cancel_error_records_last_cancel_errors_and_breakage(
    sessionmaker, owner_sessionmaker, monkeypatch
):
    from sqwidix.breakage_report import BreakageReporter
    from sqwidix.config import Limits
    from sqwidix.server_children import ServerChildren

    parent = await harness_parent(sessionmaker, owner_sessionmaker)
    bridge = hc.ChildBridge(
        sessionmaker, asyncio.get_running_loop(),
        task_id=uuid.UUID(parent.task_id), run_id=uuid.UUID(parent.run_id), run_token=parent.run_token,
    )
    events: list[dict] = []
    sc = ServerChildren(
        bridge, Limits(), depth=0, parent_rights=frozenset({"read"}),
        breakage=BreakageReporter(None, events.append),
    )
    k1 = await asyncio.to_thread(sc.spawn, "coder", "child 1")
    k2 = await asyncio.to_thread(sc.spawn, "coder", "child 2")
    id1 = k1.split("id ", 1)[1].split(";", 1)[0]
    id2 = k2.split("id ", 1)[1].split(";", 1)[0]
    real_cancel = bridge.cancel

    def flaky_cancel(child_id: str) -> None:
        if child_id == id1:
            raise RuntimeError("pg cancel failed")
        real_cancel(child_id)

    monkeypatch.setattr(bridge, "cancel", flaky_cancel)
    cancelled = await asyncio.to_thread(sc.cancel_children)
    assert cancelled == [id2]
    assert id1 in sc.last_cancel_errors
    assert "RuntimeError" in sc.last_cancel_errors[id1]
    assert any("ошибка отмены серверных детей" in str(e.get("detail", "")) for e in events)
    assert (await task_row(sessionmaker, uuid.UUID(id2))).state == "cancelled"
