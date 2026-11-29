"""Role registration and queue diagnostics without services, models or network."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_agent_loop import bootstrap
from test_serve_wiring import env, secret

from swarmdeck.agents.contracts import verify_bootstrap
from swarmdeck.config import load_settings
from swarmdeck.serve import SUPPORTED_ROLES, Runtime
from swarmdeck.services import capabilities, preemption
from swarmdeck.services.runtime_roles import LOOP_ROLES, RUNTIME_ROLES_INFO, role_supported


def test_bootstrap_preserves_finding_role_and_exact_existing_capabilities():
    caps = capabilities.grant_for("finding-researcher")
    assert set(caps) == {"task.control", "artifact.read", "artifact.write", "journal.read", "llm.free", "tools.search", "tools.fetch"}
    boot = bootstrap(role="finding-researcher", capabilities=list(caps))
    verify_bootstrap(boot, run_id=boot.run_id, task_id=boot.task_id)
    assert boot.role == "finding-researcher"
    assert "finding-researcher" in SUPPORTED_ROLES == LOOP_ROLES
    assert role_supported("auto", LOOP_ROLES)
    assert not role_supported("finding-claimer", LOOP_ROLES)


def test_runtime_exposes_actual_configured_executor_set_to_diagnostics(tmp_path):
    import uuid

    runtime = Runtime(load_settings(env(
        tmp_path, SWARMDECK_WORKER="1", SWARMDECK_AGENT_MODEL="smart",
        SWARMDECK_MASTER_KEY_FILE=secret(tmp_path, "master", b"m" * 32),
        SWARMDECK_HMAC_KEY_FILE=secret(tmp_path, "hmac", b"h" * 32),
        SWARMDECK_ARTIFACT_DIR=str(tmp_path / "artifacts"), SWARMDECK_TOOLS_PRODUCER_ID=str(uuid.uuid4()),
    )))
    assert runtime.worker._planner._supported == LOOP_ROLES
    session = runtime.sessionmaker()
    assert session.info[RUNTIME_ROLES_INFO] == runtime.worker._planner._supported


@pytest.mark.parametrize(("gate", "fits", "role", "registered", "expected"), [
    ("paused", True, "finding-claimer", LOOP_ROLES, "paused"),
    ("not_ready", True, "finding-claimer", LOOP_ROLES, "not_ready"),
    ("network_not_ready", True, "finding-claimer", LOOP_ROLES, "network_not_ready"),
    (None, False, "finding-claimer", LOOP_ROLES, "resources"),
    (None, True, "finding-claimer", LOOP_ROLES, "unsupported_role"),
    (None, True, "finding-researcher", LOOP_ROLES, "queue_order"),
    (None, True, "coder", LOOP_ROLES | {"coder"}, "queue_order"),
    (None, True, "finding-claimer", None, "queue_order"),
])
async def test_task_queue_reason_respects_gates_resources_and_actual_runtime(monkeypatch, gate, fits, role, registered, expected):
    global_gate = AsyncMock(return_value=gate)
    capacity = AsyncMock(return_value=fits)
    monkeypatch.setattr(preemption, "_gate_reason", global_gate)
    monkeypatch.setattr(preemption.resources, "executor_fits", capacity)
    session = SimpleNamespace(info={RUNTIME_ROLES_INFO: registered})
    assert await preemption.queue_block_reason(session, task=SimpleNamespace(role=role)) == expected
    if gate:
        capacity.assert_not_awaited()
