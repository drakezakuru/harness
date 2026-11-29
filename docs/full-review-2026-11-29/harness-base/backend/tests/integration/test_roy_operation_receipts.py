"""Royal DB operations use C03 receipts; all concurrency runs on isolated PostgreSQL."""

import asyncio
import uuid

import httpx
import pytest
from sqlalchemy import func, select, update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import CommandReceipt, Task
from swarmdeck.services import findings, royal_extras, tasks
from swarmdeck.services.commands import lookup_owner_command
from swarmdeck.services.roy_operation_receipts import dispatch
from swarmdeck.wire.enums import CommandStatus
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=197)
OTHER = uuid.UUID(int=198)
LAUNCH = {"role": "finder", "goal": "Inspect synthetic public documentation"}
TERMS = {
    "service_id": "acme", "service_name": "Acme", "canonical_url": "https://acme.example/free",
    "offer_kind": "llm", "description": "Synthetic credits", "card_requirement": "none",
    "amounts": [{"amount": "80", "unit": "usd", "period": "once"}],
}


async def run(sessionmaker, command_id, action="role.launch", payload=None, owner=OWNER):
    async with transaction(sessionmaker) as s:
        return await dispatch(s, owner_id=owner, command_id=command_id, action=action,
                              payload=LAUNCH if payload is None else payload)


async def count(sessionmaker, model):
    async with transaction(sessionmaker) as s:
        return await s.scalar(select(func.count()).select_from(model))


def client(sessionmaker, owner=OWNER):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def seed_task(sessionmaker, owner=OWNER):
    async with transaction(sessionmaker) as s:
        return await tasks.create_task(s, goal="Synthetic source", created_by=owner, role="finder")


async def seed_finding(sessionmaker):
    source = await seed_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        result = await findings.ingest_finding(
            s, owner_id=OWNER, task_id=source.task_id,
            draft={"terms": TERMS, "profile_ref": str(uuid.uuid4())},
        )
        return result.finding.finding_id


async def test_role_repeat_and_lost_response_recovered_through_existing_api(sessionmaker):
    cid = uuid.uuid4()
    first = await run(sessionmaker, cid)  # commit succeeds; original HTTP response can be lost
    again = await run(sessionmaker, cid)
    assert first.status is CommandStatus.completed
    assert again.replayed and first.result == again.result
    assert first.entity_ref == again.entity_ref
    assert await count(sessionmaker, Task) == 1
    async with client(sessionmaker) as c:
        recovered = await c.get(f"/api/commands/{cid}")
        assert recovered.status_code == 200
        assert recovered.json() == first.model_dump(mode="json")
    async with client(sessionmaker, OTHER) as c:
        foreign = await c.get(f"/api/commands/{cid}")
        missing = await c.get(f"/api/commands/{uuid.uuid4()}")
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json()["error"]["code"] == missing.json()["error"]["code"]


@pytest.mark.parametrize("changed", [
    {**LAUNCH, "goal": "different"}, {**LAUNCH, "important": True},
])
async def test_conflicting_body_does_not_create_another_task(sessionmaker, changed):
    cid = uuid.uuid4()
    await run(sessionmaker, cid)
    with pytest.raises(SwarmError) as caught:
        await run(sessionmaker, cid, payload=changed)
    assert caught.value.code is ErrorCode.idempotency_conflict
    assert await count(sessionmaker, Task) == 1


async def test_action_and_target_are_hash_bound(sessionmaker):
    source = await seed_task(sessionmaker)
    cid = uuid.uuid4()
    await run(sessionmaker, cid, "task.pause_branch", {"task_id": source.task_id})
    for action, target in [("task.resume_branch", source.task_id), ("task.pause_branch", str(uuid.uuid4()))]:
        with pytest.raises(SwarmError) as caught:
            await run(sessionmaker, cid, action, {"task_id": target})
        assert caught.value.code is ErrorCode.idempotency_conflict


async def test_concurrent_same_command_creates_one_task(sessionmaker):
    cid = uuid.uuid4()
    started = asyncio.Event()

    async def duplicate():
        started.set()
        return await run(sessionmaker, cid)

    async with transaction(sessionmaker) as s:
        first = await dispatch(s, owner_id=OWNER, command_id=cid, action="role.launch", payload=LAUNCH)
        second = asyncio.create_task(duplicate())
        await started.wait()
        done, _ = await asyncio.wait({second}, timeout=0.15)
        assert not done
    replay = await asyncio.wait_for(second, timeout=5)
    assert replay.replayed and replay.result == first.result
    assert await count(sessionmaker, Task) == 1


async def test_rollback_removes_receipt_and_role_creation(sessionmaker):
    cid = uuid.uuid4()
    with pytest.raises(RuntimeError):
        async with transaction(sessionmaker) as s:
            await dispatch(s, owner_id=OWNER, command_id=cid, action="role.launch", payload=LAUNCH)
            raise RuntimeError("connection lost before commit")
    assert await count(sessionmaker, Task) == await count(sessionmaker, CommandReceipt) == 0
    assert not (await run(sessionmaker, cid)).replayed


async def test_branch_receipts_return_original_counts_after_state_changes(sessionmaker):
    source = await seed_task(sessionmaker)
    target = {"task_id": source.task_id}
    pause_id, resume_id = uuid.uuid4(), uuid.uuid4()
    paused = await run(sessionmaker, pause_id, "task.pause_branch", target)
    resumed = await run(sessionmaker, resume_id, "task.resume_branch", target)
    assert paused.result == {"paused": 1, "skipped": 0}
    assert resumed.result == {"resumed": 1, "skipped": 0}
    replay = await run(sessionmaker, pause_id, "task.pause_branch", target)
    assert replay.replayed and replay.result == paused.result
    async with transaction(sessionmaker) as s:
        assert (await s.get(Task, uuid.UUID(source.task_id))).state == "queued"


async def test_replay_receipt_creates_one_task_and_preserves_original(sessionmaker):
    source = await seed_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await tasks.cancel_task(s, source.task_id, expected_revision=source.revision)
    cid = uuid.uuid4()
    body = {"task_id": source.task_id, "model": "synthetic/model"}
    first = await run(sessionmaker, cid, "task.replay", body)
    repeat = await run(sessionmaker, cid, "task.replay", body)
    assert first.result == repeat.result and repeat.replayed
    async with transaction(sessionmaker) as s:
        original = await s.get(Task, uuid.UUID(source.task_id))
        new = await s.get(Task, uuid.UUID(first.result["task_id"]))
        assert original.state == "cancelled"
        assert new.params["replay_of"] == source.task_id
        assert new.params["model_override"] == "synthetic/model"
    assert await count(sessionmaker, Task) == 2


@pytest.mark.parametrize("action", ["task.replay", "task.pause_branch", "task.resume_branch"])
async def test_foreign_task_is_not_disclosed_or_mutated(sessionmaker, action):
    source = await seed_task(sessionmaker, OTHER)
    body = {"task_id": source.task_id}
    if action == "task.replay":
        body["model"] = "synthetic/model"
    result = await run(sessionmaker, uuid.uuid4(), action, body)
    assert result.status is CommandStatus.rejected and result.error.code == "not_found"
    assert result.result is None and result.entity_ref is None
    async with transaction(sessionmaker) as s:
        assert (await s.get(Task, uuid.UUID(source.task_id))).state == "queued"


async def test_harness_replay_remains_unsupported(sessionmaker):
    source = await seed_task(sessionmaker)
    async with transaction(sessionmaker) as s:
        await s.execute(update(Task).where(Task.id == uuid.UUID(source.task_id)).values(params={"harness_v1": {}}))
    result = await run(sessionmaker, uuid.uuid4(), "task.replay", {"task_id": source.task_id, "model": "synthetic/model"})
    assert result.error.code == "unsupported_feature"
    assert await count(sessionmaker, Task) == 1


@pytest.mark.parametrize("payload", [
    {"role": "claim", "goal": "synthetic"}, {"role": "finder"},
    {**LAUNCH, "important": "false"}, {**LAUNCH, "owner_id": str(OTHER)},
])
async def test_validation_rejections_are_stored(sessionmaker, payload):
    cid = uuid.uuid4()
    first = await run(sessionmaker, cid, payload=payload)
    again = await run(sessionmaker, cid, payload=payload)
    assert first.error.code == "validation_error" and again.error == first.error
    assert again.replayed and await count(sessionmaker, Task) == 0


@pytest.mark.parametrize("action", ["roy_control.pause", "agent_registry.cancel", "finding.claim", "task.cancel"])
async def test_unmapped_operations_never_get_success_receipts(sessionmaker, action):
    with pytest.raises(SwarmError) as caught:
        await run(sessionmaker, uuid.uuid4(), action, {})
    assert caught.value.code is ErrorCode.unsupported_feature
    assert await count(sessionmaker, CommandReceipt) == 0


@pytest.mark.parametrize("legacy_first", [False, True])
async def test_finding_distinct_commands_and_legacy_caller_serialize(sessionmaker, legacy_first):
    fid = await seed_finding(sessionmaker)
    first_id, second_id = uuid.uuid4(), uuid.uuid4()
    started = asyncio.Event()

    async def contender():
        started.set()
        return await run(sessionmaker, second_id, "finding.task", {"finding_id": fid})

    async with transaction(sessionmaker) as s:
        if legacy_first:
            first = await royal_extras.finding_to_task(s, OWNER, uuid.UUID(fid))
        else:
            receipt = await dispatch(s, owner_id=OWNER, command_id=first_id,
                                     action="finding.task", payload={"finding_id": fid})
            first = receipt.result
        second = asyncio.create_task(contender())
        await started.wait()
        done, _ = await asyncio.wait({second}, timeout=0.15)
        assert not done
    result = await asyncio.wait_for(second, timeout=5)
    assert first["created"] is True
    assert result.result == {"task_id": first["task_id"], "created": False}
    repeat = await run(sessionmaker, second_id, "finding.task", {"finding_id": fid})
    assert repeat.replayed and repeat.result == result.result
    assert await count(sessionmaker, Task) == 2  # seed + exactly one finding task


async def test_finding_receipt_owner_boundary_and_original_created_flag(sessionmaker):
    fid = await seed_finding(sessionmaker)
    cid = uuid.uuid4()
    body = {"finding_id": fid}
    first = await run(sessionmaker, cid, "finding.task", body)
    repeat = await run(sessionmaker, cid, "finding.task", body)
    assert first.result == repeat.result and repeat.result["created"] is True
    foreign = await run(sessionmaker, uuid.uuid4(), "finding.task", body, OTHER)
    assert foreign.error.code == "not_found" and foreign.result is None
    async with transaction(sessionmaker) as s:
        assert await lookup_owner_command(s, principal_id=OTHER, command_id=cid) is None


async def test_existing_cancel_endpoint_receipt_remains_reusable(sessionmaker):
    source = await seed_task(sessionmaker)
    cid = str(uuid.uuid4())
    body = {"schema_version": "0.2", "command_id": cid, "expected_revision": source.revision, "payload": {"subtree": True}}
    async with client(sessionmaker) as c:
        first = await c.post(f"/api/tasks/{source.task_id}/cancel", json=body)
        again = await c.post(f"/api/tasks/{source.task_id}/cancel", json=body)
        recovered = await c.get(f"/api/commands/{cid}")
    assert first.status_code == again.status_code == recovered.status_code == 200
    assert again.json()["replayed"] is True
    assert first.json()["result"] == again.json()["result"] == recovered.json()["result"]
    assert first.json()["result"]["state"] == "cancelled"


async def http_case(sessionmaker, action):
    if action == "role.launch":
        return "/api/v1/royal/roles/finder/launch", {"goal": LAUNCH["goal"]}, "role"
    if action == "finding.task":
        fid = await seed_finding(sessionmaker)
        return f"/api/v1/royal/findings/{fid}/task", {}, "finding_id"
    source = await seed_task(sessionmaker)
    if action == "task.replay":
        async with transaction(sessionmaker) as s:
            await tasks.cancel_task(s, source.task_id, expected_revision=source.revision)
        return f"/api/v1/royal/tasks/{source.task_id}/replay", {"model": "synthetic/model"}, "task_id"
    if action == "task.resume_branch":
        await run(sessionmaker, uuid.uuid4(), "task.pause_branch", {"task_id": source.task_id})
    suffix = "pause-branch" if action == "task.pause_branch" else "resume-branch"
    return f"/api/v1/royal/tasks/{source.task_id}/{suffix}", {}, "task_id"


ACTIONS = ["role.launch", "finding.task", "task.replay", "task.pause_branch", "task.resume_branch"]


def envelope(payload, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()),
            "expected_revision": None, "payload": payload}


@pytest.mark.parametrize("action", ACTIONS)
async def test_http_receipt_lost_response_replay_and_foreign_lookup(sessionmaker, action):
    url, payload, _ = await http_case(sessionmaker, action)
    body = envelope(payload)
    async with client(sessionmaker) as c:
        first = await c.post(url, json=body)
    assert first.status_code == 200, first.text
    # New client represents a reload after the committed response was lost.
    async with client(sessionmaker) as c:
        recovered = await c.get(f"/api/commands/{body['command_id']}")
        repeated = await c.post(url, json=body)
    assert recovered.status_code == repeated.status_code == 200
    assert recovered.json() == first.json()
    assert repeated.json() == {**first.json(), "replayed": True}
    async with client(sessionmaker, OTHER) as c:
        assert (await c.get(f"/api/commands/{body['command_id']}")).status_code == 404
        if action != "role.launch":
            foreign = await c.post(url, json=envelope(payload))
            assert foreign.status_code == 404, foreign.text


@pytest.mark.parametrize("action", ACTIONS)
async def test_http_path_override_mixed_shape_and_revision_rejected(sessionmaker, action):
    url, payload, path_field = await http_case(sessionmaker, action)
    before = await count(sessionmaker, Task)
    bodies = [
        envelope({**payload, path_field: "finder" if path_field == "role" else str(uuid.uuid4())}),
        {**envelope(payload), "goal": "ambiguous legacy field"},
        {**envelope(payload), "expected_revision": "1"},
        {"command_id": str(uuid.uuid4()), **payload},
    ]
    async with client(sessionmaker) as c:
        for body in bodies:
            response = await c.post(url, json=body)
            assert response.status_code == 422, response.text
    assert await count(sessionmaker, Task) == before


@pytest.mark.parametrize("action", ACTIONS)
async def test_http_legacy_plain_payload_keeps_unwrapped_response(sessionmaker, action):
    url, payload, _ = await http_case(sessionmaker, action)
    receipts_before = await count(sessionmaker, CommandReceipt)
    async with client(sessionmaker) as c:
        response = await c.post(url, json=payload) if payload else await c.post(url)
    assert response.status_code == 200, response.text
    result = response.json()
    assert "command_id" not in result and "replayed" not in result and "status" not in result
    assert await count(sessionmaker, CommandReceipt) == receipts_before
    expected_key = {"task.pause_branch": "paused", "task.resume_branch": "resumed"}.get(action, "task_id")
    assert expected_key in result


async def test_http_conflicting_path_or_body_preserves_receipt(sessionmaker):
    body = envelope({"goal": LAUNCH["goal"]})
    async with client(sessionmaker) as c:
        first = await c.post("/api/v1/royal/roles/finder/launch", json=body)
        different_path = await c.post("/api/v1/royal/roles/browser/launch", json=body)
        different_body = await c.post("/api/v1/royal/roles/finder/launch", json={**body, "payload": {"goal": "Changed"}})
        recovered = await c.get(f"/api/commands/{body['command_id']}")
    assert first.status_code == recovered.status_code == 200
    assert different_path.status_code == different_body.status_code == 409
    assert first.json() == recovered.json()
    assert await count(sessionmaker, Task) == 1
