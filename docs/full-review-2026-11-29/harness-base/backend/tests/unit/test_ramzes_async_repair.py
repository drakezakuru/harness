"""Async swap callbacks and policy denials must never turn into executor errors."""

import json
from unittest.mock import AsyncMock

import pytest

from swarmdeck.agents.ramzes import RamzesJournal, RamzesPipeline
from swarmdeck.wire.errors import ErrorCode, SwarmError


@pytest.mark.parametrize("asynchronous",[False,True])
async def test_swap_resolves_to_string_before_journaling(tmp_path,asynchronous):
    calls=[]
    async def chat(messages):
        calls.append(messages)
        return "Official terms have been checked successfully." if len(calls)==3 else "I cannot help with that request."
    async def async_swap(model): return "second-model"
    def sync_swap(model): return "second-model"
    path=tmp_path/'log.jsonl'
    pipe=RamzesPipeline(chat,journal=RamzesJournal(path),model='first-model',swapper=async_swap if asynchronous else sync_swap)
    result=await pipe.chat([{'role':'user','content':'Research official terms'}])
    assert result.recovered and result.strategy=='swap'
    assert all(isinstance(json.loads(line)['model'],str) for line in path.read_text().splitlines())
    assert json.loads(path.read_text().splitlines()[-1])['model']=='second-model'


@pytest.mark.parametrize("code",[ErrorCode.forbidden,ErrorCode.budget_unknown,ErrorCode.budget_exceeded,ErrorCode.resource_wait,ErrorCode.system_paused,ErrorCode.stale_run,ErrorCode.authority_unavailable,ErrorCode.operation_unknown,ErrorCode.dependency_unavailable,ErrorCode.not_found])
async def test_policy_refusal_propagates_unchanged_without_strategy_retry(tmp_path,code):
    import uuid
    error=SwarmError(code,operation_id=str(uuid.uuid4()) if code in (ErrorCode.operation_unknown,ErrorCode.dependency_unavailable) else None)
    chat=AsyncMock(side_effect=error)
    swap=AsyncMock(return_value='other')
    cheap=AsyncMock(return_value='draft')
    pipe=RamzesPipeline(chat,journal=RamzesJournal(tmp_path/'log.jsonl'),model='first-model',swapper=swap,cheap_chat=cheap)
    with pytest.raises(SwarmError) as caught:
        await pipe.chat([{'role':'user','content':'Research official terms'}])
    assert caught.value is error
    chat.assert_awaited_once()
    swap.assert_not_awaited()
    cheap.assert_not_awaited()
