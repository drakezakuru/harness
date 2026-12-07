"""B3 на настоящем PostgreSQL: общий журнал harness — проекция без дублей, персистентный курсор, истёкший курсор, большая страница.

Реально: PostgreSQL (миграция 0085, права runtime, триггеры), `session_runs`/`journal_entries`, tasks.cancel/pause, маршруты royal
(`events`, `stream`) под cookie/CSRF-аутентификацией владельца. Подставлено только то, что сказано в самих тестах.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.harness_control import HarnessEvent
from swarmdeck.core.models.journal import JournalEntry, SessionRun
from swarmdeck.services import harness_control, harness_events, tasks
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError
from tests.integration.test_harness_children_pg import harness_parent, spawn
from tests.integration.test_harness_owner_auth import (  # noqa: F401
    FOREIGN_OWNER,
    OWNER,
    credentials,
    login,
    owner_sessions,
)
from tests.integration.test_harness_owner_auth import client as client

pytestmark = pytest.mark.pg


async def parent(sessionmaker, owner_sessionmaker, owner=OWNER, **kw):
    return await harness_parent(sessionmaker, owner_sessionmaker, owner_id=owner, **kw)


async def emit(sessionmaker, run, kind="step_done", n=None, source="runtime", text_="шаг"):
    async with transaction(sessionmaker) as session:
        return await harness_events.project(session, run_id=uuid.UUID(run.run_id), kind=kind, summary=text_, source=source, source_seq=n)


async def page(sessionmaker, run, after=None, limit=200, owner=OWNER):
    async with transaction(sessionmaker) as session:
        return await harness_events.read(session, owner_id=owner, task_id=uuid.UUID(run.task_id), after=after, limit=limit)


async def counts(sessionmaker):
    async with transaction(sessionmaker) as session:
        return tuple([await session.scalar(select(func.count()).select_from(m)) for m in (HarnessEvent, JournalEntry, SessionRun)])


# ---- проекция: стабильные id, дедупликация, параллель -------------------------------------------------------------------

async def test_repeated_projection_of_the_same_source_event_creates_nothing_new(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    first = await emit(sessionmaker, run, n=1)
    again = await emit(sessionmaker, run, n=1, text_="другой текст")
    assert first.created and not again.created and (again.stream_id, again.event_id) == (first.stream_id, first.event_id)
    assert first.event_id == harness_events.event_id_of(uuid.UUID(run.run_id), "runtime", 1)
    assert await counts(sessionmaker) == (1, 1, 1)  # одна запись и в журнале: повтор не пишет второй entry
    got = await page(sessionmaker, run)
    assert [i["summary"] for i in got.items] == ["шаг"] and got.items[0]["event_id"] == str(first.event_id)


async def test_concurrent_projection_of_one_event_yields_exactly_one_row(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    results = await asyncio.gather(*[emit(sessionmaker, run, n=7) for _ in range(8)])
    assert sum(r.created for r in results) == 1 and len({r.stream_id for r in results}) == 1
    assert await counts(sessionmaker) == (1, 1, 1)


async def test_cursor_is_dense_monotonic_under_concurrent_writers(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await asyncio.gather(*[emit(sessionmaker, run, n=i) for i in range(1, 21)])
    got = await page(sessionmaker, run)
    assert [int(i["cursor"]) for i in got.items] == list(range(1, 21))  # без дыр: ни одно «позднее» событие не теряется
    assert got.last_id == 20 and got.next_cursor == 20 and not got.has_more
    seqs = [i["seq"] for i in got.items]
    assert sorted(seqs) == list(range(1, 21))  # seq журнала C20 выдан один раз каждому


async def test_server_events_get_their_own_numbering_per_run(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    a = await emit(sessionmaker, run, kind="task_paused", source="server")
    b = await emit(sessionmaker, run, kind="task_resumed", source="server")
    runtime = await emit(sessionmaker, run, n=1)
    assert len({a.event_id, b.event_id, runtime.event_id}) == 3
    async with transaction(sessionmaker) as session:
        rows = (await session.execute(select(HarnessEvent.source, HarnessEvent.source_seq).order_by(HarnessEvent.stream_id))).all()
    assert rows == [("server", 1), ("server", 2), ("runtime", 1)]


async def test_events_are_immutable_and_runtime_has_no_update_or_delete(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await emit(sessionmaker, run, n=1)
    async with transaction(sessionmaker) as session:
        with pytest.raises(Exception, match="permission denied"):
            await session.execute(text("UPDATE harness_events SET kind = 'x'"))
    async with transaction(sessionmaker) as session:
        with pytest.raises(Exception, match="permission denied"):
            await session.execute(text("DELETE FROM harness_events"))
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(Exception, match="immutable"):
            await session.execute(text("UPDATE harness_events SET kind = 'x'"))


# ---- несколько попыток, дети, курсор переподключения ----------------------------------------------------------------------------

async def test_two_attempts_and_a_child_share_one_stream_and_none_is_lost(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    child = await spawn(sessionmaker, run, "root.1")
    await emit(sessionmaker, run, n=1)
    async with owner_sessionmaker.begin() as session:  # попытка 1 потеряна
        await session.execute(text("UPDATE agent_runs SET status='lost', lease_state='revoked', finished_at=now() WHERE run_id=:r"),
                              {"r": uuid.UUID(run.run_id)})
    async with owner_sessionmaker.begin() as session:  # синтетическая вторая попытка: настоящая строка agent_runs, attempt_no=2
        await session.execute(text(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, lease_state, revision, run_epoch, "
            "leader_epoch, stop_epoch, restore_epoch, policy_revision, capabilities, token_hash, expires_at) "
            "SELECT CAST(:n AS uuid), task_id, 2, gen_random_uuid(), holder_id, 'running', 'active', 1, run_epoch + 1, leader_epoch, stop_epoch, "
            "restore_epoch, policy_revision, capabilities, 'sha256:' || md5(CAST(:n AS text)) || md5(CAST(:n AS text)), now() + interval '1 hour' FROM agent_runs WHERE run_id = :r"),
            {"n": str(uuid.UUID(int=0xB3)), "r": uuid.UUID(run.run_id)})
    second_id = uuid.UUID(int=0xB3)
    async with transaction(sessionmaker) as session:
        await harness_events.project(session, run_id=second_id, kind="step_done", summary="попытка 2", source="runtime", source_seq=1)
    async with transaction(sessionmaker) as session:  # событие ребёнка
        child_run = uuid.uuid4()
        await session.execute(text(
            "INSERT INTO agent_runs (run_id, task_id, attempt_no, lease_id, holder_id, status, lease_state, revision, run_epoch, "
            "leader_epoch, stop_epoch, restore_epoch, policy_revision, capabilities, token_hash, expires_at) "
            "SELECT CAST(:n AS uuid), CAST(:c AS uuid), 1, gen_random_uuid(), holder_id, 'running', 'active', 1, run_epoch, leader_epoch, stop_epoch, "
            "restore_epoch, policy_revision, capabilities, 'sha256:' || md5(CAST(:n AS text)) || md5(CAST(:n AS text)), now() + interval '1 hour' FROM agent_runs WHERE run_id = :r"),
            {"n": str(child_run), "c": str(child.child_task_id), "r": uuid.UUID(run.run_id)})
        await harness_events.project(session, run_id=child_run, kind="step_done", summary="ребёнок", source="runtime", source_seq=1)
    got = await page(sessionmaker, run)
    assert [i["summary"] for i in got.items] == ["шаг", "попытка 2", "ребёнок"]
    assert len({i["run_id"] for i in got.items}) == 3 and {i["task_id"] for i in got.items} == {run.task_id, str(child.child_task_id)}
    async with transaction(sessionmaker) as session:  # читатель ребёнка видит только своё поддерево
        sub = await harness_events.read(session, owner_id=OWNER, task_id=child.child_task_id)
    assert [i["summary"] for i in sub.items] == ["ребёнок"]


async def test_reconnect_with_persisted_cursor_returns_only_the_missing_tail(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    for i in range(1, 6):
        await emit(sessionmaker, run, n=i, text_=f"e{i}")
    first = await page(sessionmaker, run, limit=3)
    assert [i["summary"] for i in first.items] == ["e1", "e2", "e3"] and first.has_more and first.next_cursor == 3
    for i in range(6, 8):
        await emit(sessionmaker, run, n=i, text_=f"e{i}")
    rest = await page(sessionmaker, run, after=first.next_cursor)
    assert [i["summary"] for i in rest.items] == ["e4", "e5", "e6", "e7"] and not rest.has_more
    assert (await page(sessionmaker, run, after=rest.next_cursor)).items == []  # повтор после конца пуст, курсор не откатывается
    assert (await page(sessionmaker, run, after=rest.next_cursor)).next_cursor == rest.next_cursor


async def test_expired_and_future_cursors_are_explicit_never_silently_reset(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    for i in range(1, 6):
        await emit(sessionmaker, run, n=i)
    async with transaction(sessionmaker) as session:
        await harness_events.advance_watermark(session, uuid.UUID(run.task_id), 3)
    with pytest.raises(SwarmError) as caught:
        await page(sessionmaker, run, after=2)
    assert caught.value.code is ErrorCode.cursor_expired and caught.value.current_revision == "5"
    with pytest.raises(SwarmError) as future:
        await page(sessionmaker, run, after=99)
    assert future.value.code is ErrorCode.cursor_expired
    ok = await page(sessionmaker, run, after=3)
    assert [i["cursor"] for i in ok.items] == ["4", "5"]
    fresh = await page(sessionmaker, run)  # без курсора — с водяного знака
    assert [i["cursor"] for i in fresh.items] == ["4", "5"] and fresh.low_watermark == 3
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await harness_events.advance_watermark(session, uuid.UUID(run.task_id), 1)  # назад нельзя
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await harness_events.advance_watermark(session, uuid.UUID(run.task_id), 6)  # дальше last_id нельзя


async def test_large_stream_is_read_in_bounded_pages_without_gaps_or_repeats(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    total = 1200
    async with transaction(sessionmaker) as session:
        for i in range(1, total + 1):
            await harness_events.project(session, run_id=uuid.UUID(run.run_id), kind="step_done", summary=f"e{i}", source_seq=i)
    seen, after, pages = [], None, 0
    while True:
        got = await page(sessionmaker, run, after=after, limit=harness_events.PAGE_MAX)
        pages += 1
        seen += [int(i["cursor"]) for i in got.items]
        after = got.next_cursor
        if not got.has_more:
            break
    assert seen == list(range(1, total + 1)) and pages == 3 and len(got.items) <= harness_events.PAGE_MAX


async def test_foreign_owner_cannot_read_the_stream_and_gets_not_found(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await emit(sessionmaker, run, n=1)
    with pytest.raises(SwarmError) as caught:
        await page(sessionmaker, run, owner=FOREIGN_OWNER)
    assert caught.value.code is ErrorCode.not_found


# ---- управление пишет события, последнее после логической отмены доставляется -----------------------------------------------------

async def test_cancel_pause_resume_write_server_events_and_the_last_event_after_cancel_is_delivered(sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    await emit(sessionmaker, run, n=1)
    tid = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, tid)
        paused = await tasks.pause_task(session, tid, expected_revision=snap.revision, reason="пауза")
    async with transaction(sessionmaker) as session:
        await tasks.resume_task(session, tid, expected_revision=paused.task.revision, hold_id=paused.hold.hold_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, tid)
        await tasks.cancel_task(session, tid, expected_revision=snap.revision)
    # runtime старой попытки дописывает событие УЖЕ после логической отмены (физически ещё идёт)
    await emit(sessionmaker, run, n=2, text_="после отмены")
    got = await page(sessionmaker, run)
    kinds = [i["kind"] for i in got.items]
    assert kinds[:4] == ["step_done", "task_paused", "task_resumed", "task_cancelled"] and kinds[-1] == "step_done"
    assert got.items[-1]["summary"] == "после отмены"
    async with transaction(sessionmaker) as session:
        view = await harness_control.control_view(session, owner_id=OWNER, task_id=tid)
    assert view["logical"]["state"] == "cancelled" and view["physical"]["state"] in ("stopping", "running", "not_entered", "unknown")


async def test_control_event_failure_does_not_undo_the_cancel(sessionmaker, owner_sessionmaker, monkeypatch):
    run = await parent(sessionmaker, owner_sessionmaker)

    async def boom(*a, **kw):
        raise RuntimeError("журнал недоступен")

    monkeypatch.setattr(harness_events, "note_control", boom)
    tid = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, tid)
        done = await tasks.cancel_task(session, tid, expected_revision=snap.revision)
    assert done.state == "cancelled"


async def test_non_harness_task_cancel_writes_no_harness_events(sessionmaker):
    plain = await start_run(sessionmaker, owner_id=OWNER)
    tid = uuid.UUID(plain.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, tid)
        await tasks.cancel_task(session, tid, expected_revision=snap.revision)
    assert (await counts(sessionmaker))[0] == 0


# ---- HTTP: owner scope, курсор, SSE, CSRF ----------------------------------------------------------------------------------------------

@pytest.fixture
async def owner_http(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.stream_poll = 0.01
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_events_route_pages_with_cursor_and_returns_410_for_an_expired_one(sessionmaker, owner_sessionmaker, owner_http):
    run = await parent(sessionmaker, owner_sessionmaker)
    for i in range(1, 5):
        await emit(sessionmaker, run, n=i, text_=f"e{i}")
    url = f"/api/v1/royal/tasks/{run.task_id}/events"
    first = (await owner_http.get(url, params={"limit": 2})).json()
    assert [i["summary"] for i in first["items"]] == ["e1", "e2"] and first["next_cursor"] == "2" and first["has_more"] is True
    assert first["logical"]["state"] == "running" and "state" in first["physical"]
    rest = (await owner_http.get(url, params={"cursor": first["next_cursor"]})).json()
    assert [i["summary"] for i in rest["items"]] == ["e3", "e4"]
    header = (await owner_http.get(url, headers={"Last-Event-ID": "3"})).json()
    assert [i["summary"] for i in header["items"]] == ["e4"]
    async with transaction(sessionmaker) as session:
        await harness_events.advance_watermark(session, uuid.UUID(run.task_id), 3)
    gone = await owner_http.get(url, params={"cursor": "1"})
    assert gone.status_code == 410 and gone.json()["error"]["code"] == "cursor_expired"
    for bad in ("-1", "abc", "1" * 30):
        assert (await owner_http.get(url, params={"cursor": bad})).status_code == 422
    assert (await owner_http.get(f"/api/v1/royal/tasks/{uuid.uuid4()}/events")).status_code == 404


async def test_stream_of_a_harness_task_delivers_events_with_ids_and_waits_for_physical_state(sessionmaker, owner_sessionmaker, owner_http):
    run = await parent(sessionmaker, owner_sessionmaker)
    await emit(sessionmaker, run, n=1, text_="до отмены")
    tid = uuid.UUID(run.task_id)
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, tid)
        await tasks.cancel_task(session, tid, expected_revision=snap.revision)
    await emit(sessionmaker, run, n=2, text_="после отмены")

    stopping_sent = asyncio.Event()
    physical_states = []
    transition_order = []
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.stream_poll = 0.01

    async def observe_stream(scope, receive, send):
        pending = b""

        async def observe_send(message):
            nonlocal pending
            await send(message)
            if message["type"] != "http.response.body":
                return
            pending += message.get("body", b"")
            while b"\n\n" in pending:
                frame, pending = pending.split(b"\n\n", 1)
                lines = frame.split(b"\n")
                if b"event: state" not in lines:
                    continue
                data = json.loads(b"\n".join(line[6:] for line in lines if line.startswith(b"data: ")))
                state = data["physical"]["state"]
                physical_states.append(state)
                transition_order.append("frame:" + state)
                if state == "stopping":
                    stopping_sent.set()  # only an actual forwarded SSE frame releases the DB writer

        await app(scope, receive, observe_send)

    async def finish_after_stopping_frame():
        await stopping_sent.wait()
        assert physical_states == ["stopping"]
        transition_order.append("write:quiescent")
        async with owner_sessionmaker.begin() as session:
            await session.execute(text(
                "UPDATE agent_runs SET status='cancelled', finished_at=now(), adapter = COALESCE(adapter,'{}'::jsonb) || "
                "jsonb_build_object('harness_binding_v1', jsonb_build_object('state','quiescent')) WHERE run_id=:r"), {"r": uuid.UUID(run.run_id)})

    async with owner_sessionmaker.begin() as session:
        await session.execute(text(
            "UPDATE agent_runs SET status='stopping', adapter = COALESCE(adapter,'{}'::jsonb) || "
            "jsonb_build_object('harness_binding_v1', jsonb_build_object('state','execution_unknown')) WHERE run_id=:r"),
            {"r": uuid.UUID(run.run_id)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=observe_stream), base_url="http://t") as streaming_http:
        # Bound both tasks: a missing stopping frame or terminal event fails, never hangs.
        async with asyncio.timeout(10), asyncio.TaskGroup() as group:
            group.create_task(finish_after_stopping_frame())
            request = group.create_task(streaming_http.get(f"/api/v1/royal/tasks/{run.task_id}/stream"))
        response = request.result()
    assert response.status_code == 200
    assert physical_states == ["stopping", "quiescent"]
    assert transition_order == ["frame:stopping", "write:quiescent", "frame:quiescent"]
    body = response.text
    assert "id: 1\n" in body and "id: 2\n" not in body.split("id: 1\n")[0]
    assert "до отмены" in body and "после отмены" in body  # событие после логической отмены доставлено
    assert body.count("event: end") == 1 and body.rstrip().endswith('"state": "cancelled"}')
    assert '"physical": {"state": "stopping"' in body and '"state": "quiescent"' in body  # поток дожил до подтверждения
    resumed = await owner_http.get(f"/api/v1/royal/tasks/{run.task_id}/stream", params={"cursor": "1"})
    assert "до отмены" not in resumed.text and "после отмены" in resumed.text  # курсор переподключения
    expired = await owner_http.get(f"/api/v1/royal/tasks/{run.task_id}/stream", params={"cursor": "999"})
    assert expired.status_code == 410


async def test_cookie_auth_owner_scope_and_csrf_for_steer_and_foreign_streams(client, sessionmaker, owner_sessionmaker):
    run = await parent(sessionmaker, owner_sessionmaker)
    foreign = await parent(sessionmaker, owner_sessionmaker, owner=FOREIGN_OWNER, prepare_dispatch=False,
                           holder_id=run.holder_id)
    issued = await login(client)
    mine = f"/api/v1/royal/tasks/{run.task_id}"
    theirs = f"/api/v1/royal/tasks/{foreign.task_id}"
    assert (await client.get(f"{mine}/events")).status_code == 200
    assert (await client.get(f"{mine}/control")).json()["logical"]["state"] == "running"
    for path in (f"{theirs}/events", f"{theirs}/control", f"{theirs}/stream", f"{theirs}/steer"):
        assert (await client.get(path)).status_code == 404, path
    assert (await client.post(f"{theirs}/steer", json={"text": "чужое"}, headers=credentials(issued))).status_code == 404
    # без CSRF мутация отклонена и ничего не записано
    no_csrf = await client.post(f"{mine}/steer", json={"text": "без csrf"}, headers={"Cookie": credentials(issued)["Cookie"]})
    assert no_csrf.status_code in (401, 403)
    async with transaction(sessionmaker) as session:
        assert (await session.scalar(text("SELECT count(*) FROM task_overrides"))) == 0
    ok = await client.post(f"{mine}/steer", json={"text": "со csrf"}, headers=credentials(issued))
    assert ok.status_code == 200 and ok.json()["pending"] is True
    items = (await client.get(f"{mine}/steer")).json()["items"]
    assert items[0]["pending"] is True and items[0]["delivered"] is False and items[0]["applied"] is False


# ---- резервная проекция session.jsonl: нумерация как у писателя и устойчивость к одной плохой строке -------------------------------

async def test_sync_session_log_numbers_by_newline_only_and_does_not_duplicate_live_events(sessionmaker, owner_sessionmaker, tmp_path):
    from sqwidix.session import Session

    run = await parent(sessionmaker, owner_sessionmaker)
    sess = Session(tmp_path, "20260101-000000-abcdef").create()
    sess.append_step({"kind": "report", "agent": "root", "stop_reason": "done", "summary": "до\u2028после\x0cи\x1cещё\u0085"})
    sess.append_step({"agent": "root", "step": 2, "action": "read", "note": "a\u2029b"})
    sess.append_step({"agent": "root", "step": 3, "action": "write", "note": "хвост"})
    raw = (tmp_path / "20260101-000000-abcdef" / "session.jsonl").read_text(encoding="utf-8")
    assert len(raw.split("\n")) - 1 == 3 and len(raw.splitlines()) > 3  # splitlines() считал бы больше физических строк
    for n in (1, 2, 3):  # живой мост уже спроецировал все три события под номерами писателя
        await emit(sessionmaker, run, n=n)
    before = await counts(sessionmaker)
    created = await harness_control.sync_session_log(sessionmaker, uuid.UUID(run.run_id), tmp_path / "20260101-000000-abcdef" / "session.jsonl")
    assert created == 0 and await counts(sessionmaker) == before
    async with transaction(sessionmaker) as session:
        seqs = sorted((await session.scalars(select(HarnessEvent.source_seq).where(HarnessEvent.run_id == uuid.UUID(run.run_id)))).all())
    assert seqs == [1, 2, 3]


async def test_sync_session_log_skips_one_unprojectable_line_and_projects_the_rest(sessionmaker, owner_sessionmaker, tmp_path):
    run = await parent(sessionmaker, owner_sessionmaker)
    secret = "api_key=" + "A1b2C3d4E5f6G7h8I9j0"  # синтетический образец, собран на лету
    lines = [
        {"agent": "root", "step": 1, "action": "read", "note": "первая"},
        {"agent": "root", "step": 2, "action": "read", "note": secret},
        {"agent": "root", "step": 3, "action": "read", "note": "третья"},
    ]
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in lines) + "\n", encoding="utf-8")
    created = await harness_control.sync_session_log(sessionmaker, uuid.UUID(run.run_id), path)
    assert created == 2
    async with transaction(sessionmaker) as session:
        seqs = sorted((await session.scalars(select(HarnessEvent.source_seq).where(HarnessEvent.run_id == uuid.UUID(run.run_id)))).all())
    assert seqs == [1, 3]
