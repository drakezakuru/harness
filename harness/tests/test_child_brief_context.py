"""P026: compact child task input, current physical budget and context isolation."""

import json
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.loop import run_task
from sqwidix.tools import workspace_capabilities

BRIEF = {"objective": "Inspect only value.txt", "files": ["value.txt"],
         "done_when": ["Report the observed value"], "checks": ["value-is-42"]}
MARKER = "## Контракт ребёнка\n"


def contract(messages):
    blocks = [row["content"].partition(MARKER)[2] for row in messages if MARKER in row["content"]]
    assert len(blocks) == 1, "child input needs one host contract, not the parent chat"
    return json.JSONDecoder().raw_decode(blocks[0])[0]


@pytest.mark.parametrize("role", ["researcher", "coder"])
def test_child_gets_brief_effective_tools_and_current_budget_without_parent_history(tmp_path, role):
    cfg = make_config(tmp_path, limits={"seconds": 300, "steps": 30})
    work = Path(cfg.workspace.root)
    work.mkdir()
    (work / "value.txt").write_text("42\n")
    (work / "parent.txt").write_text("ROOT-ONLY-OBSERVATION-P026\n")
    clock = [0.0]
    inputs = []

    def reply(messages):
        n = sum(row["role"] == "assistant" for row in messages)
        if f"ролью {role}" in messages[0]["content"]:
            inputs.append(messages)
            if n == 0:
                clock[0] = 30.0
                return act("read", path="value.txt")
            return act("finish", summary="Observed 42")
        if n == 0:
            return act("read", path="parent.txt")
        if n == 1:
            clock[0] = 10.0
            return act("spawn", role=role, goal="Inspect value.txt", brief=BRIEF, task_id="brief-child",
                       limits={"seconds": 120, "steps": 12})
        if n == 2:
            clock[0] = 25.0
            return act("wait_children")
        return act("finish", summary="Parent reviewed the separate observation")

    deps, _ = make_deps(FakeModel(reply), FakeBridge(), clock=lambda: clock[0])
    result = run_task(cfg, deps, "Root plan includes ROOT-PRIVATE-PLAN-P026; delegate only value.txt", "brief")
    assert result.stop_reason == "finish" and not result.partial
    assert len(inputs) == 2
    first, second = map(contract, inputs)
    assert first["remaining_seconds"] == 95.0 and second["remaining_seconds"] == 90.0
    assert first["remaining_steps"] == 12 and second["remaining_steps"] == 11
    assert "read" in first["allowed_tools"] and "finish" in first["allowed_tools"]
    assert ("write" in first["allowed_tools"]) is (role == "coder")
    assert not {"spawn", "wait_children", "ask_user"}.intersection(first["allowed_tools"])
    assert "finish.params" in first["result_format"]
    assert inputs[0][0]["content"] == inputs[1][0]["content"]
    text = json.dumps(inputs, ensure_ascii=False)
    assert "ROOT-PRIVATE-PLAN-P026" not in text and "ROOT-ONLY-OBSERVATION-P026" not in text
    assert "objective: Inspect only value.txt" in text and "checks: value-is-42" in text
    assert "files: value.txt" in text and "done_when: Report the observed value" in text
    assert "max_tokens" not in json.dumps(first) and "tokens" not in first
    checkpoint = json.loads((Path(cfg.session.dir) / "brief/checkpoint.json").read_text())
    assert not any(MARKER in row.get("content", "") for row in checkpoint["messages"])
    child_saved = json.loads((Path(cfg.session.dir) / "brief/subagents/brief-child.state.json").read_text())
    assert not any(MARKER in row.get("content", "") for row in child_saved["messages"])
    queries = [json.loads(line) for line in (Path(cfg.session.dir) / "brief/queries.jsonl").read_text().splitlines()]
    child_queries = [row for row in queries if row.get("agent") == "root.1"]
    assert [row["messages"] for row in child_queries] == inputs


def test_unbounded_child_context_does_not_invent_a_time_or_step_ceiling(tmp_path):
    cfg = make_config(tmp_path)
    seen = []

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            seen.append(contract(messages))
            return act("finish", summary="Observation returned")
        n = sum(row["role"] == "assistant" for row in messages)
        return [act("spawn", role="researcher", goal="Inspect the fixture"),
                act("wait_children"), act("finish", summary="Done")][n]

    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    assert run_task(cfg, deps, "Inspect with one observer", "unbounded").stop_reason == "finish"
    assert len(seen) == 1 and seen[0]["remaining_seconds"] is None and seen[0]["remaining_steps"] is None


def test_two_workspace_memory_stores_and_child_requests_do_not_mix_project_notes(tmp_path):
    sessions = tmp_path / "shared-sessions"
    contexts = {}
    configs = {}
    for project in ("a", "b"):
        cfg = make_config(tmp_path / project, session={"dir": str(sessions)})
        work = Path(cfg.workspace.root)
        work.mkdir(parents=True)
        (work / "value.txt").write_text(f"PROJECT-{project.upper()}-NOTE-P026\n")
        caps = workspace_capabilities(cfg)
        caps.project_memory.add_fact(f"Project {project} fact", rel_path="value.txt",
                                     quote=f"PROJECT-{project.upper()}-NOTE-P026")
        configs[project] = cfg
        contexts[project] = caps
    assert contexts["a"].project_memory.storage_dir != contexts["b"].project_memory.storage_dir
    observed = []

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            observed.append(json.dumps(messages, ensure_ascii=False))
            return act("finish", summary="Project A observation")
        n = sum(row["role"] == "assistant" for row in messages)
        return [act("spawn", role="researcher", goal="Inspect value.txt", brief=BRIEF),
                act("wait_children"), act("finish", summary="Collected A")][n]

    cfg = configs["a"]
    caps = workspace_capabilities(cfg)
    deps, _ = make_deps(FakeModel(reply), FakeBridge(), project_memory=caps.project_memory)
    assert run_task(cfg, deps, "Inspect project A", "project-a").stop_reason == "finish"
    assert len(observed) == 1 and "PROJECT-A-NOTE-P026" in observed[0]
    assert "PROJECT-B-NOTE-P026" not in observed[0]


def test_unknown_child_role_returns_reason_before_allocation_and_parent_keeps_description(tmp_path):
    cfg = make_config(tmp_path)
    model = FakeModel([act("spawn", role="unknown-p026", goal="Keep this part for the parent", brief=BRIEF),
                       act("finish", summary="Parent retained the part description")])
    deps, _ = make_deps(model, FakeBridge())
    assert run_task(cfg, deps, "Inspect the fixture", "unknown").stop_reason == "finish"
    assert "неизвестная роль" in model.calls[1][-1]["content"] and "unknown-p026" in model.calls[1][-1]["content"]
    saved = json.loads((Path(cfg.session.dir) / "unknown/checkpoint.json").read_text())
    assert saved["children"]["queue"] == []
    assert "Keep this part for the parent" in json.dumps(saved["messages"])


@pytest.mark.parametrize("kind", ["empty", "prompt_too_long"])
def test_child_retries_rebuild_current_contract_without_persisting_old_snapshot(tmp_path, kind):
    from sqwidix.model import ModelError

    cfg = make_config(tmp_path, limits={"seconds": 300})
    clock = [0.0]
    seen = []
    work = Path(cfg.workspace.root)
    work.mkdir()
    for number in range(7):
        (work / f"input{number}.txt").write_text(f"value {number}\n")

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            n = len(seen)
            seen.append(contract(messages))
            if kind == "empty" and n == 0:
                clock[0] = 7.0
                return ""
            if kind == "prompt_too_long" and n == 7:
                clock[0] = 9.0
                raise ModelError("413 prompt_too_long")
            if kind == "prompt_too_long" and n < 7:
                return act("read", path=f"input{n}.txt")
            return act("finish", summary="Child completed")
        n = sum(row["role"] == "assistant" for row in messages)
        return [act("spawn", role="researcher", goal="Inspect inputs", limits={"seconds": 100}),
                act("wait_children"), act("finish", summary="Parent checked")][n]

    deps, _ = make_deps(FakeModel(reply), FakeBridge(), clock=lambda: clock[0])
    assert run_task(cfg, deps, "Inspect fixture inputs", "retry").stop_reason == "finish"
    assert len(seen) == (2 if kind == "empty" else 9)
    assert seen[-1]["remaining_seconds"] == (93.0 if kind == "empty" else 91.0)


def test_restored_child_step_and_elapsed_budget_are_used_in_new_request_context(tmp_path):
    from sqwidix.limits import Limits
    from sqwidix.loop import AgentLoop, _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path, limits={"seconds": 120, "steps": 20})
    deps, _ = make_deps(FakeModel([]), FakeBridge(), clock=lambda: 50.0)
    root = _build(cfg, deps, Session(Path(cfg.session.dir), "restored").create(), elapsed=35.0)
    child = AgentLoop(root.s, agent_id="root.1", role="researcher", goal="Inspect value.txt", depth=1,
                      allowed=frozenset({"read", "finish"}), limits=Limits(seconds=90, steps=10))
    checkpoint = {"messages": list(child.messages), "step": 3, "protocol_errors": 0}
    child.restore(checkpoint)
    saved = json.dumps(child.messages)
    current = contract(child._child_request_messages(child.messages))
    assert current["remaining_seconds"] == 55.0 and current["remaining_steps"] == 7
    assert json.dumps(child.messages) == saved and child.messages[0]["content"] == checkpoint["messages"][0]["content"]


def test_request_context_copies_image_list_without_modifying_saved_messages(tmp_path):
    from copy import deepcopy
    from sqwidix.loop import AgentLoop, _build
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    root = _build(cfg, deps, Session(Path(cfg.session.dir), "images").create())
    child = AgentLoop(root.s, agent_id="root.1", role="researcher", goal="Observe", depth=1,
                      allowed=frozenset({"read", "finish"}))
    messages = [{"role": "system", "content": "pinned"}, {"role": "user", "content": [
        {"type": "text", "text": "Observe the attached fixture"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,fixture"}}]}]
    before = deepcopy(messages)
    actual = child._child_request_messages(messages)
    assert messages == before and actual[0]["content"] == "pinned"
    assert actual[1]["content"][:-1] == before[1]["content"]
    assert MARKER in actual[1]["content"][-1]["text"]
