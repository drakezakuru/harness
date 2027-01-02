"""P023: resource-held children keep their identity and are not reported as executed."""

import json
import time
import threading
from dataclasses import replace
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.children import ChildManager, ChildReport, ResourceDeferred, ROLES
from sqwidix.limits import Limits
from sqwidix.loop import resume_task, run_task
from sqwidix.resource_passport import measure_resources
from sqwidix.session import Session


def test_wait_children_keeps_the_unissued_queue_and_restores_one_batch_at_a_time():
    issued = []
    limit = {"slots": 0}

    def runner(cid, role, goal, depth, rights, **kwargs):
        issued.append(cid)
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"])
    manager.issue_limit = lambda: limit["slots"]
    manager.spawn("researcher", "one")
    manager.spawn("researcher", "two")
    pending = manager.state()
    assert "resource_wait" in manager.wait_children()
    assert issued == [] and manager.state()["queue"] == pending["queue"]
    limit["slots"] = 1
    first = manager.wait_children()
    assert issued == ["root.1"] and "root.1" in first
    assert [item[0] for item in manager.state()["queue"]] == ["root.2"]
    manager.wait_children()
    assert issued == ["root.1", "root.2"] and manager.state()["queue"] == []


def test_pressure_keeps_the_same_queue_durable_and_resume_requires_stable_recovery(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    workspace = Path(cfg.workspace.root)
    workspace.mkdir()
    (workspace / "input.txt").write_text("light path stays usable\n")
    baseline = measure_resources(workspace)
    scenario = {"at": time.time(), "ram": 8192}
    monkeypatch.setattr("harness.loop.time.time", lambda: scenario["at"])
    monkeypatch.setattr("harness.loop.measure_resources", lambda _workspace: replace(
        baseline, observed_at=scenario["at"], cpu_count=8, load1=0.0,
        ram_available_bytes=scenario["ram"] * 1024 * 1024))
    child_calls = []

    def first_reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append("unexpected")
            return act("finish", summary="Must stay queued")
        turn = sum(message["role"] == "assistant" for message in messages)
        if turn == 0:
            return act("spawn", role="researcher", goal="Inspect the held fixture", task_id="held-task")
        if turn == 1:
            scenario["at"] += 1
            scenario["ram"] = 16
            return act("wait_children")
        if turn == 2:
            return act("read", path="input.txt")
        return act("finish", summary="Held work has not executed")

    first_model = FakeModel(first_reply)
    deps, _ = make_deps(first_model, FakeBridge())
    paused = run_task(cfg, deps, "Keep the queued fixture", "pressure-held")
    assert child_calls == []
    assert "light path stays usable" in first_model.calls[-1][-1]["content"]
    assert paused.stop_reason == "waiting_resources" and paused.partial
    cp = Session(Path(cfg.session.dir), "pressure-held").read_checkpoint()
    assert cp["finished"] is False and cp["resource_governor"]["slots"] == 0
    child_id = cp["children"]["queue"][0][0]
    scenario["ram"] = 8192
    scenario["at"] += 100
    root_turn = {"value": 0}

    def next_reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append("executed")
            return act("finish", summary="Held fixture inspected")
        root_turn["value"] += 1
        if root_turn["value"] == 1:
            return act("wait_children")
        if root_turn["value"] == 2:
            scenario["at"] += 5
            return act("wait_children")
        return act("finish", summary="Held child receipt collected")

    again, _ = make_deps(FakeModel(next_reply), FakeBridge())
    final = resume_task(cfg, again, "pressure-held")
    assert child_calls == ["executed"] and not final.partial
    assert final.stop_reason == "finish"
    rows = [json.loads(line) for line in (Path(cfg.session.dir) / "pressure-held/session.jsonl").read_text().splitlines()]
    starts = [row for row in rows if row.get("kind") == "agent_started" and row.get("agent") == child_id]
    assert len(starts) == 1
    assert Session(Path(cfg.session.dir), "pressure-held").read_checkpoint()["children"]["queue"] == []


def test_pressure_during_dispatch_keeps_unstarted_children_and_their_recipe_bindings(tmp_path):
    issued = []
    limit = {"slots": 4}

    def runner(cid, role, goal, depth, rights, **kwargs):
        issued.append(cid)
        limit["slots"] = 0
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                           owner_session_id="held-owner", recipe_dir=tmp_path / "recipes",
                           issue_limit=lambda: limit["slots"])
    manager.spawn("coder", "one", task_id="one")
    manager.spawn("coder", "two", task_id="two")
    before = manager.state()
    result = manager.wait_children()
    assert issued == ["root.1"] and "root.1" in result
    after = manager.state()
    assert after["queue"] == before["queue"][1:]
    assert manager.resource_held
    assert "root.2" not in manager._results
    assert json.loads((tmp_path / "recipes/two.json").read_text())["status"] == "spawned"
    restored = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                            owner_session_id="held-owner", recipe_dir=tmp_path / "recipes",
                            issue_limit=lambda: 1)
    restored.restore(after)
    restored.wait_children()
    assert issued == ["root.1", "root.2"]


def test_busy_reader_is_not_stopped_when_new_issuance_is_suspended():
    started = threading.Event()
    release = threading.Event()
    issued = []
    limit = {"slots": 2}

    def runner(cid, role, goal, depth, rights, **kwargs):
        issued.append(cid)
        started.set()
        assert release.wait(3)
        return ChildReport(cid, role, goal, False, "finish")

    def capacity():
        if started.is_set():
            limit["slots"] = 0
            release.set()
        return limit["slots"]

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"], issue_limit=capacity)
    manager.spawn("researcher", "one")
    manager.spawn("coder", "two")
    result = manager.wait_children()
    assert issued == ["root.1"] and "root.1" in result
    assert manager._results["root.1"].stop_reason == "finish"
    assert manager.resource_held and [item[0] for item in manager.state()["queue"]] == ["root.2"]


def test_deferred_background_does_not_get_a_false_terminal_receipt_and_can_be_resumed(tmp_path):
    limit = {"slots": 0}
    issued = []
    completed = []

    def runner(cid, role, goal, depth, rights, **kwargs):
        issued.append(cid)
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                           owner_session_id="bg-owner", recipe_dir=tmp_path / "recipes",
                           issue_limit=lambda: limit["slots"], on_background_result=completed.append)
    manager.spawn("researcher", "background fixture", background=True, task_id="held-bg")
    manager.close_background()
    assert issued == [] and completed == []
    assert "root.1" not in manager._results
    snapshot = manager.state()
    assert [row[0] for row in snapshot["queue"]] == ["root.1"]
    assert snapshot["pending"]["root.1"]["background"] is False
    restored = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                            owner_session_id="bg-owner", recipe_dir=tmp_path / "recipes", issue_limit=lambda: 1)
    restored.restore(snapshot)
    restored.wait_children()
    assert issued == ["root.1"]


def test_exact_child_wait_retains_a_deferred_child_and_its_mcp_inheritance():
    from sqwidix.subagent_registry import ALWAYS

    attempts = {"count": 0}
    observed = []
    mcp = {"fixture": {"command": "safe-fixture"}}

    def runner(cid, role, goal, depth, rights, *, mcp_config=None, **kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise ResourceDeferred("synthetic pre-effect pressure")
        observed.append(mcp_config)
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                           parent_mcp_config=mcp, issue_limit=lambda: 1)
    manager.spawn("researcher", "fixture", requested_tools=sorted(ALWAYS))
    assert "resource_wait" in manager.wait_child("root.1")
    assert "root.1" not in manager._results and manager.resource_held
    manager.wait_child("root.1")
    assert observed == [mcp]


def test_fully_held_exact_wait_does_not_spend_or_leak_the_cycle_reservation():
    from sqwidix.limits import Budget

    budget = Budget(time.monotonic)
    limit = {"slots": 0}
    calls = []

    def runner(cid, role, goal, depth, rights, **kwargs):
        calls.append(cid)
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(cycles=1), depth=0, parent_rights=ROLES["lead"],
                           budget=budget, issue_limit=lambda: limit["slots"])
    manager.spawn("researcher", "kept")
    assert "resource_wait" in manager.wait_child("root.1")
    assert budget.cycles == 0 and budget._reserved_cycles == 0
    limit["slots"] = 1
    manager.wait_child("root.1")
    assert calls == ["root.1"] and budget.cycles == 1 and budget._reserved_cycles == 0


def test_late_background_admission_retains_the_same_unstarted_child(tmp_path, monkeypatch):
    from sqwidix import loop

    cfg = make_config(tmp_path)
    Path(cfg.workspace.root).mkdir()
    original = loop.AgentLoop._admit_resource_action
    denied = threading.Event()
    child_calls = []

    def admission(parent, action):
        if action.type == "spawn" and not action.params.get("background"):
            denied.set()
            return False
        return original(parent, action)

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(True)
            return act("finish", summary="Must not start")
        if not any(row["role"] == "assistant" for row in messages):
            return act("spawn", role="researcher", goal="Deferred background", background=True, task_id="late-bg")
        assert denied.wait(3)
        return act("finish", summary="No child result")

    monkeypatch.setattr(loop.AgentLoop, "_admit_resource_action", admission)
    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    report = run_task(cfg, deps, "Preserve late background work", "late-bg-owner")
    assert child_calls == [] and report.stop_reason == "waiting_resources" and report.partial
    cp = Session(Path(cfg.session.dir), "late-bg-owner").read_checkpoint()
    assert cp["finished"] is False and [row[0] for row in cp["children"]["queue"]] == ["root.1"]
    recipe = json.loads((Path(cfg.session.dir) / "late-bg-owner/subagents/late-bg.json").read_text())
    assert recipe["status"] == "spawned"


def test_old_background_owner_cannot_finalize_a_reissued_child(tmp_path, monkeypatch):
    requeued = threading.Event()
    allow_old_owner = threading.Event()
    executing = threading.Event()
    release = threading.Event()
    failures = []
    manager = ChildManager(lambda *args, **kwargs: None, Limits(), depth=0, parent_rights=ROLES["lead"],
                           owner_session_id="race-owner", recipe_dir=tmp_path / "recipes", issue_limit=lambda: 0)
    original_batch = manager._run_batch
    phase = {"background": True}

    def batch(*args, **kwargs):
        result = original_batch(*args, **kwargs)
        if phase["background"]:
            requeued.set()
            assert allow_old_owner.wait(3)
        return result

    def runner(cid, role, goal, depth, rights, **kwargs):
        executing.set()
        assert release.wait(3)
        return ChildReport(cid, role, "Real result", False, "finish")

    manager._runner = runner
    monkeypatch.setattr(manager, "_run_batch", batch)
    manager.spawn("researcher", "race fixture", background=True, task_id="race-task")
    assert requeued.wait(3)
    phase["background"] = False
    manager.issue_limit = lambda: 1

    def wait():
        try:
            manager.wait_child("root.1")
        except BaseException as exc:
            failures.append(type(exc).__name__)

    foreground = threading.Thread(target=wait)
    foreground.start()
    try:
        assert executing.wait(3)
        allow_old_owner.set()
        manager.close_background()
        assert "root.1" not in manager._results, "old background ownership must end atomically with requeue"
        assert json.loads((tmp_path / "recipes/race-task.json").read_text())["status"] == "spawned"
    finally:
        allow_old_owner.set()
        release.set()
        foreground.join(timeout=4)
        manager.close_background()
    assert failures == [] and manager._results["root.1"].summary == "Real result"
    assert json.loads((tmp_path / "recipes/race-task.json").read_text())["status"] == "completed"
