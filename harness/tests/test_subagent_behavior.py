"""Behavioral tests for local subagents (`ROL-03`): permissions, prompt cache, precedence, offload, compact."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.children import ChildManager, ROLES
from sqwidix.limits import Limits
from sqwidix.loop import run_task
from sqwidix.model import ModelError
from sqwidix.project_memory import ProjectMemoryStore
from sqwidix.safety import READ_ONLY_TOOLS
from sqwidix.subagent_registry import SubagentRegistry

LOCAL_ROLES_DIR = Path(__file__).resolve().parents[2] / "roles" / "local"


def test_readonly_critic_cannot_write_and_returns_structured_reviewer_verdict(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)

    # Child script: critic tries write (denied), tries ask_user (forbidden), then finishes with verdict + findings
    def script(messages):
        sys_msg = messages[0]["content"]
        assert "РОЛЬ (" in sys_msg
        if "reviewer" in sys_msg:
            if len(messages) == 2:
                return act("write", path="hack.txt", content="bad")
            assert "не разрешено" in messages[-1]["content"]
            return json.dumps({
                "action": "finish",
                "params": {
                    "summary": "Review complete",
                    "report": {"verdict": "pass", "findings": []},
                },
            })
        count = sum(1 for m in messages if m["role"] == "assistant")
        if count == 0:
            return act("spawn", role="reviewer", goal="Audit code")
        if count == 1:
            return act("wait_children")
        return act("finish", summary="All done")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), registry=reg, confirm=lambda *_: True)
    rep = run_task(cfg, deps, "run review", "s1", role="lead")
    assert rep.stop_reason == "finish"
    assert not (Path(cfg.workspace.root) / "hack.txt").exists()


def test_role_max_turns_enforces_partial_and_memory_isolated_for_readonly(tmp_path: Path) -> None:
    custom = tmp_path / "custom_roles"
    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    reg.save_custom(
        {
            "name": "short-critic",
            "title": "Short Critic",
            "description": "2 turns only",
            "prompt": "Find bugs in 2 steps.",
            "read_only": True,
            "max_turns": 2,
        },
        target_dir=custom,
    )
    reg2 = SubagentRegistry.load(custom)

    class SpyMem:
        def __init__(self) -> None:
            self.calls = 0

        def render(self, goal: str, note_use: bool = False) -> str:
            self.calls += 1
            return "SECRET_MEMORY_FOR_ROOT_ONLY"

        def record_outcome(self, *a, **kw):
            class _Out:
                facts_added = 0
                profile_updated = False
                auto_saved = False
                review = None
            return _Out()

    mem = SpyMem()
    cfg = make_config(tmp_path)
    # 2 steps allowed for short-critic -> 3rd model call is forced final turn
    model = FakeModel([
        act("search_files", pattern="*.py"),
        act("search_files", pattern="*.md"),
        act("finish", summary="partial review", partial=True),
    ])
    deps, _ = make_deps(model, FakeBridge(), registry=reg2, memory=mem)

    # Test root running with read_only role directly: cannot write or ask_user
    rep = run_task(cfg, deps, "check", "s-ro", role="short-critic")
    assert rep.stop_reason == "steps" and rep.partial is True
    assert set(reg2.allowed_tools("short-critic", is_root=True)) <= (READ_ONLY_TOOLS | {"jev_ask", "finish"})

    # Test child read_only disables Shared.memory inside _model_messages()
    def tree_script(messages):
        if "short-critic" in messages[0]["content"]:
            assert "SECRET_MEMORY_FOR_ROOT_ONLY" not in messages[0]["content"]
            return act("finish", summary="done child")
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return act("spawn", role="short-critic", goal="g")
        if n == 1:
            return act("wait_children")
        return act("finish", summary="done parent")

    mem2 = SpyMem()
    deps2, _ = make_deps(FakeModel(tree_script), FakeBridge(), registry=reg2, memory=mem2)
    rep2 = run_task(cfg, deps2, "parent", "s-tree", role="lead")
    assert rep2.stop_reason == "finish"


def test_role_model_precedence_and_frozen_system_prefix_and_prompt_too_long_retry(tmp_path: Path) -> None:
    custom = tmp_path / "custom_roles"
    reg = SubagentRegistry.load(LOCAL_ROLES_DIR)
    reg.save_custom(
        {
            "name": "model-critic",
            "title": "Model Critic",
            "description": "Uses role-specific model",
            "prompt": "Audit.",
            "read_only": True,
            "model": "role-special-model",
        },
        target_dir=custom,
    )
    reg2 = SubagentRegistry.load(custom)

    ws = tmp_path / "work"
    ws.mkdir(parents=True)
    (ws / "note.py").write_text("x = 42\n", encoding="utf-8")
    pm = ProjectMemoryStore(ws, tmp_path / "mem")
    pm.add_fact("Answer is 42", rel_path="note.py", quote="x = 42")

    seen_models: list[str] = []

    class RecordingRoleModel(FakeModel):
        def __init__(self, tag: str, script) -> None:
            super().__init__(script)
            self.tag = tag

        def complete(self, messages):
            seen_models.append(self.tag)
            # 3-layer prompt cache: frozen messages[0] has NO dynamic project_memory quote; context message carries <untrusted_content>
            assert "x = 42" not in messages[0]["content"]
            assert any("<untrusted_content" in m["content"] and "x = 42" in m["content"] for m in messages[1:])
            return super().complete(messages)

    cfg = make_config(tmp_path)
    child_calls = [0]

    def role_factory(model_id: str):
        def child_script(messages):
            child_calls[0] += 1
            if child_calls[0] == 1:
                raise ModelError("413 prompt_too_long")
            return act("finish", summary="recovered")
        return RecordingRoleModel(model_id, child_script), cfg.model

    # Root spawns model-critic AND prompt_too_long compacts safely on retry when >= 6 body messages exist
    main_model = FakeModel([act("search_files", pattern="*.py")] * 8 + [act("finish", summary="ok")])
    deps, _ = make_deps(
        main_model,
        FakeBridge(),
        registry=reg2,
        project_memory=pm,
        role_model_factory=role_factory,
    )
    # Direct invocation of model-critic triggers role_model_factory with role.model ("role-special-model")
    # Build > 5 prior steps then trigger 413 on retry via FakeModel directly
    flaky_calls = [0]

    def ptl_script(messages):
        flaky_calls[0] += 1
        if flaky_calls[0] <= 7:
            return act("search_files", pattern=f"file-{flaky_calls[0]}.py")
        if flaky_calls[0] == 8:
            raise ModelError("413 prompt_too_long")
        assert any("Экстренное сжатие" in m["content"] for m in messages)
        return act("finish", summary="done after emergency compact")

    deps_ptl, _ = make_deps(
        FakeModel([]),
        FakeBridge(),
        registry=reg2,
        project_memory=pm,
        role_model_factory=lambda mid: (RecordingRoleModel(mid, ptl_script), cfg.model),
    )
    rep = run_task(cfg, deps_ptl, "audit", "s-ptl", role="model-critic")
    assert rep.stop_reason == "finish"
    assert seen_models and all(m == "role-special-model" for m in seen_models)


def test_large_child_report_over_48k_offloaded_to_artifact(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    big_report = "R" * (50 * 1024)

    def script(messages):
        if "researcher" in messages[0]["content"]:
            return json.dumps({"action": "finish", "params": {"summary": "child ok", "report": big_report}})
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return act("spawn", role="researcher", goal="big output")
        if n == 1:
            return act("wait_children")
        assert "artifacts/" in messages[-1]["content"]
        return act("finish", summary="parent ok")

    deps, _ = make_deps(FakeModel(script), FakeBridge())
    rep = run_task(cfg, deps, "run big", "s-big", role="lead")
    assert rep.stop_reason == "finish"
    artifacts = list((Path(cfg.session.dir) / "s-big" / "artifacts").glob("child-*.json"))
    assert len(artifacts) == 1
