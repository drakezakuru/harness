"""P022: measured headroom is checked at an expensive action, not just startup."""

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeBrowser, FakeModel, act, make_config, make_deps
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.resource_passport import measure_resources
from sqwidix.session import Session


@pytest.mark.parametrize("blocker,changes", [
    ("resource_ram_headroom", {"ram_available_bytes": 16 * 1024 * 1024}),
    ("resource_cpu_headroom", {"cpu_count": 2, "load1": 10.0}),
    ("resource_measurement_unavailable", {"ram_available_bytes": None}),
])
def test_low_headroom_blocks_browser_but_a_local_read_still_runs(tmp_path, monkeypatch, blocker, changes):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    (workspace / "input.txt").write_text("light read proof\n")
    measured = replace(measure_resources(workspace), **changes)
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(measured, observed_at=time.time()))
    browser = FakeBrowser()
    model = FakeModel([act("browser_open", url="https://fixture.invalid"),
                       act("read", path="input.txt"), act("finish", summary="Read the available fixture")])
    deps, _ = make_deps(model, FakeBridge(), browser=browser)
    report = run_task(cfg, deps, "Inspect the project", "headroom")
    assert browser.calls == [], "an idle tool lane is not measured host capacity"
    assert "light read proof" in model.calls[-1][-1]["content"]
    assert report.partial and blocker in report.limitations
    journal = Path(cfg.session.dir) / "headroom" / "session.jsonl"
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    assert any(row.get("kind") == "resource_admission" and row.get("reason") == blocker for row in rows)
    assert not any(row.get("tool") == "browser_open" for row in rows)


def test_queued_child_is_admitted_again_when_it_actually_starts(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    pressure = {"low": False}
    child_calls = []
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024,
        cpu_count=8, load1=0.0))

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(True)
            return act("finish", summary="child must not start")
        turn = sum(message["role"] == "assistant" for message in messages)
        if turn == 0:
            return act("spawn", role="researcher", goal="Inspect the fixture")
        if turn == 1:
            pressure["low"] = True
            return act("wait_children")
        return act("finish", summary="No child result")

    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    report = run_task(cfg, deps, "Inspect with a queued child", "queued-headroom")
    assert child_calls == [], "a reservation in the pending queue is not host capacity at execution"
    assert report.partial and "resource_ram_headroom" in report.limitations
    assert report.stop_reason == "waiting_resources"
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "queued-headroom/session.jsonl").read_text().splitlines()]
    assert any(row.get("kind") == "resource_issuance" and row["slots"] == 0
               and row["reason"] == "resource_ram_headroom" for row in rows)
    assert Session(Path(cfg.session.dir), "queued-headroom").read_checkpoint()["children"]["queue"]


def test_resource_refusal_survives_resume_without_replaying_the_blocked_action(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    pressure = {"low": True}
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024,
        cpu_count=8, load1=0.0))
    browser = FakeBrowser()
    first, _ = make_deps(FakeModel([act("browser_open", url="https://fixture.invalid"), ModelError("synthetic pause")]),
                         FakeBridge(), browser=browser)
    assert run_task(cfg, first, "Inspect a page", "resume-headroom").partial
    pressure["low"] = False
    again, _ = make_deps(FakeModel([act("finish", summary="No page result")]), FakeBridge(), browser=browser)
    report = resume_task(cfg, again, "resume-headroom")
    assert browser.calls == [], "reopening must never replay a denied action"
    assert report.partial and "resource_ram_headroom" in report.limitations
    assert Session(Path(cfg.session.dir), "resume-headroom").read_checkpoint()["resource_refusals"]


def test_later_success_of_the_same_action_clears_only_its_resource_refusal(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    pressure = {"low": True}
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024,
        cpu_count=8, load1=0.0))
    browser = FakeBrowser()

    def reply(messages):
        turn = sum(message["role"] == "assistant" for message in messages)
        if turn == 1:
            pressure["low"] = False
        return act("browser_open", url="https://fixture.invalid") if turn < 2 else act("finish", summary="Page inspected")

    deps, _ = make_deps(FakeModel(reply), FakeBridge(), browser=browser)
    report = run_task(cfg, deps, "Inspect a page", "retry-headroom")
    assert len(browser.calls) == 1
    assert report.stop_reason == "finish" and not report.partial
    assert not Session(Path(cfg.session.dir), "retry-headroom").read_checkpoint().get("resource_refusals")


def test_headroom_is_resampled_after_the_provider_reply(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    (workspace / "input.txt").write_text("fixture\n")
    original = measure_resources(workspace)
    pressure = {"low": False}

    def observe(_workspace):
        return replace(original, observed_at=time.time(), ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024)

    monkeypatch.setattr("harness.loop.measure_resources", observe)
    browser = FakeBrowser()

    def reply(messages):
        turns = sum(message["role"] == "assistant" for message in messages)
        if turns == 0:
            pressure["low"] = True
            return act("browser_open", url="https://fixture.invalid")
        return act("finish", summary="No browser result")

    deps, _ = make_deps(FakeModel(reply), FakeBridge(), browser=browser)
    report = run_task(cfg, deps, "Inspect a page", "late-pressure")
    assert browser.calls == []
    assert report.partial and "resource_ram_headroom" in report.limitations


@pytest.mark.parametrize("options", [{}, {"target": "local", "task_id": "same-child"},
                                    {"brief": {"objective": "Inspect fixture", "files": [], "done_when": "finish"}}])
def test_successful_queued_retry_clears_the_actual_child_start_refusal(tmp_path, monkeypatch, options):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    now = {"value": time.time()}
    pressure = {"low": False}
    child_calls = []
    monkeypatch.setattr("harness.loop.time.time", lambda: now["value"])
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=now["value"], cpu_count=8, load1=0.0,
        ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024))

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(True)
            return act("finish", summary="Fixture inspected")
        turn = sum(message["role"] == "assistant" for message in messages)
        if turn == 0:
            return act("spawn", role="researcher", goal="Inspect the same fixture", **options)
        if turn == 1:
            pressure["low"] = True
            return act("wait_children")
        if turn in (2, 3):
            pressure["low"] = False
            now["value"] += 5.0
            return act("wait_children")
        return act("finish", summary="The held child completed")

    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    report = run_task(cfg, deps, "Retry a denied queued child", "queued-retry")
    assert child_calls == [True]
    assert report.stop_reason == "finish" and not report.partial
    assert not Session(Path(cfg.session.dir), "queued-retry").read_checkpoint()["resource_refusals"]


def test_reenqueue_without_executing_the_child_does_not_clear_a_refusal(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    pressure = {"low": True}
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), cpu_count=8, load1=0.0,
        ram_available_bytes=(16 if pressure["low"] else 8192) * 1024 * 1024))

    def reply(messages):
        turn = sum(message["role"] == "assistant" for message in messages)
        if turn < 2:
            pressure["low"] = turn == 0
            return act("spawn", role="researcher", goal="Not executed")
        return act("finish", summary="No child was executed")

    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    report = run_task(cfg, deps, "Do not confuse enqueue with execution", "enqueue-only")
    assert report.partial and "resource_ram_headroom" in report.limitations


def test_child_task_serialization_preserves_unresolved_resource_refusals(tmp_path):
    from sqwidix.children import ChildManager, ChildReport
    from sqwidix.limits import Limits
    from sqwidix.subagent_registry import BUILTIN_CORE_TOOLS

    state = {"messages": [], "step": 1, "protocol_errors": 0,
             "resource_refusals": {"a" * 64: "resource_ram_headroom"}}

    def runner(child_id, role, goal, depth, rights, **kw):
        return ChildReport(child_id, role, "Paused after a denied action", True, "model_error", resume_state=state)

    recipes = tmp_path / "recipes"
    manager = ChildManager(runner, Limits(), depth=0, parent_rights=BUILTIN_CORE_TOOLS["lead"],
                           owner="root", recipe_dir=recipes, owner_session_id="resume-owner")
    manager.spawn("researcher", "Inspect the fixture", task_id="child-task")
    manager.wait_children()
    saved = json.loads((recipes / "child-task.state.json").read_text())
    assert saved.get("resource_refusals") == state["resource_refusals"]
    manager.spawn("researcher", "Inspect the fixture", task_id="child-task")
    pending = manager.state()
    restored = ChildManager(runner, Limits(), depth=0, parent_rights=BUILTIN_CORE_TOOLS["lead"],
                            owner="root", recipe_dir=recipes, owner_session_id="resume-owner")
    restored.restore(pending)
    recovered = restored._child_resume[next(iter(restored._child_resume))]
    assert recovered["resource_refusals"] == state["resource_refusals"]


def test_child_task_restore_forwards_the_unresolved_refusal_to_the_loop(tmp_path, monkeypatch):
    from sqwidix import loop

    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    measured = measure_resources(workspace)
    monkeypatch.setattr(loop, "measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), cpu_count=8, load1=0.0, ram_available_bytes=8192 * 1024 * 1024))
    state = {"messages": [], "step": 1, "protocol_errors": 0,
             "resource_refusals": {"a" * 64: "resource_ram_headroom"}}
    original = loop.AgentLoop._run_child
    original_restore = loop.AgentLoop.restore
    seen = []

    def run_child(parent, *args, **kwargs):
        return original(parent, *args, **{**kwargs, "resume_state": state})

    def restore(child, checkpoint):
        original_restore(child, checkpoint)
        seen.append(child._resource_refusal_state())

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            return act("finish", summary="No page was inspected")
        turn = sum(message["role"] == "assistant" for message in messages)
        return [act("spawn", role="researcher", goal="Resume the fixture", task_id="child-task"),
                act("wait_children"), act("finish", summary="Child receipt collected")][turn]

    monkeypatch.setattr(loop.AgentLoop, "_run_child", run_child)
    monkeypatch.setattr(loop.AgentLoop, "restore", restore)
    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    run_task(cfg, deps, "Restore a child task", "restore-resource-child")
    assert seen == [state["resource_refusals"]]


@pytest.mark.parametrize("schema,refusals", [(1, {"a" * 64: "resource_ram_headroom"}),
                                             (2, {"bad-key": "resource_ram_headroom"}), (2, []), (2, None)])
def test_child_resource_state_cannot_downgrade_or_drop_a_malformed_refusal(tmp_path, schema, refusals):
    from sqwidix.children import ChildManager, ChildReport
    from sqwidix.limits import Limits
    from sqwidix.port import ToolError
    from sqwidix.subagent_registry import BUILTIN_CORE_TOOLS

    manager = ChildManager(lambda *args, **kw: ChildReport("root.1", "researcher", "unused", False, "finish"),
                           Limits(), depth=0, parent_rights=BUILTIN_CORE_TOOLS["lead"], owner="root",
                           recipe_dir=tmp_path / "recipes", owner_session_id="resume-owner")
    manager._ensure_private_recipe_dir()
    data = {"schema": schema, "kind": "subagent-state", "messages": [], "step": 0,
            "protocol_errors": 0, "resource_refusals": refusals}
    (tmp_path / "recipes/task.state.json").write_text(json.dumps(data))
    with pytest.raises(ToolError, match="resource_refusals"):
        manager._load_resume_state("task")
    with pytest.raises(ToolError):
        manager._validate_pending_resume_state(json.dumps(data).encode(), "task")


def test_invalid_spawn_brief_remains_a_tool_error_instead_of_crashing_admission(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    (workspace / "input.txt").write_text("read after invalid brief\n")
    measured = measure_resources(workspace)
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        measured, observed_at=time.time(), cpu_count=8, load1=0.0, ram_available_bytes=8192 * 1024 * 1024))
    model = FakeModel([act("spawn", role="researcher", goal="G", brief={
        "objective": "inspect", "files": [], "done_when": "one\ntwo"}),
        act("read", path="input.txt"), act("finish", summary="Continued after invalid input")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "Inspect the fixture", "invalid-resource-brief")
    assert report.stop_reason == "finish"
    assert "Ошибка инструмента" in model.calls[1][-1]["content"]
    assert "read after invalid brief" in model.calls[-1][-1]["content"]
