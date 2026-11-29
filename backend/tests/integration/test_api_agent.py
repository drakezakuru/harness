"""HTTP: поверхность агента (/agent/*) — вход по run-токену, права по lease, команды через квитанции."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.testing.runs import RunHandle, start_run, task_revision
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=31)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


def command(payload, *, revision, command_id=None) -> dict:
    return {"schema_version": "0.2", "command_id": command_id or str(uuid.uuid4()),
            "expected_revision": revision, "payload": payload}


def bearer(run: RunHandle, token: str | None = None) -> dict:
    return {"Authorization": f"Bearer {token or run.run_token}"}


def error_of(response, status, code: ErrorCode) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"schema_version", "error"} and body["error"]["code"] == code.value
    return body["error"]


def spawn_payload(**kw):
    return {"child_request_id": str(uuid.uuid4()), "role": "finder", "goal": "найти бесплатные тарифы",
            "input_artifact_ids": [], **kw}


def finish_payload(**kw):
    return {"outcome": "completed", "summary": "готово", "artifact_ids": [], "test_result_ids": [],
            "limitations": [], **kw}


async def snapshot(client, task_id) -> dict:
    return (await client.get(f"/api/tasks/{task_id}")).json()["data"]


async def test_first_heartbeat_starts_the_run_and_extends_the_lease(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER, first_heartbeat=False)
    assert (await snapshot(client, run.task_id))["state"] == "starting"

    beat = await client.post("/agent/heartbeat", json={"schema_version": "0.2"}, headers=bearer(run))
    assert beat.status_code == 200, beat.text
    body = beat.json()
    assert set(body) == {"schema_version", "lease_expires_at", "task_revision", "run_epoch", "stop_epoch"}
    assert body["schema_version"] == "0.2" and body["run_epoch"] == "1"
    assert (await snapshot(client, run.task_id))["state"] == "running"
    assert body["task_revision"] == (await snapshot(client, run.task_id))["revision"]

    again = await client.post("/agent/heartbeat", json={"schema_version": "0.2"}, headers=bearer(run))
    assert again.status_code == 200 and again.json()["task_revision"] == body["task_revision"]


async def test_heartbeat_authentication_and_body_rules(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER, first_heartbeat=False)
    ok = {"schema_version": "0.2"}
    error_of(await client.post("/agent/heartbeat", json=ok), 401, ErrorCode.unauthenticated)
    error_of(await client.post("/agent/heartbeat", json=ok, headers={"Authorization": "Basic abc"}),
             401, ErrorCode.unauthenticated)
    error_of(await client.post("/agent/heartbeat", json=ok, headers=bearer(run, "wrong-token-value")),
             409, ErrorCode.stale_run)
    error_of(await client.post("/agent/heartbeat", json=ok, headers=bearer(run, "x" * 600)),
             401, ErrorCode.unauthenticated)
    error_of(await client.post("/agent/heartbeat", json={**ok, "extra": 1}, headers=bearer(run)),
             422, ErrorCode.validation_error)
    error_of(await client.post("/agent/heartbeat", json={"schema_version": "0.1"}, headers=bearer(run)),
             422, ErrorCode.validation_error)
    assert (await snapshot(client, run.task_id))["state"] == "starting"  # неудачные попытки ничего не сдвинули


async def test_work_endpoints_are_closed_until_the_first_heartbeat(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER, first_heartbeat=False)
    revision = await task_revision(sessionmaker, run.task_id)
    response = await client.post("/agent/spawn", json=command(spawn_payload(), revision=revision), headers=bearer(run))
    error_of(response, 409, ErrorCode.stale_run)
    response = await client.post("/agent/finish", json=command(finish_payload(), revision=revision), headers=bearer(run))
    error_of(response, 409, ErrorCode.stale_run)
    assert (await snapshot(client, run.task_id))["state"] == "starting"


async def test_spawn_creates_one_child_and_replay_returns_the_same_one(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    body = command(spawn_payload(), revision=revision)
    first = await client.post("/agent/spawn", json=body, headers=bearer(run))
    assert first.status_code == 201, first.text
    spawned = first.json()["result"]
    child = spawned["child_task"]
    assert child["parent_task_id"] == run.task_id and child["root_task_id"] == run.task_id
    assert child["role"] == "finder" and child["state"] == "queued"
    assert spawned["parent_revision"] == (await snapshot(client, run.task_id))["revision"]

    again = await client.post("/agent/spawn", json=body, headers=bearer(run))
    assert again.status_code == 201 and again.json()["replayed"] is True
    assert again.json()["result"]["child_task"]["task_id"] == child["task_id"]
    async with sessionmaker() as session:
        count = (await session.execute(text("SELECT count(*) FROM tasks WHERE parent_id IS NOT NULL"))).scalar_one()
    assert count == 1


@pytest.mark.parametrize(
    "payload",
    [spawn_payload(role="claim"), spawn_payload(role="verify"), spawn_payload(extra=1),
     spawn_payload(goal=" "), {k: v for k, v in spawn_payload().items() if k != "child_request_id"}],
    ids=["claim", "verify", "лишнее поле", "пустая цель", "нет child_request_id"],
)
async def test_spawn_cannot_ask_for_privileged_roles_or_malformed_input(client, sessionmaker, payload):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    response = await client.post("/agent/spawn", json=command(payload, revision=revision), headers=bearer(run))
    error_of(response, 422, ErrorCode.validation_error)
    assert (await snapshot(client, run.task_id))["revision"] == revision


async def test_revision_is_required_and_a_stale_one_is_reported(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    no_revision = await client.post("/agent/spawn", json=command(spawn_payload(), revision=None), headers=bearer(run))
    assert error_of(no_revision, 422, ErrorCode.validation_error)["field_errors"][0]["field"] == "expected_revision"
    stale = await client.post("/agent/spawn", json=command(spawn_payload(), revision="999"), headers=bearer(run))
    error = error_of(stale, 409, ErrorCode.stale_revision)
    assert error["current_revision"] == await task_revision(sessionmaker, run.task_id)


async def test_ask_waits_for_the_owner_and_the_answer_requeues_the_task(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    choice = str(uuid.uuid4())
    ask = command(
        {"question": "Брать тариф с картой?", "choices": [{"choice_id": choice, "label": "Нет"}],
         "checkpoint_artifact_id": str(uuid.uuid4())},
        revision=revision,
    )
    asked = await client.post("/agent/ask", json=ask, headers=bearer(run))
    assert asked.status_code == 200, asked.text
    waiting = asked.json()["result"]
    assert waiting["state"] == "waiting" and waiting["wait"]["reason"] == "owner"
    question_id = waiting["wait"]["question_id"]

    answer = command({"question_id": question_id, "choice_id": choice, "text": None}, revision=waiting["revision"])
    answered = await client.post(f"/api/tasks/{run.task_id}/answer", json=answer)
    assert answered.status_code == 200, answered.text
    requeued = answered.json()["result"]
    assert requeued["state"] == "queued" and requeued["wait"]["satisfied"] is True  # Wait остаётся как факт

    empty_answer = command({"question_id": question_id, "choice_id": None, "text": ""}, revision="1")
    error_of(await client.post(f"/api/tasks/{run.task_id}/answer", json=empty_answer), 422, ErrorCode.validation_error)


async def test_ask_accepts_at_most_four_unique_choices(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    five = [{"choice_id": str(uuid.uuid4()), "label": f"вариант {i}"} for i in range(5)]
    dup_id = str(uuid.uuid4())
    duplicated = [{"choice_id": dup_id, "label": "a"}, {"choice_id": dup_id, "label": "b"}]
    for choices in (five, duplicated):
        body = command({"question": "?", "choices": choices, "checkpoint_artifact_id": str(uuid.uuid4())}, revision=revision)
        error_of(await client.post("/agent/ask", json=body, headers=bearer(run)), 422, ErrorCode.validation_error)


async def test_finish_completes_the_task_and_closes_the_run(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    artifact = str(uuid.uuid4())
    finished = await client.post(
        "/agent/finish",
        json=command(finish_payload(artifact_ids=[artifact], limitations=["неполные данные"]), revision=revision),
        headers=bearer(run),
    )
    assert finished.status_code == 200, finished.text
    done = finished.json()["result"]
    assert done["state"] == "done" and done["result_outcome"] == "completed" and done["artifact_ids"] == [artifact]

    late = await client.post(
        "/agent/finish", json=command(finish_payload(), revision=done["revision"]), headers=bearer(run)
    )
    error_of(late, 409, ErrorCode.stale_run)
    error_of(
        await client.post("/agent/heartbeat", json={"schema_version": "0.2"}, headers=bearer(run)),
        409, ErrorCode.stale_run,
    )
    assert (await snapshot(client, run.task_id))["state"] == "done"


async def test_failed_finish_stores_the_summary_as_the_reason(client, sessionmaker, owner_sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    body = command(finish_payload(outcome="failed", summary="источник недоступен"), revision=revision)
    failed = await client.post("/agent/finish", json=body, headers=bearer(run))
    assert failed.status_code == 200 and failed.json()["result"]["result_outcome"] == "failed"
    async with owner_sessionmaker() as session:
        result = (await session.execute(text("SELECT result FROM tasks WHERE id = :i"), {"i": run.task_id})).scalar_one()
    assert result["reason"] == "источник недоступен" and result["summary"] == "источник недоступен"


@pytest.mark.parametrize("bad", [{"outcome": "cancelled"}, {"outcome": "done"}, {"summary": ""}, {"extra": 1}])
async def test_finish_validates_outcome_and_shape(client, sessionmaker, bad):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    body = command({**finish_payload(), **bad}, revision=revision)
    error_of(await client.post("/agent/finish", json=body, headers=bearer(run)), 422, ErrorCode.validation_error)
    assert (await snapshot(client, run.task_id))["state"] == "running"


async def test_owner_cancel_beats_a_late_finish_from_the_agent(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    cancel = await client.post(f"/api/tasks/{run.task_id}/cancel", json=command({}, revision=revision))
    assert cancel.status_code == 200 and cancel.json()["result"]["state"] == "cancelled"

    late = await client.post(
        "/agent/finish", json=command(finish_payload(), revision=cancel.json()["result"]["revision"]), headers=bearer(run)
    )
    error_of(late, 409, ErrorCode.stale_run)
    assert (await snapshot(client, run.task_id))["state"] == "cancelled"


async def test_surfaces_do_not_mix(sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    owner_closed = create_app(sessionmaker, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner_closed), base_url="http://t") as c:
        # run-токен не открывает поверхность владельца
        error_of(await c.get(f"/api/tasks/{run.task_id}", headers=bearer(run)), 401, ErrorCode.unauthenticated)
        error_of(
            await c.post(f"/api/tasks/{run.task_id}/cancel", json=command({}, revision=revision), headers=bearer(run)),
            401, ErrorCode.unauthenticated,
        )
        # а поверхность агента открыта тому, у кого есть токен
        ok = await c.post("/agent/heartbeat", json={"schema_version": "0.2"}, headers=bearer(run))
        assert ok.status_code == 200

    owner_open = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner_open), base_url="http://t") as c:
        for path in ("/agent/spawn", "/agent/ask", "/agent/finish", "/agent/wait-children"):
            error_of(await c.post(path, json=command({}, revision=revision)), 401, ErrorCode.unauthenticated)


async def test_wait_children_rejects_bad_payloads_and_unknown_children(client, sessionmaker):
    run = await start_run(sessionmaker, owner_id=OWNER)
    revision = await task_revision(sessionmaker, run.task_id)
    child = str(uuid.uuid4())
    checkpoint = str(uuid.uuid4())
    good = {"child_task_ids": [child], "completion_policy": "all_terminal", "checkpoint_artifact_id": checkpoint}
    for bad in ({**good, "child_task_ids": []}, {**good, "completion_policy": "any"}, {**good, "child_task_ids": [child, child]},
                {k: v for k, v in good.items() if k != "checkpoint_artifact_id"}):
        reply = await client.post("/agent/wait-children", json=command(bad, revision=revision), headers=bearer(run))
        assert reply.status_code in (400, 422), reply.text
    unknown = await client.post("/agent/wait-children", json=command(good, revision=revision), headers=bearer(run))
    assert 400 <= unknown.status_code < 500, unknown.text
    assert (await snapshot(client, run.task_id))["state"] == "running"
    assert (await client.post("/agent/wait-children", json=command(good, revision=revision))).status_code == 401
