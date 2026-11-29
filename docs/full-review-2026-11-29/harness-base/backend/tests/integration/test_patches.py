"""B9: патч агента — запись, просмотр, решение владельца; принятие не выкладывает и не применяет (→ п. B49)."""

import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.patches import PatchRow

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=0xB9)
DIFF = (
    "diff -ruN a/backend/x.py b/backend/x.py\n--- a/backend/x.py\t2026-01-01\n+++ b/backend/x.py\t2026-01-02\n"
    "@@ -1,2 +1,3 @@\n keep\n-old\n+new\n+more\n"
    "--- /dev/null\n+++ b/backend/new.py\n@@ -0,0 +1 @@\n+print('hi')\n"
)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        yield http


def command(payload, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def propose(client, diff=DIFF, **extra):
    payload = {"diff": diff, "base_label": "seed:swarmdeck", "summary": "добавить функцию", **extra}
    return await client.post("/api/patches", json=command(payload))


async def test_a_patch_is_stored_with_a_file_summary_and_the_same_diff_is_one_record(client, sessionmaker):
    first = await propose(client)
    assert first.status_code == 201
    patch = first.json()["result"]
    assert patch["state"] == "proposed" and patch["additions"] == 3 and patch["deletions"] == 1
    assert [(f["path"], f["additions"], f["deletions"]) for f in patch["files"]] == [("backend/x.py", 2, 1), ("backend/new.py", 1, 0)]
    assert patch["digest"].startswith("sha256:") and "diff" not in patch
    again = await propose(client)
    assert again.json()["result"]["patch_id"] == patch["patch_id"]
    async with transaction(sessionmaker) as session:
        assert (await session.execute(select(func.count()).select_from(PatchRow))).scalar_one() == 1
    listed = (await client.get("/api/patches")).json()["items"]
    assert len(listed) == 1 and "diff" not in listed[0]
    full = (await client.get(f"/api/patches/{patch['patch_id']}")).json()["data"]
    assert full["diff"] == DIFF


async def test_unsafe_patches_are_refused_and_nothing_is_stored(client, sessionmaker):
    secret = "sk-" + "Ab3dE6gH" * 5
    bad = [
        DIFF.replace("backend/x.py", "dontdo/guards/secrets.py"),
        DIFF.replace("backend/x.py", "AGENTS.md"),
        DIFF + f"+KEY = '{secret}'\n",
        "просто текст без diff",
        "--- a/../../etc/passwd\n+++ b/backend/x.py\n@@ -1 +1 @@\n-a\n+b\n",  # старая сторона вне проекта
        "--- a/dontdo/guards/secrets.py\n+++ b/backend/x.py\n@@ -1 +1 @@\n-a\n+b\n",  # «переименование» из охраны
    ]
    for diff in bad:
        response = await propose(client, diff=diff)
        assert response.status_code >= 400 and secret not in response.text
    async with transaction(sessionmaker) as session:
        assert (await session.execute(select(func.count()).select_from(PatchRow))).scalar_one() == 0


async def test_accepting_consumes_one_approval_for_the_exact_digest_and_changes_nothing_else(client, sessionmaker):
    patch = (await propose(client)).json()["result"]
    accepted = await client.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, patch["revision"]))
    assert accepted.status_code == 200 and accepted.json()["result"]["state"] == "accepted"
    async with transaction(sessionmaker) as session:
        approvals = list((await session.execute(select(OwnerApproval))).scalars())
    assert [(a.action_kind, a.status, a.target_type) for a in approvals] == [("patch_accept", "consumed", "patch")]
    assert not any(a.action_kind == "deploy" for a in approvals)  # принятие ≠ выкладка (→ п. B49)
    again = await client.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, accepted.json()["result"]["revision"]))
    assert again.status_code == 409  # уже решён: второй раз согласие не тратится


async def test_a_stale_revision_and_a_rejection_spend_no_approval(client, sessionmaker):
    patch = (await propose(client)).json()["result"]
    stale = await client.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, "99"))
    assert stale.status_code == 409
    rejected = await client.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "reject"}, patch["revision"]))
    assert rejected.json()["result"]["state"] == "rejected"
    async with transaction(sessionmaker) as session:
        assert (await session.execute(select(func.count()).select_from(OwnerApproval))).scalar_one() == 0
    later = await client.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, rejected.json()["result"]["revision"]))
    assert later.status_code == 409 and (await client.get(f"/api/patches/{patch['patch_id']}")).json()["data"]["state"] == "rejected"


async def test_an_oversized_body_is_refused_before_anything_is_parsed_or_stored(client, sessionmaker):
    big = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+" + "b" * (300 * 1024) + "\n"
    response = await propose(client, diff=big)
    assert response.status_code == 413
    huge_but_in_envelope = await propose(client, diff="--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+" + "b" * (210 * 1024) + "\n")
    assert huge_but_in_envelope.status_code >= 400  # барьер патча: больше 200 КиБ
    async with transaction(sessionmaker) as session:
        assert (await session.execute(select(func.count()).select_from(PatchRow))).scalar_one() == 0


async def test_a_patch_on_a_changed_seed_shows_a_conflict_and_cannot_be_accepted(sessionmaker, tmp_path):
    seeds = tmp_path / "seeds"
    (seeds / "demo" / "backend").mkdir(parents=True)
    (seeds / "demo" / "backend" / "x.py").write_text("keep\nold\n", encoding="utf-8")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), patch_seeds_root=seeds)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        diff = "--- a/backend/x.py\n+++ b/backend/x.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+new\n"
        patch = (await propose(http, diff=diff, base_label="seed:demo")).json()["result"]
        assert (await http.get(f"/api/patches/{patch['patch_id']}")).json()["data"]["base_check"]["state"] == "applies"
        (seeds / "demo" / "backend" / "x.py").write_text("keep\nchanged after the coder worked\n", encoding="utf-8")  # заготовку обновили
        shown = (await http.get(f"/api/patches/{patch['patch_id']}")).json()["data"]
        assert shown["base_check"] == {"state": "conflict", "files": [{"path": "backend/x.py", "status": "conflict"}]}
        refused = await http.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, patch["revision"]))
        assert refused.status_code == 409
        assert (await http.get(f"/api/patches/{patch['patch_id']}")).json()["data"]["state"] == "proposed"
        rejected = await http.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "reject"}, patch["revision"]))
        assert rejected.json()["result"]["state"] == "rejected"  # отклонить можно всегда
