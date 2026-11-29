"""Real PostgreSQL owner, keyset, archive and legacy export contracts."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import ChatMessage, ChatSession, SwarmPlan
from swarmdeck.services import chat_history, conductor
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=105)
OTHER = uuid.UUID(int=106)
AT = datetime(2026, 10, 24, tzinfo=UTC)


async def seed(sessionmaker, count=7):
    sid = uuid.uuid4()
    async with transaction(sessionmaker) as s:
        s.add(ChatSession(id=sid, created_by=OWNER, title="История", created_at=AT))
        await s.flush()
        s.add_all([ChatMessage(id=uuid.UUID(int=i + 1), session_id=sid, author="owner",
                              content=str(i), created_at=AT) for i in range(count)])
    return sid


async def test_message_ties_are_bounded_and_lossless_with_legacy_export(sessionmaker):
    sid = await seed(sessionmaker)
    pages, cursor = [], None
    async with transaction(sessionmaker) as s:
        while True:
            page = await conductor.messages_page(s, OWNER, sid, limit=3, cursor=cursor)
            pages.append(page)
            assert len(page["messages"]) <= 3
            assert all(m["created_at"] == AT.isoformat() for m in page["messages"])
            if not page["more"]:
                assert page["next_cursor"] is None
                break
            assert page["next_cursor"] != cursor
            cursor = page["next_cursor"]
        assert [[m["content"] for m in p["messages"]] for p in pages] == [["4", "5", "6"], ["1", "2", "3"], ["0"]]
        assert len({m["id"] for p in pages for m in p["messages"]}) == 7
        assert [m["content"] for m in await conductor.list_messages(s, sid)] == list(map(str, range(7)))


async def test_default_history_is_bounded_and_cursor_rejects_other_session(sessionmaker):
    sid = await seed(sessionmaker, 105)
    async with transaction(sessionmaker) as s:
        page = await conductor.messages_page(s, OWNER, sid)
        assert len(page["messages"]) == 50 and page["more"]
        other_sid = uuid.UUID((await conductor.create_session(s, OWNER))["session_id"])
        with pytest.raises(SwarmError) as exc:
            await conductor.messages_page(s, OWNER, other_sid, cursor=page["next_cursor"])
        assert exc.value.code == ErrorCode.validation_error


async def test_session_index_activity_ties_filter_title_archive_and_clear(sessionmaker):
    ids = [uuid.UUID(int=1000 + i) for i in range(5)]
    async with transaction(sessionmaker) as s:
        s.add_all([ChatSession(id=sid, created_by=OWNER, title=str(i), created_at=AT) for i, sid in enumerate(ids)])
        s.add(ChatSession(id=uuid.uuid4(), created_by=OTHER, title="private", created_at=AT))
        await s.flush()
        s.add(ChatMessage(session_id=ids[0], author="owner", content="recent", created_at=AT + timedelta(hours=1)))
    async with transaction(sessionmaker) as s:
        seen, cursor = [], None
        while True:
            page = await chat_history.list_sessions(s, OWNER, limit=2, cursor=cursor)
            seen += [x["session_id"] for x in page["sessions"]]
            if not page["more"]:
                break
            cursor = page["next_cursor"]
        assert seen == [str(ids[i]) for i in (0, 4, 3, 2, 1)]
        updated = await chat_history.update_session(s, OWNER, ids[0], title="Переименован", archived=True)
        assert updated["title"] == "Переименован" and updated["archived_at"] is not None
        archived = await chat_history.list_sessions(s, OWNER, archive="archived")
        assert [x["session_id"] for x in archived["sessions"]] == [str(ids[0])]
        assert (await conductor.messages_page(s, OWNER, ids[0]))["messages"][0]["content"] == "recent"

        async def must_not_call(messages):
            pytest.fail("archived conversation invoked the provider")

        with pytest.raises(SwarmError) as exc:
            await conductor.post_message(s, must_not_call, OWNER, ids[0], "blocked")
        assert exc.value.code == ErrorCode.state_conflict
        assert len((await chat_history.list_sessions(s, OWNER))["sessions"]) == 4
        assert len((await chat_history.list_sessions(s, OWNER, archive="all"))["sessions"]) == 5
        with pytest.raises(SwarmError):
            await chat_history.list_sessions(s, OWNER, archive="all", cursor=cursor)
        await chat_history.update_session(s, OWNER, ids[0], archived=False)
        assert (await chat_history.list_sessions(s, OWNER, archive="archived"))["sessions"] == []
        new = await conductor.clear_session(s, OWNER, ids[0])
        assert new["session_id"] != str(ids[0])
        assert len(await conductor.list_messages(s, ids[0])) == 1
        assert (await s.get(ChatSession, ids[0])).archived_at is not None


async def test_owner_relation_on_service_mutations_and_plan_session_mismatch(sessionmaker):
    sid = await seed(sessionmaker)
    calls = []

    async def fake(messages):
        calls.append(messages)
        return "ok"

    async with transaction(sessionmaker) as s:
        for operation in (
            lambda: conductor.messages_page(s, OTHER, sid),
            lambda: conductor.post_message(s, fake, OTHER, sid, "hello"),
            lambda: conductor.clear_session(s, OTHER, sid),
            lambda: chat_history.update_session(s, OTHER, sid, title="stolen"),
        ):
            with pytest.raises(SwarmError) as exc:
                await operation()
            assert exc.value.code == ErrorCode.not_found
        assert calls == []
        plan = SwarmPlan(id=uuid.uuid4(), session_id=sid, created_by=OTHER, plan={},
                         estimated_agents=1, estimated_cost_usd=0, estimated_minutes=0)
        s.add(plan)
        await s.flush()
        for owner in (OWNER, OTHER):
            with pytest.raises(SwarmError) as exc:
                await chat_history.require_plan(s, owner, plan.id)
            assert exc.value.code == ErrorCode.not_found
        assert len((await s.scalars(select(ChatSession).where(ChatSession.created_by == OTHER))).all()) == 0
