"""Offline first-stage acceptance: ordinary children, selection, lifecycle and JSONL."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from conftest import FakeBridge, FakeModel, act, make_deps
from harness.loop import run_task, resume_task
from harness.observability import agent_events, agent_summaries
from harness.session import Session


def records(cfg):
    return [json.loads(line) for line in
            (Path(cfg.session.dir) / "s1" / "session.jsonl").read_text().splitlines()]


def test_two_children_have_identity_parent_role_and_selected_actions(cfg):
    def script(messages):
        if "ролью lead" not in messages[0]["content"]:
            if len(messages) == 2:
                return act("web_fetch", url="https://example.test")
            return act("finish", summary="child result")
        count = sum(m["role"] == "assistant" for m in messages)
        return [act("spawn", role="researcher", goal="first"),
                act("spawn", role="coder", goal="second"), act("wait_children"),
                act("finish", summary="parent result")][count]

    from conftest import FakeWeb
    deps, _ = make_deps(FakeModel(script), FakeBridge(), web=FakeWeb())
    report = run_task(cfg, deps, "parent goal", "s1")
    assert report.exit_code == 0
    log = records(cfg)
    views = {v["agent"]: v for v in agent_summaries(log)}
    assert set(views) == {"root", "root.1", "root.2"}
    assert (views["root"]["role"], views["root"]["parent"], views["root"]["depth"]) == ("lead", None, 0)
    for number, role, goal in [(1, "researcher", "first"), (2, "coder", "second")]:
        child = views[f"root.{number}"]
        assert (child["parent"], child["role"], child["goal"], child["depth"]) == ("root", role, goal, 1)
        assert (child["phase"], child["stop_reason"], child["partial"], child["steps"]) == ("reported", "finish", False, 2)
        selected = agent_events(log, child["agent"])
        assert selected and all(e["agent"] == child["agent"] for e in selected)
        assert any(e.get("action") == "web_fetch" for e in selected)
    assert agent_events(log, "missing") == []


def test_queued_child_not_claimed_as_started(cfg):
    deps, _ = make_deps(FakeModel([act("spawn", role="coder", goal="queued"), act("finish", summary="done")]))
    run_task(cfg, deps, "t", "s1")
    assert [v["agent"] for v in agent_summaries(records(cfg))] == ["root"]


def test_partial_child_retains_model_error(cfg):
    from harness.model import ModelError

    def script(messages):
        if "ролью lead" not in messages[0]["content"]:
            return ModelError("synthetic failure")
        count = sum(m["role"] == "assistant" for m in messages)
        return [act("spawn", role="coder", goal="work"), act("wait_children"),
                act("finish", summary="done")][count]

    deps, _ = make_deps(FakeModel(script))
    run_task(cfg, deps, "t", "s1")
    child = agent_summaries(records(cfg))[1]
    assert (child["phase"], child["partial"], child["stop_reason"]) == ("reported", True, "model_error")


def test_metadata_uses_existing_redaction(cfg):
    secret = "sk-" + "x" * 40  # synthetic, never a real credential
    deps, _ = make_deps(FakeModel([act("finish", summary="done")]))
    run_task(cfg, deps, f"task {secret}", "s1")
    root = agent_summaries(records(cfg))[0]
    from harness.safety import redact
    assert secret not in root["goal"] and root["goal"] == redact(f"task {secret}")


def test_legacy_and_detached_projection_and_exact_selection():
    log = [{"agent": "root.1", "step": 2, "action": "read", "nested": {"x": [1]}},
           {"agent": "root.10", "step": 5}, {"kind": "start", "task": "old"}]
    view = agent_summaries(iter(log))[0]
    assert view["phase"] == "unknown" and view["role"] is None and view["parent"] is None
    selected = agent_events(iter(log), "root.1")
    assert len(selected) == 1
    selected[0]["nested"]["x"].append(2)
    assert log[0]["nested"]["x"] == [1]
    assert agent_summaries([]) == []


def test_resume_clears_stale_report_without_live_status_claim():
    log = [{"kind": "report", "agent": "root", "partial": True, "stop_reason": "crash", "steps": 7},
           {"kind": "agent_started", "agent": "root", "role": "lead", "goal": "again", "depth": 0, "parent": None}]
    view = agent_summaries(log)[0]
    assert view["phase"] == "started" and view["stop_reason"] is None and view["partial"] is None
    assert view["steps"] == 7


def test_actual_resume_preserves_root_identity(cfg):
    from harness.model import ModelError
    deps, _ = make_deps(FakeModel([ModelError("offline failure")]))
    run_task(cfg, deps, "original", "s1")
    deps, _ = make_deps(FakeModel([act("finish", summary="resumed")]))
    assert resume_task(cfg, deps, "s1").exit_code == 0
    log = records(cfg)
    assert len([e for e in log if e.get("kind") == "agent_started"]) == 2
    views = agent_summaries(log)
    assert len(views) == 1 and views[0]["goal"] == "original" and views[0]["stop_reason"] == "finish"


def test_parallel_session_writes_are_complete_jsonl(tmp_path):
    session = Session(tmp_path, "parallel").create()

    def writer(number):
        for step in range(20):
            entry = {"agent": f"root.{number}", "step": step, "content": "строка\n" * 2000}
            session.append_step(entry)
            session.append_transcript(entry)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(writer, range(8)))
    for name in ["session.jsonl", "transcript.jsonl"]:
        log = [json.loads(line) for line in (session.dir / name).read_text().splitlines()]
        assert len(log) == 160
        assert {(e["agent"], e["step"]) for e in log} == {(f"root.{n}", step) for n in range(8) for step in range(20)}
        assert all(e["content"] == "строка\n" * 2000 for e in log)
