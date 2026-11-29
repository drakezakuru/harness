"""Обязательная запись журнала «до» вызова: нет записи — нет вызова (C20)."""

import uuid

import pytest

from swarmdeck.agents.journaling import JournalingPort, JournalUnavailable


class Inner:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def heartbeat(self) -> None:
        return None

    async def chat(self, messages):
        self.calls.append("chat")
        return "{}"

    async def fetch(self, url, max_chars):
        self.calls.append("fetch")
        raise AssertionError("не должен вызываться")


def broken_sessionmaker():
    raise RuntimeError("база недоступна")


async def test_without_a_journal_record_the_model_and_the_tools_are_not_called():
    inner = Inner()
    port = JournalingPort(inner, broken_sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4())  # type: ignore[arg-type]
    with pytest.raises(JournalUnavailable):
        await port.chat([{"role": "user", "content": "x"}])
    with pytest.raises(JournalUnavailable):
        await port.fetch("https://example.com/", 100)
    assert inner.calls == []


async def test_steer_forwarding_is_explicit_private_and_optional():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from swarmdeck.agents.loop import RunStopped

    inner = SimpleNamespace(steer_note=AsyncMock(side_effect=["private synthetic note", None, RunStopped()]),
                            privileged_method=AsyncMock())
    port = JournalingPort(inner, broken_sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    port._write = AsyncMock()
    assert await port.steer_note() == "private synthetic note"
    assert await port.steer_note() is None
    with pytest.raises(RunStopped):
        await port.steer_note()
    assert inner.steer_note.await_count == 3
    port._write.assert_not_called()
    assert not hasattr(port, "privileged_method")
    optional = JournalingPort(Inner(), broken_sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    assert await optional.steer_note() is None


async def test_spawn_and_wait_write_agent_events_for_the_subagent_tree():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    child = uuid.uuid4()
    inner = SimpleNamespace(spawn=AsyncMock(return_value=child), wait_children=AsyncMock())
    port = JournalingPort(inner, broken_sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    port._write = AsyncMock()
    port._event = AsyncMock()
    assert await port.spawn("researcher", "цель", "key") == child
    await port.wait_children([child], "cp")
    kinds = [(c.args[0], c.kwargs["payload"]) for c in port._event.await_args_list]
    assert kinds == [("step", {"child_task_id": str(child), "role": "researcher"}), ("status", {"child_task_ids": [str(child)]})]


async def test_step_intent_never_carries_a_url_query():
    from unittest.mock import AsyncMock

    port = JournalingPort(Inner(), broken_sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4())
    port._write = AsyncMock()
    port._event = AsyncMock()
    await port.record_event("step_intent", {"seq": 1, "action": "Fetch:https://acme.example/free?key=hunter2#x", "hash": "h"})
    assert "hunter2" not in port._write.await_args.args[1]
    assert "hunter2" not in str(port._event.await_args.kwargs)
    assert "acme.example/free" in port._write.await_args.args[1]
