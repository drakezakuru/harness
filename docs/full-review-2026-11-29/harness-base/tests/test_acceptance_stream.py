"""AC-07..AC-09: stream boundaries, segments, flood control and delivery reconciliation."""

from __future__ import annotations

import asyncio
from typing import Any

from hermesrooms.stream import SendResult, StreamConfig, StreamConsumer


class RecordingAdapter:
    def __init__(self, *, edit_failure: str | None = None) -> None:
        self.calls: list[tuple[str, str, bool]] = []
        self.edit_failure = edit_failure
        self._sequence = 0

    async def send(self, chat_id: str, text: str, *, finalize: bool = False, **kwargs: Any) -> SendResult:
        self.calls.append(("send", text, finalize))
        self._sequence += 1
        return SendResult(True, f"m{self._sequence}")

    async def edit(self, chat_id: str, message_id: str, text: str, *, finalize: bool = False, **kwargs: Any) -> SendResult:
        self.calls.append(("edit", text, finalize))
        if self.edit_failure:
            return SendResult(False, error=self.edit_failure)
        return SendResult(True, message_id)


def test_ac07_deltas_final_text_and_tri_state_reconciliation() -> None:
    async def scenario() -> None:
        adapter = RecordingAdapter()
        consumer = StreamConsumer(adapter, "chat", StreamConfig(cursor="▋"))
        task = asyncio.create_task(consumer.run())
        for delta in ("a", "b", "c"):
            consumer.on_delta(delta)
            await asyncio.sleep(0.01)
        consumer.finish("final answer")
        await task

        assert adapter.calls, "no real adapter call was made"
        assert any("▋" in text for _method, text, _final in adapter.calls)
        final_calls = [text for method, text, final in adapter.calls if final and method in {"send", "edit"}]
        assert "final answer" in final_calls
        assert not any(text.endswith("▋") for _method, text, final in adapter.calls if final)
        assert consumer.delivered_final_matches("final answer") is True
        assert consumer.delivered_final_matches("something else") is False

    asyncio.run(scenario())


def test_ac08_commentary_segments_and_flush_barrier() -> None:
    async def scenario() -> None:
        adapter = RecordingAdapter()
        consumer = StreamConsumer(adapter, "chat", StreamConfig(cursor=""))
        task = asyncio.create_task(consumer.run())
        consumer.on_commentary("note")
        consumer.on_delta("first")
        assert await asyncio.to_thread(consumer.flush_pending_sync, 2.0) is True
        consumer.on_segment_break()
        consumer.on_delta("second")
        consumer.finish()
        await task
        texts = [text for _method, text, _final in adapter.calls]
        assert "note" in texts
        assert "first" in texts and "second" in texts
        assert consumer.has_delivered_text("note") is True

    asyncio.run(scenario())


def test_ac09_flood_backoff_buffer_only_and_threshold() -> None:
    async def flood_scenario() -> None:
        adapter = RecordingAdapter(edit_failure="flood_control:30")
        consumer = StreamConsumer(
            adapter,
            "chat",
            StreamConfig(buffer_threshold=1, edit_interval=1000.0, flood_strikes_limit=3),
        )
        task = asyncio.create_task(consumer.run())
        for delta in ("a", "b", "c", "d"):
            consumer.on_delta(delta)
            await asyncio.sleep(0.01)
        consumer.finish("done")
        await task
        edits = [call for call in adapter.calls if call[0] == "edit"]
        sends = [call for call in adapter.calls if call[0] == "send"]
        assert len(edits) >= 3
        assert consumer.edit_supported is False
        assert len(sends) >= 2

    asyncio.run(flood_scenario())

    async def buffer_only_scenario() -> None:
        adapter = RecordingAdapter()
        consumer = StreamConsumer(adapter, "chat", StreamConfig(buffer_only=True, buffer_threshold=1))
        task = asyncio.create_task(consumer.run())
        consumer.on_delta("hidden")
        await asyncio.sleep(0.02)
        consumer.finish("visible")
        await task
        assert all(final for _method, _text, final in adapter.calls)

    asyncio.run(buffer_only_scenario())

    async def threshold_scenario() -> None:
        adapter = RecordingAdapter()
        consumer = StreamConsumer(adapter, "chat", StreamConfig(buffer_threshold=2, edit_interval=1000.0))
        task = asyncio.create_task(consumer.run())
        consumer.on_delta("a")
        await asyncio.sleep(0.02)
        assert not adapter.calls
        consumer.on_delta("b")
        await asyncio.sleep(0.02)
        consumer.finish("ab")
        await task
        assert any(not final for _method, _text, final in adapter.calls)

    asyncio.run(threshold_scenario())
