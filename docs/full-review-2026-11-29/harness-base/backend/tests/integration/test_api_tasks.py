"""HTTP: задачи владельца поверх C03-квитанций, на настоящем PostgreSQL (роль runtime)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import (
    DenyAllAuthenticator,
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
)
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import system
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=21)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def command(payload, *, revision=None, command_id=None) -> dict:
    return {
        "schema_version": "0.2",
        "command_id": command_id or str(uuid.uuid4()),
        "expected_revision": revision,
        "payload": payload,
    }


def create_payload(**kw):
    return {"goal": "собрать данные о тарифах", "role": "auto", "important": False,
            "input_artifact_ids": [], "template_id": None, "template_revision": None, **kw}


async def post(client, path, body=None, **kw):
    return await client.post(path, json=body, **kw) if body is not None else await client.post(path, **kw)


async def new_task(client) -> dict:
    response = await post(client, "/api/tasks", command(create_payload()))
    assert response.status_code == 201, response.text
    return response.json()["result"]


def error_of(response, status, code: ErrorCode) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"schema_version", "error"} and body["error"]["code"] == code.value
    return body["error"]


async def task_count(sessionmaker) -> int:
    async with transaction(sessionmaker) as session:
        return (await session.execute(select(func.count()).select_from(Task))).scalar_one()


async def test_create_task_returns_201_with_snapshot_and_replay_is_the_same_task(client, sessionmaker):
    body = command(create_payload())
    first = await post(client, "/api/tasks", body)
    assert first.status_code == 201
    data = first.json()
    assert (data["status"], data["replayed"], data["entity_ref"]["type"]) == ("completed", False, "task")
    snapshot = data["result"]
    assert snapshot["state"] == "queued" and snapshot["role"] == "researcher"  # auto → базовая роль
    assert snapshot["revision"] == "1" and snapshot["holds"] == [] and "token_hash" not in first.text

    again = await post(client, "/api/tasks", body)
    assert again.status_code == 201
    assert again.json()["replayed"] is True and again.json()["entity_ref"] == data["entity_ref"]
    assert await task_count(sessionmaker) == 1

    conflict = await post(client, "/api/tasks", {**body, "payload": create_payload(goal="другая цель")})
    error_of(conflict, 409, ErrorCode.idempotency_conflict)
    assert await task_count(sessionmaker) == 1

    read = await client.get(f"/api/tasks/{snapshot['task_id']}")
    assert read.status_code == 200
    shown = {**read.json()["data"]}
    assert shown.pop("goal_preview") == "собрать данные о тарифах" and shown == snapshot  # к снимку Wire добавлено только начало цели
    error_of(await client.get(f"/api/tasks/{uuid.uuid4()}"), 404, ErrorCode.not_found)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: {**b, "payload": {**b["payload"], "surprise": 1}},
        lambda b: {**b, "payload": {k: v for k, v in b["payload"].items() if k != "important"}},
        lambda b: {**b, "payload": {**b["payload"], "role": "claim"}},
        lambda b: {**b, "payload": {**b["payload"], "goal": "   "}},
        lambda b: {**b, "payload": {**b["payload"], "template_id": str(uuid.uuid4())}},
        lambda b: {**b, "payload": {**b["payload"], "input_artifact_ids": [str(uuid.UUID(int=5))] * 2}},
        lambda b: {**b, "expected_revision": "1"},
        lambda b: {**b, "command_id": "not-a-uuid"},
        lambda b: {**b, "payload": {**b["payload"], "goal": "a\u0000b"}},
    ],
    ids=["лишнее поле", "нет important", "claim нельзя", "пустая цель", "половина шаблона",
         "дубли артефактов", "revision у create", "плохой command_id", "NUL в цели (база его не хранит)"],
)
async def test_malformed_create_commands_are_422_and_create_nothing(client, sessionmaker, mutate):
    response = await post(client, "/api/tasks", mutate(command(create_payload())))
    error_of(response, 422, ErrorCode.validation_error)
    assert await task_count(sessionmaker) == 0


async def test_schema_json_and_size_rules(client, sessionmaker):
    wrong = {**command(create_payload()), "schema_version": "0.1"}
    error_of(await post(client, "/api/tasks", wrong), 422, ErrorCode.unsupported_schema)
    for raw in (b"not json", b'{"schema_version":"0.2","schema_version":"0.2"}', b"[]"):
        r = await client.post("/api/tasks", content=raw, headers={"content-type": "application/json"})
        error_of(r, 422, ErrorCode.validation_error)

    huge_body = command(create_payload(goal="я" * (33 * 1024)))  # > 32 KiB по байтам UTF-8
    error_of(await post(client, "/api/tasks", huge_body), 413, ErrorCode.payload_too_large)
    big = json.dumps(command(create_payload(goal="x")))[:-1] + ',"pad":"' + "z" * (300 * 1024) + '"}'
    error_of(
        await client.post("/api/tasks", content=big, headers={"content-type": "application/json"}),
        413, ErrorCode.payload_too_large,
    )
    ok = await post(client, "/api/tasks", command(create_payload(goal="я" * (16 * 1024))))
    assert ok.status_code == 201  # 32 KiB байт ровно помещается
    assert await task_count(sessionmaker) == 1


async def test_pause_resume_roundtrip_uses_the_exact_hold_and_revisions(client):
    task = await new_task(client)
    tid = task["task_id"]
    paused = await post(client, f"/api/tasks/{tid}/pause", command({"reason": "проверка"}, revision="1"))
    assert paused.status_code == 200, paused.text
    result = paused.json()["result"]
    assert result["task"]["state"] == "paused" and result["task"]["revision"] == "2"
    hold_id = result["hold"]["hold_id"]
    assert result["hold"]["kind"] == "owner"

    stale = await post(client, f"/api/tasks/{tid}/resume", command({"hold_id": hold_id}, revision="1"))
    error = error_of(stale, 409, ErrorCode.stale_revision)
    assert error["current_revision"] == "2"

    wrong_hold = await post(client, f"/api/tasks/{tid}/resume", command({"hold_id": str(uuid.uuid4())}, revision="2"))
    assert wrong_hold.status_code in (404, 409, 422)

    resumed = await post(client, f"/api/tasks/{tid}/resume", command({"hold_id": hold_id}, revision="2"))
    assert resumed.status_code == 200 and resumed.json()["result"]["state"] == "queued"
    assert resumed.json()["result"]["holds"] == []


async def test_revision_is_mandatory_for_existing_objects(client):
    tid = (await new_task(client))["task_id"]
    for path, payload in (("pause", {"reason": "x"}), ("cancel", {}), ("retry", {})):
        r = await post(client, f"/api/tasks/{tid}/{path}", command(payload, revision=None))
        error = error_of(r, 422, ErrorCode.validation_error)
        assert error["field_errors"][0]["field"] == "expected_revision"


async def test_cancel_then_retry_creates_a_new_task_and_keeps_the_old_one_terminal(client, sessionmaker):
    tid = (await new_task(client))["task_id"]
    cancelled = await post(client, f"/api/tasks/{tid}/cancel", command({}, revision="1"))
    assert cancelled.status_code == 200
    assert cancelled.json()["result"]["state"] == "cancelled"
    assert cancelled.json()["result"]["result_outcome"] == "cancelled"

    retried = await post(client, f"/api/tasks/{tid}/retry", command({}, revision="2"))
    assert retried.status_code == 201, retried.text
    fresh = retried.json()["result"]
    assert fresh["task_id"] != tid and fresh["retry_of"] == tid and fresh["state"] == "queued"
    assert (await client.get(f"/api/tasks/{tid}")).json()["data"]["state"] == "cancelled"
    assert await task_count(sessionmaker) == 2


async def test_rejected_commands_replay_with_the_same_http_status_and_error(client):
    tid = (await new_task(client))["task_id"]
    body = command({}, revision="1")  # retry живой задачи: состояние не допускает
    first = await post(client, f"/api/tasks/{tid}/retry", body)
    err1 = error_of(first, 409, ErrorCode.state_conflict)
    again = await post(client, f"/api/tasks/{tid}/retry", body)
    err2 = error_of(again, 409, ErrorCode.state_conflict)
    assert err1 == err2  # сохранённая ошибка отдаётся дословно, в том числе её correlation_id
    assert err1["correlation_id"] == first.headers["X-Correlation-Id"]
    assert again.headers["X-Correlation-Id"] != err1["correlation_id"]  # заголовок — у текущего запроса


async def test_global_pause_blocks_creation_without_storing_the_refusal(client, sessionmaker):
    body = command(create_payload())
    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.pause_system(session, expected_revision=control.revision, reason="тест")
    error_of(await post(client, "/api/tasks", body), 423, ErrorCode.system_paused)
    assert await task_count(sessionmaker) == 0

    async with transaction(sessionmaker) as session:
        control = await system.get_system_control(session)
        await system.resume_system(session, expected_revision=control.revision)
    retried = await post(client, "/api/tasks", body)  # тот же command_id сработал
    assert retried.status_code == 201 and retried.json()["replayed"] is False


async def test_only_the_owner_surface_is_open_to_the_owner(sessionmaker):
    payload = command(create_payload())
    anonymous = create_app(sessionmaker, DenyAllAuthenticator())
    run = AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run,
                      run_id=uuid.uuid4(), task_id=uuid.uuid4())
    agent = create_app(sessionmaker, FixedContextAuthenticator(run))
    for app, status, code in ((anonymous, 401, ErrorCode.unauthenticated), (agent, 403, ErrorCode.forbidden)):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            for call in (c.post("/api/tasks", json=payload), c.get(f"/api/tasks/{uuid.uuid4()}"),
                         c.post(f"/api/tasks/{uuid.uuid4()}/cancel", json=command({}, revision="1"))):
                error_of(await call, status, code)
    assert await task_count(sessionmaker) == 0


async def test_events_are_emitted_for_creation_and_state_changes(client, recorded_events):
    tid = (await new_task(client))["task_id"]
    await post(client, f"/api/tasks/{tid}/cancel", command({}, revision="1"))
    kinds = [e.event_type for e in recorded_events]
    assert "task.created" in kinds and any(k.startswith("task.") and k != "task.created" for k in kinds)


async def test_cancel_with_subtree_takes_down_the_whole_branch_and_the_default_does_not(client, sessionmaker):
    from swarmdeck.services import tasks as task_service
    from swarmdeck.testing.runs import start_run

    holders: list = []

    async def branch():
        # хост и лидер готовятся один раз; вторая ветка берёт того же лидера
        run = await start_run(sessionmaker, owner_id=OWNER, holder_id=holders[0] if holders else None, prepare_dispatch=not holders)
        holders.append(run.holder_id)
        async with transaction(sessionmaker) as session:
            parent = await task_service.get_task_snapshot(session, run.task_id)
            child = await task_service.spawn_child(
                session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=parent.revision,
                child_request_id=uuid.uuid4(), role="researcher", goal="дочерняя",
            )
            parent = await task_service.get_task_snapshot(session, run.task_id)
        return run, child.child_task.task_id, parent.revision

    async def state(task_id):
        async with transaction(sessionmaker) as session:
            return (await task_service.get_task_snapshot(session, task_id)).state.value

    run, child_id, revision = await branch()
    bad = await post(client, f"/api/tasks/{run.task_id}/cancel", command({"subtree": "yes"}, revision=revision))
    assert bad.status_code == 422 and bad.json()["error"]["code"] == ErrorCode.validation_error.value
    extra = await post(client, f"/api/tasks/{run.task_id}/cancel", command({"cascade": True}, revision=revision))
    assert extra.status_code == 422

    only_parent = await post(client, f"/api/tasks/{run.task_id}/cancel", command({}, revision=revision))
    assert only_parent.status_code == 200
    assert (await state(run.task_id), await state(child_id)) == ("cancelled", "queued")  # по умолчанию потомки не тронуты

    run2, child2, revision2 = await branch()
    branch_cancel = await post(client, f"/api/tasks/{run2.task_id}/cancel", command({"subtree": True}, revision=revision2))
    assert branch_cancel.status_code == 200 and branch_cancel.json()["result"]["state"] == "cancelled"
    assert (await state(run2.task_id), await state(child2)) == ("cancelled", "cancelled")  # «снять ветку»


async def test_list_tasks_pages_newest_first_without_gaps(client):
    ids = [(await new_task(client))["task_id"] for _ in range(5)]
    seen, cursor = [], None
    while True:
        params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
        response = await client.get("/api/tasks", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["items"]) <= 2
        seen += [item["task_id"] for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert seen == ids[::-1]


async def test_list_tasks_filters_and_rejects_bad_input(client):
    await new_task(client)
    assert (await client.get("/api/tasks", params={"state": "done"})).json()["items"] == []
    for params in ({"limit": 0}, {"limit": 201}, {"cursor": "AAAA"}):
        response = await client.get("/api/tasks", params=params)
        assert response.status_code == 400 or response.status_code == 422, response.text


async def test_list_tasks_requires_owner(sessionmaker):
    app = create_app(sessionmaker, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/api/tasks")).status_code in (401, 403)


async def test_the_owner_reads_the_task_result_only_after_the_task_is_finished(sessionmaker):
    import httpx

    from swarmdeck.api.app import create_app
    from swarmdeck.api.testing import FixedOwnerAuthenticator
    from swarmdeck.core.db import transaction
    from swarmdeck.services import tasks as task_service
    from swarmdeck.testing.runs import start_run

    run = await start_run(sessionmaker, owner_id=OWNER, capabilities=("task.control", "llm.free"))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(run.owner_id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        pending = await client.get(f"/api/tasks/{run.task_id}/result")
        assert pending.status_code == 200 and pending.json()["data"] is None
        async with transaction(sessionmaker) as session:
            snapshot = await task_service.get_task_snapshot(session, run.task_id)
            await task_service.finish_task(
                session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=snapshot.revision,
                outcome="completed", summary="Нашёл три предложения", limitations=["проверено не вживую"], artifact_ids=[],
            )
        done = await client.get(f"/api/tasks/{run.task_id}/result")
        assert done.json()["data"]["summary"] == "Нашёл три предложения" and done.json()["data"]["limitations"] == ["проверено не вживую"]
        assert (await client.get(f"/api/tasks/{uuid.uuid4()}/result")).status_code == 404


async def test_the_list_and_the_card_show_the_start_of_the_goal_on_one_line(client):
    created = await post(client, "/api/tasks", command(create_payload(goal="строка один\n\n  строка   два " + "я" * 400)))
    task_id = created.json()["result"]["task_id"]
    (item,) = [i for i in (await client.get("/api/tasks")).json()["items"] if i["task_id"] == task_id]
    assert item["goal_preview"].startswith("строка один строка два я") and item["goal_preview"].endswith("…")
    assert len(item["goal_preview"]) <= 200 and "\n" not in item["goal_preview"]
    assert (await client.get(f"/api/tasks/{task_id}")).json()["data"]["goal_preview"] == item["goal_preview"]


async def test_the_owner_reads_the_reviewers_verdict_and_the_open_question_through_the_api(client, sessionmaker, owner_sessionmaker):
    from sqlalchemy import text

    created = await post(client, "/api/tasks", command(create_payload(goal="Найти тарифы")))
    task_id = created.json()["result"]["task_id"]
    assert (await client.get(f"/api/tasks/{task_id}/review")).json()["data"] is None
    assert (await client.get(f"/api/tasks/{task_id}/question")).json()["data"] is None
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET params = CAST(:p AS jsonb) WHERE id = :i"), {
            "p": json.dumps({"review": {"state": "rework", "remarks": ["Нет шагов"], "round": 1, "rework_task_id": str(uuid.uuid4())}}),
            "i": uuid.UUID(task_id)})
    view = (await client.get(f"/api/tasks/{task_id}/review")).json()["data"]
    assert view["state"] == "rework" and view["label"] == "отправлен на доработку" and view["remarks"] == ["Нет шагов"] and view["round"] == 1
    assert (await client.get(f"/api/tasks/{uuid.uuid4()}/review")).status_code == 404


async def test_auto_role_is_chosen_by_the_router_and_replays_without_rechoosing(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    picks = iter(["coder", "finder"])

    async def router(goal):
        return next(picks)

    app.state.role_router = router
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        body = command(create_payload(goal="напиши скрипт на python"))
        first = await post(c, "/api/tasks", body)
        again = await post(c, "/api/tasks", body)
        assert first.status_code == 201 and again.status_code in (200, 201)
        assert first.json()["result"]["role"] == "coder" and again.json()["result"]["task_id"] == first.json()["result"]["task_id"]
        explicit = await post(c, "/api/tasks", command(create_payload(role="researcher")))
        assert explicit.json()["result"]["role"] == "researcher"  # явная роль владельца не переопределяется


async def test_a_silent_or_failing_router_keeps_the_default_researcher(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))

    async def broken(goal):
        raise RuntimeError("bridge down")

    app.state.role_router = broken
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        response = await post(c, "/api/tasks", command(create_payload()))
        assert response.status_code == 201 and response.json()["result"]["role"] == "researcher"


async def test_asks_endpoint_lists_open_owner_questions(client):
    empty = await client.get("/api/tasks/asks")
    assert empty.status_code == 200, empty.text
    assert empty.json()["schema_version"] == "0.2" and empty.json()["items"] == []
