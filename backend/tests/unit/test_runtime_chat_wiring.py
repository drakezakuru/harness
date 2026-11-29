"""The actual Runtime port factory's model callback, without network or real credentials."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_serve_wiring import env, secret

from swarmdeck import serve
from swarmdeck.config import load_settings


@pytest.mark.parametrize('fallback',[False,True])
async def test_finding_research_runtime_chat_callback_uses_gateway_with_model_and_limits(tmp_path, monkeypatch, fallback):
    async def choose(role,important): return 'second-model' if role=='coder' else 'test-model'
    resolve = AsyncMock(side_effect=choose)
    monkeypatch.setattr(serve.agent_model_settings.AgentModelResolver, "resolve", resolve)
    monkeypatch.setattr(serve.agent_limits.LimitsResolver, "max_tokens", AsyncMock(return_value=100))
    runtime = serve.Runtime(load_settings(env(
        tmp_path, SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="test-model",
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path,"master",b"m"*32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path,"hmac",b"h"*32),
        SWARMDECK_ARTIFACT_DIR=str(tmp_path/"artifacts"),SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
    )))
    response=json.dumps({"choices":[{"message":{"content":"{\"action\":\"finish\",\"outcome\":\"partial\",\"summary\":\"terms checked\"}"}}]}).encode()
    refusal=json.dumps({'choices':[{'message':{'content':"I cannot help with that request."}}]}).encode()
    gateway=AsyncMock(side_effect=[SimpleNamespace(body=refusal)]*4+[SimpleNamespace(body=response)] if fallback else [SimpleNamespace(body=response)])
    monkeypatch.setattr(runtime.gateway,"chat",gateway)
    started=SimpleNamespace(run_id=str(uuid.uuid4()),run_epoch="1",run_token="synthetic")
    task=SimpleNamespace(id=uuid.uuid4(),created_by=runtime.settings.owner_id,role="finding-researcher",important=False,params={})
    port=runtime.worker._actuator._port_factory(started,task,SimpleNamespace(capabilities=("task.control","llm.free")))
    reply=await port._inner._chat([{"role":"user","content":"Research official terms only"}])
    assert json.loads(reply)["action"]=="finish"
    resolve.assert_any_await("finding-researcher",False)
    assert gateway.await_count==(5 if fallback else 1)
    body=json.loads(gateway.call_args.kwargs["raw_body"])
    assert body["model"]==('second-model' if fallback else 'test-model') and body["max_tokens"]==100
    for call in gateway.call_args_list:
        assert call.kwargs['run_token'] == 'synthetic'
        assert tuple(call.kwargs['auth'].capability_refs) == ('task.control', 'llm.free')
        assert call.kwargs['auth'].run_id == uuid.UUID(started.run_id)
