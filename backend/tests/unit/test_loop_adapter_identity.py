"""The deployed loop identity must distinguish workers with registry consumption."""

import hashlib
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from swarmdeck import serve
from swarmdeck.config import load_settings
from swarmdeck.services import planning, registry_directives
from swarmdeck.services.runtime_roles import LOOP_ADAPTER_DIGEST, LOOP_ROLES
from tests.unit.test_harness_runtime_wiring import worker_env

LEGACY_DIGEST = "sha256:" + hashlib.sha256(b"swarmdeck-loop-adapter-1").hexdigest()


@pytest.mark.parametrize("role", sorted(LOOP_ROLES))
def test_current_consumer_identity_excludes_exact_legacy_digest(role):
    task = SimpleNamespace(role=role, params={})
    assert LOOP_ADAPTER_DIGEST != LEGACY_DIGEST
    assert serve.ADAPTER_DIGEST == registry_directives.LOOP_DIGEST == LOOP_ADAPTER_DIGEST
    assert registry_directives._consumer(task, SimpleNamespace(adapter={"digest": LOOP_ADAPTER_DIGEST}))
    assert not registry_directives._consumer(task, SimpleNamespace(adapter={"digest": LEGACY_DIGEST}))


async def test_fresh_runtime_plan_uses_shared_digest_and_preserves_checkpoint_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(serve, "create_app", lambda *a, **k: SimpleNamespace(state=SimpleNamespace()))
    runtime = serve.Runtime(load_settings(worker_env(tmp_path)))
    planner = runtime.worker._planner
    assert planner._adapter_digest == LOOP_ADAPTER_DIGEST
    task = SimpleNamespace(id=uuid.uuid4(), params={}, role="researcher", important=False)

    @asynccontextmanager
    async def transaction(_):
        yield SimpleNamespace(get=AsyncMock(return_value=task))

    monkeypatch.setattr(planning, "transaction", transaction)
    bundle_id = uuid.uuid4()
    monkeypatch.setattr(planning.prompts, "resolve_bundle", AsyncMock(return_value=SimpleNamespace(bundle_id=str(bundle_id))))
    pinned = AsyncMock(return_value=None)
    monkeypatch.setattr(planner, "_pinned", pinned)
    spec = await planner.plan(SimpleNamespace(task_id=str(task.id)))
    assert spec.adapter_digest == LOOP_ADAPTER_DIGEST and spec.execution == "default"
    pinned.return_value = (bundle_id, LEGACY_DIGEST)
    resumed = await planner.plan(SimpleNamespace(task_id=str(task.id)))
    assert resumed.adapter_digest == LEGACY_DIGEST
    await runtime.engine.dispose()
