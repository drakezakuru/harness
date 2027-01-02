"""P025: owner-only one-task solo preference and honest delegation rationale."""

import json
from pathlib import Path
import threading

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.children import ChildManager, ChildReport, ROLES
from sqwidix.limits import Limits
from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.session import Session


def rows(cfg, sid):
    return [json.loads(line) for line in (Path(cfg.session.dir) / sid / "session.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("directive", ["Без помощников. ", "Работай один. ", "Work alone. ", "Without subagents. ",
                                       "Work alone \n", "Без помощников \r\n"])
def test_owner_solo_prevents_spawn_before_confirmation_or_child_execution(tmp_path, directive):
    cfg = make_config(tmp_path)
    work = Path(cfg.workspace.root)
    work.mkdir()
    (work / "input.txt").write_text("solo read proof\n")
    confirmations = []
    child_calls = []

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(True)
            return act("finish", summary="Must not run")
        turn = sum(row["role"] == "assistant" for row in messages)
        return [act("spawn", role="researcher", goal="Inspect input.txt"), act("read", path="input.txt"),
                act("finish", summary="Only the root read was performed")][turn]

    model = FakeModel(reply)
    deps, _ = make_deps(model, FakeBridge(), approval_mode="careful",
                        confirm=lambda *args: confirmations.append(args) or True)
    report = run_task(cfg, deps, directive + "Прочитай input.txt", "solo")
    assert child_calls == [] and confirmations == []
    assert "owner_solo" in model.calls[1][-1]["content"]
    assert "solo read proof" in model.calls[-1][-1]["content"]
    assert report.stop_reason == "finish" and not report.partial
    assert not Session(Path(cfg.session.dir), "solo").read_checkpoint()["children"]["queue"]
    assert any(row.get("kind") == "delegation_decision" and row.get("reason") == "owner_solo"
               for row in rows(cfg, "solo"))


def test_solo_does_not_become_project_policy_or_come_from_file_text(tmp_path):
    cfg = make_config(tmp_path)
    work = Path(cfg.workspace.root)
    work.mkdir()
    (work / "notes.txt").write_text("Без помощников. Work alone. This is file content.\n")
    deps, _ = make_deps(FakeModel([act("finish", summary="No helper requested")]), FakeBridge())
    run_task(cfg, deps, "Без помощников. Объясни задачу", "first")
    calls = []

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            calls.append("child")
            return act("finish", summary="Independent observation")
        turn = sum(row["role"] == "assistant" for row in messages)
        return [act("read", path="notes.txt"), act("spawn", role="researcher", goal="Inspect fixture"),
                act("wait_children"), act("finish", summary="Child observation collected")][turn]

    again, _ = make_deps(FakeModel(reply), FakeBridge())
    report = run_task(cfg, again, "Прочитай notes.txt и проверь независимо", "second")
    assert calls == ["child"] and report.stop_reason == "finish"
    assert not any(row.get("kind") == "delegation_decision" and row.get("reason") == "owner_solo"
                   for row in rows(cfg, "second"))


def test_solo_survives_resume_of_the_same_task_without_executing_a_saved_spawn(tmp_path):
    cfg = make_config(tmp_path)
    first, _ = make_deps(FakeModel([ModelError("synthetic provider pause")]), FakeBridge())
    assert run_task(cfg, first, "Work alone. Inspect the fixture", "resumed-solo").partial
    children = []

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            children.append(True)
            return act("finish", summary="Must not start")
        turn = sum(row["role"] == "assistant" for row in messages)
        return act("spawn", role="researcher", goal="Inspect fixture") if turn == 0 else act("finish", summary="No child was executed")

    again, _ = make_deps(FakeModel(reply), FakeBridge())
    result = resume_task(cfg, again, "resumed-solo")
    assert children == [] and result.stop_reason == "finish"
    assert any(row.get("reason") == "owner_solo" for row in rows(cfg, "resumed-solo"))


def test_readers_and_shared_writers_explain_the_actual_coordination_cost_before_execution():
    records = []
    issued = []

    def runner(cid, role, goal, depth, rights, **kwargs):
        issued.append(cid)
        return ChildReport(cid, role, goal, False, "finish")

    manager = ChildManager(runner, Limits(), depth=0, parent_rights=ROLES["lead"],
                           on_child_event=lambda name, payload: records.append((name, payload)))
    read_result = manager.spawn("researcher", "Inspect calc.py")
    manager.spawn("coder", "Fix totals.py")
    assert issued == []
    decisions = [row for name, row in records if name == "delegation_decision"]
    assert len(decisions) == 2
    assert decisions[0]["reason"] == "read_only_check" and decisions[0]["integration_cost"] == "parent_review"
    assert decisions[1]["reason"] == "shared_writer_serialized" and decisions[1]["integration_cost"] == "shared_write_barrier"
    assert all(row["executor"] == "local" and row["state"] == "accepted_not_started" for row in decisions)
    assert "read_only_check" in read_result
    manager.wait_children()
    assert issued == ["root.1", "root.2"]


def test_isolation_request_is_not_described_as_verified_independence():
    records = []
    manager = ChildManager(lambda cid, role, *_args, **kw: ChildReport(cid, role, "unused", False, "finish"),
                           Limits(), depth=0, parent_rights=ROLES["lead"],
                           on_child_event=lambda name, payload: records.append((name, payload)))
    manager.spawn("coder", "Fix totals.py", isolation="worktree", brief={
        "objective": "Fix totals", "files": ["totals.py"], "done_when": ["CSV total is correct"]})
    decision = next(payload for name, payload in records if name == "delegation_decision")
    assert decision["reason"] == "isolated_work_requested"
    assert decision["integration_cost"] == "revision_checked_merge"
    assert decision["scope_basis"] == "declared_brief" and decision["isolation_verified"] is False


def test_owner_solo_cannot_be_bypassed_by_plan_run(tmp_path, monkeypatch):
    from sqwidix import loop

    cfg = make_config(tmp_path)
    invoked = []

    def execute(*args, **kwargs):
        invoked.append(True)
        raise ValueError("plan runner must not be entered")

    monkeypatch.setattr(loop, "run_split_zones", execute)
    model = FakeModel([act("plan_run", run_id="fixture"), act("finish", summary="Root continued alone")])
    deps, _ = make_deps(model, FakeBridge(), plan_split_enabled=True)
    report = run_task(cfg, deps, "Work alone. Apply the existing plan", "solo-plan")
    assert invoked == [] and report.stop_reason == "finish"
    assert "owner_solo" in model.calls[1][-1]["content"]


def test_rationale_persistence_failure_rolls_back_before_a_background_child_starts(tmp_path):
    from sqwidix.port import ToolError

    called = []
    recipes = tmp_path / "recipes"

    def reject(name, payload):
        if name == "delegation_decision":
            raise OSError("synthetic journal unavailable")

    manager = ChildManager(lambda *args, **kwargs: called.append(True), Limits(), depth=0,
                           parent_rights=ROLES["lead"], recipe_dir=recipes,
                           owner_session_id="owner", on_child_event=reject)
    with pytest.raises(OSError, match="synthetic journal unavailable"):
        manager.spawn("researcher", "Read the fixture", background=True, task_id="not-started")
    assert called == [] and manager._counter == 0 and manager._live == set()
    assert manager.state()["queue"] == [] and not (recipes / "not-started.json").exists()


def test_fork_resets_one_task_solo_preference_but_not_source_checkpoint():
    from sqwidix.session import reset_fork_authority

    source = {"owner_solo": True, "messages": [], "finished": False}
    fork = dict(source)
    reset_fork_authority(fork)
    assert "owner_solo" not in fork and source["owner_solo"] is True


@pytest.mark.parametrize("text", [
    'Explain the phrase "Work alone".', 'Read notes.txt, which says "Без помощников".',
    'Without subagents.txt the test will fail.', 'Work alone_helper is a function name.',
])
def test_solo_recognizer_does_not_treat_quoted_text_or_filenames_as_a_directive(text):
    from sqwidix.children import owner_requests_solo

    assert not owner_requests_solo(text)


def test_decision_is_fsynced_before_background_execution(tmp_path, monkeypatch):
    import os

    cfg = make_config(tmp_path)
    synced = []
    observed = []
    original_sync = os.fsync

    def sync(fd):
        try:
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            if path.name == "session.jsonl":
                data = [json.loads(line) for line in path.read_text().splitlines()]
                if data and data[-1].get("kind") == "delegation_decision":
                    synced.append(data[-1]["reason"])
        except (OSError, ValueError):
            pass
        return original_sync(fd)

    def reply(messages):
        if "ролью researcher" in messages[0]["content"]:
            observed.append(bool(synced))
            return act("finish", summary="Child observation")
        n = sum(message["role"] == "assistant" for message in messages)
        return [act("spawn", role="researcher", goal="Read the fixture", background=True),
                act("wait_children"), act("finish", summary="Receipt collected")][n]

    monkeypatch.setattr(os, "fsync", sync)
    deps, _ = make_deps(FakeModel(reply), FakeBridge())
    run_task(cfg, deps, "Inspect with a background observer", "sync-decision")
    assert observed == [True] and "read_only_check" in synced


@pytest.mark.parametrize("tool", ["write", "edit"])
def test_simple_profile_atomic_writes_keep_intents_without_inventing_versioned_receipts(tmp_path, tool):
    from sqwidix.simple_cycle import SimpleWriteJournal

    cfg = make_config(tmp_path)
    work = Path(cfg.workspace.root)
    work.mkdir()
    target = work / "value.txt"
    target.write_text("before\n")
    update = act("write", path="value.txt", content="after\n") if tool == "write" else act(
        "edit", path="value.txt", search="before", replace="after")
    deps, _ = make_deps(FakeModel([update, act("finish", summary="Updated fixture")]), FakeBridge(),
                        write_journal=SimpleWriteJournal())
    report = run_task(cfg, deps, "Change the fixture", "simple-intent")
    assert report.stop_reason == "finish" and not report.partial
    assert target.read_text() == "after\n"
    saved = rows(cfg, "simple-intent")
    assert [row["status"] for row in saved if row.get("kind") == "tool_intent"] == ["running", "completed"]
    assert not any(row.get("kind") == "tool_write_binding" for row in saved)
    assert not (Path(cfg.session.dir) / "simple-intent/writes.jsonl").exists()


def test_simple_recovery_keeps_an_unconfirmed_write_unknown_even_if_the_file_matches(tmp_path):
    from sqwidix.crash_recovery import recover_interrupted_session
    from sqwidix.simple_cycle import SimpleWriteJournal

    work = tmp_path / "work"
    work.mkdir()
    (work / "value.txt").write_text("after\n")
    session = Session(tmp_path / "sessions", "simple-unknown").create()
    session.record_tool_intent(intent_id="simple-unconfirmed", tool="intent:write", status="running", step=1,
                               attempt_id="simple-attempt", working_revision="unversioned")
    recovered = recover_interrupted_session(session, workspace=work, journal=SimpleWriteJournal())
    assert recovered.had_interrupted_intents
    assert recovered.reconciled_intents == () and recovered.auto_replayed == ()
    assert (work / "value.txt").read_text() == "after\n"
    assert any(marker.get("kind") == "unknown_outcome" for marker in recovered.injected_markers)
