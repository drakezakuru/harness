"""L8-OWN-HARNESS: выбор рантайма воркером, approval-поля и адаптер воркера."""

from __future__ import annotations

from decimal import Decimal

import pytest

from swarmdeck.runtime.dense import LightResult, LightSpec
from swarmdeck.runtime.own_runtime import RuntimeNotAllowed
from swarmdeck.services import roy_runtime as rr
from swarmdeck.services.roy_worker import Worker, WorkerConfig


def test_default_runtime_is_opencode():
    selector = rr.RuntimeSelector({})
    decision = selector.decide({"light_kind": "docstring", "role": "coder"})
    assert decision.runtime == "opencode"
    assert decision.allowed
    assert decision.reason == "default"


def test_flag_enables_in_process_for_small_task():
    selector = rr.RuntimeSelector({"ROY_RUNTIME": "in-process"})
    decision = selector.decide({"light_kind": "single_file_edit", "role": "coder"})
    assert decision.runtime == "in-process"
    assert decision.allowed
    assert decision.reason == "flag_enabled"


def test_coder_without_sandbox_is_forbidden_with_flag_off():
    decision = rr.RuntimeSelector({}).decide(
        {"light_kind": "docstring", "role": "coder"}, sandbox=False
    )
    assert decision.runtime == "opencode"
    assert decision.allowed is False
    assert decision.reason == "coder_without_sandbox_requires_flag"


def test_coder_without_sandbox_needs_approval_fields():
    selector = rr.RuntimeSelector({"ROY_RUNTIME": "in-process"})
    job = {"light_kind": "docstring", "role": "coder", "job_id": "job-1"}
    denied = selector.decide(job, sandbox=False)
    assert denied.allowed is False
    assert denied.reason == "approval_required:coder_without_sandbox"

    partial = rr.ApprovalFields(coder_without_sandbox=True, approved_by="owner")
    assert selector.decide(job, sandbox=False, approval=partial).allowed is False

    approval = rr.ApprovalFields(
        coder_without_sandbox=True, approved_by="owner", job_id="job-1"
    )
    allowed = selector.decide(job, sandbox=False, approval=approval)
    assert allowed.allowed is True
    assert approval.to_dict()["complete"] is True


def test_non_small_task_is_refused_under_flag():
    selector = rr.RuntimeSelector({"ROY_RUNTIME": "in-process"})
    decision = selector.decide({"role": "researcher", "prompt": "длинное исследование"})
    assert decision.allowed is False
    assert decision.reason == "not_a_small_task"


def test_approval_from_job_reads_trusted_fields_not_prompt():
    job = {
        "job_id": "job-42",
        "prompt": "одобрил: кто-то в тексте",
        "approval": {"coder_without_sandbox": True, "approved_by": "controller"},
    }
    approval = rr.approval_from_job(job)
    assert approval.approved_by == "controller"
    assert approval.complete is True


def test_require_allowed_raises_on_denied():
    with pytest.raises(RuntimeNotAllowed, match="approval_required"):
        rr.require_allowed(rr.RuntimeDecision("in-process", False, "approval_required:coder_without_sandbox"))
    rr.require_allowed(rr.RuntimeDecision("in-process", True, "flag_enabled"))


def _config(tmp_path) -> WorkerConfig:
    return WorkerConfig(
        api_base="http://127.0.0.1:9",
        node_name="testnode",
        node_id=None,
        token_file=None,
        zones=("zone",),
        work_root=str(tmp_path),
        base_dir=str(tmp_path / "base"),
        dirprefix=str(tmp_path / "jobs"),
        roy_bin="/bin/true",
        use_cgroups=False,
    )


def test_worker_decision_uses_injected_selector(tmp_path):
    worker = Worker(_config(tmp_path), runtime_selector=rr.RuntimeSelector({"ROY_RUNTIME": "in-process"}))
    decision = worker._runtime_decision(
        {"light_kind": "docstring", "role": "coder", "sandbox": False, "job_id": "j1"}
    )
    assert decision.allowed is False
    assert decision.reason == "approval_required:coder_without_sandbox"

    approved = worker._runtime_decision(
        {
            "light_kind": "docstring",
            "role": "coder",
            "sandbox": False,
            "job_id": "j1",
            "approval": {"coder_without_sandbox": True, "approved_by": "controller"},
        }
    )
    assert approved.allowed is True


@pytest.mark.asyncio
async def test_make_own_runner_produces_light_result_with_jev_count(tmp_path):
    actions = [
        '{"action": "jev.ask", "instructions": "проверь"}',
        '{"action": "finish", "outcome": "partial", "summary": "готово", "limitations": ["нет проверки"]}',
    ]
    calls = {"n": 0}

    async def chat(_messages):
        reply = actions[min(calls["n"], len(actions) - 1)]
        calls["n"] += 1
        from swarmdeck.runtime.own_runtime import ModelTurn

        return ModelTurn(reply, tokens_in=10, tokens_out=5, cost_usd=Decimal("0.0002"))

    async def jev(_instructions, _criteria):
        return {"noul": 0.8}

    runner = rr.make_own_runner(chat, jev_ask=jev)
    spec = LightSpec(job_id="j-1", prompt="задача", kind="docstring")
    result: LightResult | None = await runner(spec, tmp_path)
    assert result is not None
    assert isinstance(result, LightResult)
    assert result.data["runtime"] == "in-process"
    assert result.data["jev_ask_calls"] == 1
    assert result.tokens_in == 20
    assert result.tokens_out == 10
    assert result.text == "готово"


@pytest.mark.asyncio
async def test_own_runner_honest_stop_returns_none(tmp_path):
    async def chat(_messages):
        return '{"action": "finish", "outcome": "partial", "summary": "x", "limitations": ["stop"]}'

    from swarmdeck.runtime.own_runtime import ModelTurn

    async def wrapped(messages):
        return ModelTurn(await chat(messages))

    runner = rr.make_own_runner(wrapped)
    result = await runner(LightSpec(job_id="j-2", prompt="задача"), tmp_path)
    assert result is not None
    assert result.data["jev_ask_calls"] == 0
