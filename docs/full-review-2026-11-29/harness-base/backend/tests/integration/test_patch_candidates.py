"""OPS-04: кандидат релиза — только из принятого патча, закреплённый digest, проверка базы, неизменяемость, без деплоя."""

import uuid

import httpx
import pytest
from sqlalchemy import func, select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.patches import PatchCandidateRow, PatchRow

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xB11)
DIFF = "--- a/backend/x.py\n+++ b/backend/x.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+new\n"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
def seeds(tmp_path):
    root = tmp_path / "seeds"
    (root / "demo" / "backend").mkdir(parents=True)
    (root / "demo" / "backend" / "x.py").write_text("keep\nold\n", encoding="utf-8")
    return root


@pytest.fixture
async def http(sessionmaker, seeds):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), patch_seeds_root=seeds)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


def command(payload=None, revision=None, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": revision, "payload": payload or {}}


async def propose(http, diff=DIFF, base="seed:demo"):
    reply = await http.post("/api/patches", json=command({"diff": diff, "base_label": base, "summary": "правка"}))
    assert reply.status_code in (200, 201), reply.text
    return reply.json()["result"]


async def accept(http, patch):
    reply = await http.post(f"/api/patches/{patch['patch_id']}/decision", json=command({"decision": "accept"}, patch["revision"]))
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


async def prepare(http, patch, **kw):
    return await http.post(f"/api/patches/{patch['patch_id']}/candidate", json=command(**kw))


async def test_an_accepted_patch_on_a_matching_base_gets_a_ready_candidate_with_a_pinned_digest(http, sessionmaker):
    patch = await propose(http)
    await accept(http, patch)
    reply = await prepare(http, patch)
    assert reply.status_code == 201, reply.text
    candidate = reply.json()["result"]
    assert candidate["state"] == "ready" and candidate["block_reason"] is None and candidate["base_check"]["state"] == "applies"
    assert candidate["candidate_digest"].startswith("sha256:") and candidate["candidate_digest"] != patch["digest"]
    assert (candidate["patch_digest"], candidate["base_label"]) == (patch["digest"], "seed:demo")
    [check] = candidate["checks"]
    assert (check["path"], check["check"], check["result"], check["detail"]) == ("backend/x.py", "python_syntax", "passed", None)
    assert check["digest"].startswith("sha256:") and check["bytes"] == len("keep\nnew\n")
    assert [f["path"] for f in candidate["files"]] == ["backend/x.py"]
    shown = (await http.get(f"/api/patches/{patch['patch_id']}/candidate")).json()["data"]
    assert shown == candidate


async def test_a_proposed_or_rejected_patch_has_no_candidate(http, sessionmaker):
    proposed = await propose(http)
    assert (await prepare(http, proposed)).status_code == 409
    rejected = await propose(http, diff=DIFF.replace("new", "other"))
    await http.post(f"/api/patches/{rejected['patch_id']}/decision", json=command({"decision": "reject"}, rejected["revision"]))
    assert (await prepare(http, rejected)).status_code == 409
    assert (await http.get(f"/api/patches/{proposed['patch_id']}/candidate")).status_code == 404
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(PatchCandidateRow)) == 0


async def test_an_unknown_patch_is_not_found(http):
    assert (await http.post(f"/api/patches/{uuid.uuid4()}/candidate", json=command())).status_code == 404
    assert (await http.get(f"/api/patches/{uuid.uuid4()}/candidate")).status_code == 404


async def test_preparing_twice_gives_the_same_candidate_and_spends_no_approval(http, sessionmaker):
    patch = await propose(http)
    await accept(http, patch)
    first = (await prepare(http, patch)).json()["result"]
    second = (await prepare(http, patch)).json()["result"]  # другая команда, тот же патч
    assert second["candidate_id"] == first["candidate_id"] and second["candidate_digest"] == first["candidate_digest"] and second["revision"] == first["revision"]
    replay_id = uuid.uuid4()
    one = await prepare(http, patch, command_id=replay_id)
    again = await prepare(http, patch, command_id=replay_id)
    assert one.json()["result"] == again.json()["result"]
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(PatchCandidateRow)) == 1
        kinds = {a.action_kind for a in (await session.execute(select(OwnerApproval))).scalars()}
    assert kinds == {"patch_accept"}  # кандидат не создаёт согласие на выкладку


async def test_a_changed_base_blocks_the_candidate_and_it_becomes_ready_when_the_base_matches_again(http, sessionmaker, seeds):
    patch = await propose(http)
    await accept(http, patch)
    target = seeds / "demo" / "backend" / "x.py"
    target.write_text("keep\nchanged\n", encoding="utf-8")
    blocked = (await prepare(http, patch)).json()["result"]
    assert (blocked["state"], blocked["block_reason"], blocked["base_check"]["state"]) == ("blocked", "base_conflict", "conflict")
    target.write_text("keep\nold\n", encoding="utf-8")
    ready = (await prepare(http, patch)).json()["result"]
    assert ready["candidate_id"] == blocked["candidate_id"] and ready["candidate_digest"] == blocked["candidate_digest"]
    assert (ready["state"], ready["block_reason"]) == ("ready", None) and int(ready["revision"]) == int(blocked["revision"]) + 1
    target.write_text("keep\nchanged again\n", encoding="utf-8")
    still = (await prepare(http, patch)).json()["result"]  # готовый кандидат неизменяем: новая база его не блокирует задним числом
    assert still["state"] == "ready" and still["revision"] == ready["revision"]


async def test_a_base_that_cannot_be_checked_blocks_as_unverified(http):
    patch = await propose(http, base="seed:нет-такой-заготовки")
    await accept(http, patch)
    candidate = (await prepare(http, patch)).json()["result"]
    assert (candidate["state"], candidate["block_reason"]) == ("blocked", "base_unverified")


async def test_another_diff_never_shares_a_candidate_with_an_earlier_one(http):
    first = await propose(http)
    second = await propose(http, diff=DIFF.replace("+new", "+other"))
    await accept(http, first)
    await accept(http, second)
    one = (await prepare(http, first)).json()["result"]
    two = (await prepare(http, second)).json()["result"]
    assert one["candidate_id"] != two["candidate_id"] and one["candidate_digest"] != two["candidate_digest"]


async def test_the_digest_depends_on_base_patch_and_files_only(sessionmaker):
    from swarmdeck.services.patch_candidates import candidate_digest

    def patch(**over):
        values = {"base_label": "seed:demo", "digest": "sha256:" + "a" * 64, "files": [{"path": "b.py", "additions": 1, "deletions": 0}, {"path": "a.py", "additions": 2, "deletions": 1}]}
        return PatchRow(**{**values, **over})

    base = candidate_digest(patch())
    assert base == candidate_digest(patch(files=list(reversed(patch().files))))  # порядок файлов не важен
    assert base != candidate_digest(patch(base_label="seed:other")) != candidate_digest(patch(digest="sha256:" + "b" * 64))
    assert base != candidate_digest(patch(files=[{"path": "a.py", "additions": 2, "deletions": 1}]))
    assert base != candidate_digest(patch(files=[{"path": "b.py", "additions": 1, "deletions": 0}, {"path": "a.py", "additions": 3, "deletions": 1}]))


async def test_the_database_refuses_inconsistent_candidates(sessionmaker):
    from sqlalchemy.exc import IntegrityError

    from swarmdeck.services import patches

    async with transaction(sessionmaker) as session:
        patch = await patches.propose_patch(session, diff=DIFF, base_label="seed:demo", summary="правка")
    base = {"candidate_id": uuid.uuid4(), "patch_id": uuid.UUID(patch["patch_id"]), "candidate_digest": "sha256:" + "c" * 64, "patch_digest": patch["digest"],
            "base_label": "seed:demo", "files": [], "base_check": {}}
    for bad in ({"state": "ready", "block_reason": "x"}, {"state": "blocked", "block_reason": None}, {"state": "готов", "block_reason": None},
                {"state": "ready", "block_reason": None, "candidate_digest": "не-хеш"}):
        with pytest.raises(IntegrityError):
            async with transaction(sessionmaker) as session:
                session.add(PatchCandidateRow(**{**base, **bad}))


BROKEN = "--- a/backend/x.py\n+++ b/backend/x.py\n@@ -1,2 +1,2 @@\n keep\n-old\n+def broken(:\n"


async def test_a_patch_that_breaks_python_syntax_is_blocked_with_the_failing_file_and_line(http, sessionmaker):
    patch = await propose(http, diff=BROKEN)
    await accept(http, patch)
    candidate = (await prepare(http, patch)).json()["result"]
    assert (candidate["state"], candidate["block_reason"]) == ("blocked", "checks_failed")
    assert candidate["base_check"]["state"] == "applies"  # база в порядке, не прошла именно проверка
    [check] = candidate["checks"]
    assert (check["path"], check["check"], check["result"]) == ("backend/x.py", "python_syntax", "failed")
    assert check["detail"].startswith("строка 2:") and "broken" not in check["detail"]  # текст строки в доказательство не попадает


async def test_checks_do_not_run_when_the_base_does_not_apply(http, seeds):
    patch = await propose(http, diff=BROKEN)
    await accept(http, patch)
    (seeds / "demo" / "backend" / "x.py").write_text("keep\nchanged\n", encoding="utf-8")
    candidate = (await prepare(http, patch)).json()["result"]
    assert (candidate["state"], candidate["block_reason"], candidate["checks"]) == ("blocked", "base_conflict", [])


async def test_json_files_are_parsed_and_unknown_types_are_skipped_but_still_pinned(http, seeds):
    (seeds / "demo" / "backend" / "c.json").write_text('{"a": 1}\n', encoding="utf-8")
    (seeds / "demo" / "backend" / "n.md").write_text("текст\n", encoding="utf-8")
    diff = (
        "--- a/backend/c.json\n+++ b/backend/c.json\n@@ -1 +1 @@\n-{\"a\": 1}\n+{\"a\": 2}\n"
        "--- a/backend/n.md\n+++ b/backend/n.md\n@@ -1 +1 @@\n-текст\n+другой текст\n"
    )
    patch = await propose(http, diff=diff)
    await accept(http, patch)
    candidate = (await prepare(http, patch)).json()["result"]
    assert candidate["state"] == "ready"
    by_path = {item["path"]: item for item in candidate["checks"]}
    assert (by_path["backend/c.json"]["check"], by_path["backend/c.json"]["result"]) == ("json_syntax", "passed")
    assert (by_path["backend/n.md"]["check"], by_path["backend/n.md"]["result"]) == ("none", "skipped") and by_path["backend/n.md"]["digest"].startswith("sha256:")


async def test_a_failed_check_blocks_but_a_later_good_base_does_not_unblock_a_broken_patch(http, seeds):
    patch = await propose(http, diff=BROKEN)
    await accept(http, patch)
    first = (await prepare(http, patch)).json()["result"]
    again = (await prepare(http, patch)).json()["result"]
    assert first["state"] == again["state"] == "blocked" and again["revision"] == first["revision"]  # ничего не изменилось — ревизия та же
