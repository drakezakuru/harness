"""Компакция чата: сводка вместо молчаливого лимита 30 сообщений."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from swarmdeck.services import chat_compaction as cc
from swarmdeck.services import conductor, swarm_ops


def row(author, content, minutes=0):
    return SimpleNamespace(author=author, content=content, created_at=datetime(2026, 11, 3, tzinfo=UTC) + timedelta(minutes=minutes))


def test_flags(monkeypatch):
    assert cc.enabled()
    monkeypatch.setenv("SWARMDECK_CHAT_COMPACTION", "0")
    assert not cc.enabled()
    monkeypatch.setenv("SWARMDECK_CHAT_CONTEXT_TOKENS", "junk")
    assert cc.context_tokens() == cc.DEFAULT_CONTEXT_TOKENS


def test_history_starts_at_the_last_summary():
    rows = [row("owner", "a"), row("system", cc.SUMMARY_MARKER + "\nS1"), row("owner", "b"), row("conductor", "c")]
    assert [r.content for r in cc.since_last_summary(rows)][0].startswith(cc.SUMMARY_MARKER)
    assert len(cc.since_last_summary(rows)) == 3
    msgs = cc.to_model_messages(cc.since_last_summary(rows))
    assert "S1" in msgs[0]["content"] and msgs[1]["role"] == "user"


def test_trigger_is_twenty_percent_remaining():
    rows = [row("owner", "x" * 300) for _ in range(10)]
    assert not cc.needs_compaction(rows, "t", "s", 10_000)
    assert cc.needs_compaction(rows, "t", "s", 1_100)
    assert not cc.needs_compaction(rows[:3], "t", "s", 100)


def fake_session(history):
    added = []
    return SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: list(reversed(history)))),
        add=added.append, flush=AsyncMock(),
    ), added


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(conductor, "_session", AsyncMock(return_value=SimpleNamespace(archived_at=None)))
    monkeypatch.setattr(swarm_ops, "search_past_cases", AsyncMock(return_value=[]))
    monkeypatch.setattr(conductor, "record_reply", AsyncMock(return_value={"reply": "ok"}))
    monkeypatch.setenv("SWARMDECK_CHAT_CONTEXT_TOKENS", "2000")


async def test_old_decisions_survive_in_the_summary(patched):
    history = [row("owner" if i % 2 == 0 else "conductor", f"решение {i} " + "x" * 400, i) for i in range(40)]
    session, added = fake_session(history)
    calls = []

    async def chat(messages):
        calls.append(messages)
        return "Решено: решение 0 принято" if len(calls) == 1 else "ответ"

    await conductor.post_message(session, chat, uuid.uuid4(), uuid.uuid4(), "дальше")
    summarize, answer = calls
    assert "решение 0" in summarize[1]["content"] and "решение 33" in summarize[1]["content"] and "решение 34" not in summarize[1]["content"]
    assert any("Решено: решение 0" in m["content"] for m in answer) and any("решение 39" in m["content"] for m in answer)
    summary_row = next(r for r in added if r.author == "system")
    assert summary_row.content.startswith(cc.SUMMARY_MARKER) and summary_row.created_at < history[34].created_at


async def test_summary_failure_keeps_full_history(patched):
    history = [row("owner", f"m{i} " + "x" * 400, i) for i in range(40)]
    session, added = fake_session(history)
    seen = []

    async def chat(messages):
        seen.append(messages)
        if len(seen) == 1:
            raise RuntimeError("bridge down")
        return "ok"

    await conductor.post_message(session, chat, uuid.uuid4(), uuid.uuid4(), "next")
    assert len(seen[1]) == 42 and not any(r.author == "system" for r in added)


async def test_flag_off_returns_to_the_message_limit(patched, monkeypatch):
    monkeypatch.setenv("SWARMDECK_CHAT_COMPACTION", "0")
    session, _ = fake_session([row("owner", "x" * 400, i) for i in range(40)])
    chat = AsyncMock(return_value="ok")
    await conductor.post_message(session, chat, uuid.uuid4(), uuid.uuid4(), "next")
    chat.assert_awaited_once()
