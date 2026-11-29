"""A typed model refusal produces an honest result, not executor_error."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_agent_loop import bootstrap

from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.wire.errors import ErrorCode, SwarmError


@pytest.mark.parametrize('closing',[False,True])
@pytest.mark.parametrize('code',[ErrorCode.forbidden,ErrorCode.budget_unknown,ErrorCode.budget_exceeded,ErrorCode.resource_wait,ErrorCode.dependency_unavailable])
async def test_model_policy_denial_has_explicit_result_code(monkeypatch,code,closing):
    from swarmdeck.runtime import actuator as module
    monkeypatch.setattr(module,'run_agent',AsyncMock(side_effect=SwarmError(code)))
    port=SimpleNamespace(finish=AsyncMock())
    actuator=InProcessActuator(None,lambda *args:port,closing=lambda:closing)
    await actuator._run('synthetic',bootstrap(role='finding-researcher'),'official terms research',port)
    if closing:
        port.finish.assert_not_awaited()
    else:
        port.finish.assert_awaited_once_with('partial',f'Вызов модели недоступен ({code.value}).',[code.value],[])
