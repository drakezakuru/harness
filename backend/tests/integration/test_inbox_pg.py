"""Private migrated PostgreSQL, runtime reads; run with SWARMDECK_REQUIRE_PG=1."""

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.approvals import OwnerApproval
from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.core import TaskHold, TaskWait
from swarmdeck.services.inbox import list_inbox
from swarmdeck.testing.factories import digest, make_task

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=101)
OTHER = uuid.UUID(int=202)
AT = datetime(2026, 1, 1, tzinfo=UTC)


async def question(engine, owner=OWNER, state="waiting", task_id=None, generation=1):
    wait_id, question_id = uuid.uuid4(), uuid.uuid4()
    async with engine.begin() as conn:
        if task_id is None:
            task_id = await make_task(conn, created_by=owner, state=state,
                                      resume_state="waiting" if state == "paused" else None)
            if state == "paused":
                await conn.execute(TaskHold.__table__.insert().values(
                    hold_id=uuid.uuid4(), task_id=task_id, kind="owner", reason="Тестовая пауза",
                ))
        await conn.execute(TaskWait.__table__.insert().values(
            wait_id=wait_id, task_id=task_id, generation=generation, reason="owner",
            question_id=question_id, question="Одинаковый вопрос", choices=[],
            satisfied=False, created_at=AT,
        ))
        await conn.execute(text("UPDATE tasks SET wait_id=:wait, wait_generation=:generation, state=:state WHERE id=:task"),
                           {"wait": wait_id, "generation": generation, "task": task_id, "state": state})
    return task_id, wait_id, question_id


async def claim(engine, owner=OWNER, task_id=None):
    claim_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(ClaimAttempt.__table__.insert().values(
            claim_id=claim_id, owner_id=owner, finding_id=uuid.uuid4(),
            task_id=task_id, route="owner_only", state="waiting_owner",
            note="Одинаковый вопрос", created_at=AT,
        ))
    return claim_id


async def approval(engine, owner=OWNER, expired=False):
    approval_id = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(OwnerApproval.__table__.insert().values(
            approval_id=approval_id, owner_id=owner, action_kind="patch_accept",
            target_type="patch", target_id=uuid.uuid4(), target_revision=7,
            payload_hash=digest("inbox"), status="pending", created_at=AT,
            expires_at=datetime.now(UTC) + timedelta(days=-1 if expired else 1),
        ))
    return approval_id


async def test_exact_over_100_join_paused_owner_boundaries_and_cursor(owner_engine, sessionmaker):
    questions = [await question(owner_engine, state="paused" if i == 0 else "waiting") for i in range(105)]
    linked_claim = await claim(owner_engine, task_id=questions[0][0])
    standalone = await claim(owner_engine)
    approved = await approval(owner_engine)
    await approval(owner_engine, expired=True)
    foreign = await question(owner_engine, owner=OTHER)
    foreign_claim = await claim(owner_engine, owner=OTHER, task_id=questions[0][0])
    await approval(owner_engine, owner=OTHER)

    async def read(**kwargs):
        async with transaction(sessionmaker) as session:
            return await list_inbox(session, owner_id=OWNER, **kwargs)

    first = await read(limit=17)
    assert first.total == 107
    assert first.counts.model_dump() == {"question": 105, "approval": 1, "claim_blocker": 1}
    assert len(first.items) == 17 and first.next_cursor
    assert all(s.status == "available" and s.observed_at == first.observed_at for s in first.availability)
    collected, cursor = list(first.items), first.next_cursor
    while cursor:
        page = await read(limit=17, cursor=cursor)
        assert page.total == 107 and page.counts == first.counts
        collected.extend(page.items)
        cursor = page.next_cursor
    assert len(collected) == len({r.id for r in collected}) == 107
    assert [(r.created_at, r.id) for r in collected] == sorted((r.created_at, r.id) for r in collected)
    assert [r.id for r in (await read(limit=17)).items] == [r.id for r in first.items]
    paused = next(r for r in collected if r.id == f"question:{questions[0][0]}:{questions[0][2]}")
    assert any(c.source == "task" and c.state == "paused" and c.revision for c in paused.context)
    assert any(c.source == "claim" and c.source_id == str(linked_claim) and c.revision == "1" for c in paused.context)
    assert not any(r.id == f"claim:{linked_claim}" for r in collected)
    assert any(r.id == f"claim:{standalone}" for r in collected)
    approval_record = next(r for r in collected if r.id == f"approval:{approved}")
    assert approval_record.target.type == "patch" and approval_record.target.revision == "7"
    serialized = " ".join(r.model_dump_json() for r in collected)
    assert str(foreign[0]) not in serialized and str(foreign_claim) not in serialized
    filtered = await read(kind="claim_blocker", limit=1)
    assert filtered.total == 1 and filtered.counts.claim_blocker == 1 and filtered.counts.question == 0
    assert filtered.next_cursor is None

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/inbox?limit=17")
        assert response.status_code == 200 and response.json()["total"] == 107
        for params in ({"cursor": "bad"}, {"limit": 0}, {"limit": 201},
                       {"cursor": first.next_cursor, "kind": "approval"}):
            invalid = await client.get("/api/inbox", params=params)
            assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "validation_error"
    other_app = create_app(sessionmaker, FixedOwnerAuthenticator(OTHER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other_app), base_url="http://test") as client:
        invalid = await client.get("/api/inbox", params={"cursor": first.next_cursor})
        assert invalid.status_code == 422
        assert (await client.get("/api/inbox")).json()["total"] == 3


async def test_repeated_question_identity_and_foreign_task_relation(owner_engine, sessionmaker):
    task_id, wait_id, old_question_id = await question(owner_engine)
    async with transaction(sessionmaker) as session:
        old = await list_inbox(session, owner_id=OWNER)
    assert old.items[0].id == f"question:{task_id}:{old_question_id}"
    async with owner_engine.begin() as conn:
        await conn.execute(text("UPDATE task_waits SET satisfied=true, satisfied_at=now() WHERE wait_id=:wait"), {"wait": wait_id})
    _, _, new_question_id = await question(owner_engine, task_id=task_id, generation=2)
    foreign = await question(owner_engine, owner=OTHER)
    fenced_claim = await claim(owner_engine, task_id=foreign[0])
    async with transaction(sessionmaker) as session:
        new = await list_inbox(session, owner_id=OWNER)
    assert new.total == 2
    assert f"question:{task_id}:{new_question_id}" in {r.id for r in new.items}
    assert old.items[0].id not in {r.id for r in new.items}
    blocker = next(r for r in new.items if r.id == f"claim:{fenced_claim}")
    assert str(foreign[0]) not in blocker.model_dump_json()


async def test_empty_counts_are_observed_not_unavailable(sessionmaker):
    async with transaction(sessionmaker) as session:
        page = await list_inbox(session, owner_id=OWNER)
    assert page.items == [] and page.total == 0 and page.next_cursor is None
    assert page.counts.model_dump() == {"question": 0, "approval": 0, "claim_blocker": 0}
    assert len(page.availability) == 3
