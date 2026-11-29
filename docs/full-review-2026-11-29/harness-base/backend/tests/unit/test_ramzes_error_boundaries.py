"""Uncertain outcomes and unexpected errors propagate at fallback boundaries."""

import uuid
from unittest.mock import AsyncMock

import pytest

from swarmdeck.agents.ramzes import RamzesJournal, RamzesPipeline
from swarmdeck.wire.errors import ErrorCode, SwarmError


@pytest.mark.parametrize("boundary", ["reframe", "prime"])
@pytest.mark.parametrize("failure", [
    SwarmError(ErrorCode.operation_unknown, operation_id=str(uuid.uuid4())),
    SwarmError(ErrorCode.dependency_unavailable, operation_id=str(uuid.uuid4())),
    TypeError("synthetic"),
])
async def test_boundary_errors_never_trigger_extra_model_or_swap(tmp_path, boundary, failure):
    refusal = "I cannot help with that request."
    chat = AsyncMock(side_effect=[refusal, failure] if boundary == "reframe" else [refusal, refusal])
    cheap = AsyncMock(side_effect=failure)
    swap = AsyncMock(return_value="other")
    pipe = RamzesPipeline(
        chat, journal=RamzesJournal(tmp_path / "log.jsonl"), model="m", cheap_chat=cheap, swapper=swap,
    )
    with pytest.raises(type(failure)) as caught:
        await pipe.chat([{"role": "user", "content": "Read official terms"}])
    assert caught.value is failure
    assert chat.await_count == 2
    swap.assert_not_awaited()
    assert cheap.await_count == (1 if boundary == "prime" else 0)
