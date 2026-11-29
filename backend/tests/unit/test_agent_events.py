"""Шаги агента: seq/идемпотентность контракта, SSE без дублей при реконнекте, проекция, флаг записи."""

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from swarmdeck.agents import journaling
from swarmdeck.agents.journaling import JournalingPort
from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator
from swarmdeck.services import agent_events
from swarmdeck.wire.errors import SwarmError


def row(seq, kind="tool", summary="s", payload=None):
    return SimpleNamespace(seq=seq, kind=kind, tool="t", file=None, summary=summary, payload=payload or {},
                           created_at=datetime(2026, 11, 3, tzinfo=UTC), task_id=uuid.UUID(int=1))


def test_parse_after():
    assert agent_events.parse_after(None) == 0 and agent_events.parse_after("12") == 12
    for bad in ("-1", "x", "1" * 13):
        with pytest.raises(SwarmError):
            agent_events.parse_after(bad)


def test_projection_masks_only_matches_and_hides_payload_for_others():
    r = row(1, summary="ключ sk-abcdefghijklmnop1234 тут", payload={"text": "sk-abcdefghijklmnop1234"})
    full = agent_events.project_view(r, [r"sk-[A-Za-z0-9]{16,}"], full=True)
    assert "sk-" not in json.dumps(full, ensure_ascii=False)
    assert full["summary"].startswith("ключ ") and full["summary"].endswith(" тут")
    raw = agent_events.project_view(r, [], full=True)
    assert "sk-abcdefghijklmnop1234" in raw["payload"]["text"]
    other = agent_events.project_view(r, [], full=False)
    assert "payload" not in other and "summary" not in other and other["seq"] == 1


async def collect(events, after, limit):
    async def fetch(cursor):
        return [e for e in events if e["seq"] > cursor][:50]

    frames = []
    gen = agent_events.stream(fetch, after=after, poll_seconds=0.001, heartbeat_seconds=0.01)
    async for chunk in gen:
        if chunk.startswith("id:"):
            frames.append(int(chunk.split("\n")[0][4:]))
        if len(frames) >= limit:
            break
    await gen.aclose()
    return frames


async def test_stream_reconnect_has_no_gaps_or_duplicates():
    events = [{"seq": i, "kind": "step"} for i in range(1, 11)]
    first = await collect(events, 0, 4)
    resumed = await collect(events, first[-1], 6)
    assert first == [1, 2, 3, 4] and resumed == [5, 6, 7, 8, 9, 10]


async def test_stream_heartbeat_when_idle_and_ten_thousand_events_in_order():
    async def idle(cursor):
        return []

    gen = agent_events.stream(idle, after=0, poll_seconds=0.001, heartbeat_seconds=0.001)
    chunks = [await gen.__anext__() for _ in range(3)]
    await gen.aclose()
    assert all(c == ": heartbeat\n\n" for c in chunks)
    many = [{"seq": i, "kind": "output"} for i in range(1, 10001)]
    assert await collect(many, 0, 10000) == list(range(1, 10001))


async def test_journaling_port_writes_step_events_with_increasing_seq_and_flag_off(monkeypatch):
    calls = []

    async def fake_append(session, **kw):
        calls.append(kw)
        return True

    monkeypatch.setattr(agent_events, "append", fake_append)
    monkeypatch.setattr(agent_events, "next_seq", AsyncMock(return_value=5))

    class Tx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(journaling, "transaction", lambda sm: Tx())
    port = JournalingPort(SimpleNamespace(), None, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    await port._event("tool", tool="fetch", summary="a")
    await port._event("output", tool="fetch", summary="b", payload={"text": "полный вывод"})
    assert [c["seq"] for c in calls] == [5, 6] and calls[1]["payload"]["text"] == "полный вывод"
    monkeypatch.setenv("SWARMDECK_AGENT_EVENTS", "0")
    await port._event("tool", tool="fetch")
    assert len(calls) == 2


async def test_event_write_failure_never_breaks_the_run(monkeypatch):
    monkeypatch.setattr(journaling, "transaction", lambda sm: (_ for _ in ()).throw(RuntimeError("db")))
    port = JournalingPort(SimpleNamespace(), None, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    await port._event("step", summary="x")


@pytest.mark.parametrize("path", ["/api/agents/00000000-0000-0000-0000-000000000001/events", "/api/agents/00000000-0000-0000-0000-000000000001/stream"])
async def test_anonymous_refused(path):
    app = create_app(None, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        assert (await client.get(path)).status_code == 401


def test_migration_keeps_table_on_rollback_flag():
    import pathlib
    src = (pathlib.Path(__file__).parents[2] / "alembic/versions/0091_agent_events.py").read_text()
    assert "UNIQUE (task_id, seq)" in src and "(project_id, created_at)" in src
