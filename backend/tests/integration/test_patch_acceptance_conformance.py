"""OPS-04: принятие патча — точный diff, идемпотентная команда, чужое принятие не наследуется, deploy не создаётся."""

import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.patches import PatchRow

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xB10)


def make_diff(name, body="new"):
    return f"diff -ruN a/backend/{name} b/backend/{name}\n--- a/backend/{name}\t2026-01-01\n+++ b/backend/{name}\t2026-01-02\n@@ -1,2 +1,2 @@\n keep\n-old\n+{body}\n"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        yield http


def command(payload, revision=None, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def propose(client, diff, base="seed:swarmdeck"):
    reply = await client.post("/api/patches", json=command({"diff": diff, "base_label": base, "summary": "правка"}))
    assert reply.status_code in (200, 201), reply.text
    return reply.json()["result"]


async def decide(client, patch, decision, *, command_id=None, revision=None):
    return await client.post(
        f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": decision}, revision or patch["revision"], command_id),
    )


async def approvals_of(sessionmaker):
    async with transaction(sessionmaker) as session:
        return list((await session.execute(select(OwnerApproval))).scalars())


async def test_replaying_the_same_decision_command_gives_the_same_answer_and_spends_one_approval(client, sessionmaker):
    patch = await propose(client, make_diff("a.py"))
    command_id = uuid.uuid4()
    first = await decide(client, patch, "accept", command_id=command_id)
    replay = await decide(client, patch, "accept", command_id=command_id)
    assert first.status_code == 200 and replay.status_code == 200
    assert replay.json()["result"] == first.json()["result"]
    assert len(await approvals_of(sessionmaker)) == 1


async def test_the_same_command_id_with_another_decision_is_refused_and_changes_nothing(client, sessionmaker):
    patch = await propose(client, make_diff("a.py"))
    command_id = uuid.uuid4()
    assert (await decide(client, patch, "accept", command_id=command_id)).status_code == 200
    conflict = await decide(client, patch, "reject", command_id=command_id)
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "idempotency_conflict"
    async with transaction(sessionmaker) as session:
        row = await session.get(PatchRow, uuid.UUID(patch["patch_id"]))
        assert row.state == "accepted"
    assert len(await approvals_of(sessionmaker)) == 1


async def test_another_diff_never_inherits_an_earlier_acceptance(client, sessionmaker):
    first = await propose(client, make_diff("a.py", "один"))
    assert (await decide(client, first, "accept")).status_code == 200
    second = await propose(client, make_diff("a.py", "другой"))  # те же файлы, другое содержимое
    assert second["patch_id"] != first["patch_id"] and second["digest"] != first["digest"] and second["state"] == "proposed"
    assert second.get("approval_id") in (None, "")
    listing = (await client.get("/api/patches")).json()["items"]
    assert {item["patch_id"]: item["state"] for item in listing} == {first["patch_id"]: "accepted", second["patch_id"]: "proposed"}


async def test_the_approval_is_bound_to_the_patch_digest_and_each_acceptance_spends_its_own(client, sessionmaker):
    one = await propose(client, make_diff("a.py", "один"))
    two = await propose(client, make_diff("b.py", "два"))
    assert (await decide(client, one, "accept")).status_code == 200
    assert [a.target_id for a in await approvals_of(sessionmaker)] == [uuid.UUID(one["patch_id"])]  # второй патч согласия не получил
    assert (await decide(client, two, "accept")).status_code == 200
    spent = await approvals_of(sessionmaker)
    assert {a.target_id for a in spent} == {uuid.UUID(one["patch_id"]), uuid.UUID(two["patch_id"])}
    assert len({a.payload_hash for a in spent}) == 2 and {a.status for a in spent} == {"consumed"}
    assert not any(a.action_kind != "patch_accept" for a in spent)  # ни выкладки, ни другого согласия побочно


async def test_the_same_diff_on_another_base_is_a_separate_patch(client):
    diff = make_diff("a.py")
    one = await propose(client, diff, base="seed:swarmdeck")
    two = await propose(client, diff, base="seed:other")
    again = await propose(client, diff, base="seed:swarmdeck")
    assert one["patch_id"] != two["patch_id"] and again["patch_id"] == one["patch_id"]
