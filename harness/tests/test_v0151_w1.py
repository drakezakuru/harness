"""Integration tests for Sqwidix v0.1.5.1 W1 runtime wiring."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

import pytest

from sqwidix.children import ChildManager
from sqwidix.cli_extras import _add_cycle_profile_option
from sqwidix.config import Limits
from sqwidix.runtime_context import RuntimeContext
from sqwidix.secret_manager import SecretManager
from sqwidix.swarm_runtime import MemberState
from sqwidix.worktree_gate import GateStepResult


def test_runtime_context_scrubs_secrets_and_permissions(tmp_path: Path) -> None:
    fake_secret = "sk-" + "live-" + "TESTONLY9876543210"
    mgr = SecretManager()
    mgr.register("API_KEY", fake_secret)

    rt = RuntimeContext(state_dir=tmp_path, secret_manager=mgr, work_profile_id="persistent")
    assert rt.work_profile.id == "persistent"
    assert rt.work_profile.background_reviewer is True

    # Event, summary, exception scrubbing
    ev = rt.scrub_event({"msg": f"leaked {fake_secret}"})
    assert fake_secret not in str(ev)

    err_text = rt.scrub_exc(RuntimeError(f"boom {fake_secret}"))
    assert fake_secret not in err_text

    # Delivery ledger 0600 + ACK + recovered
    rt.record_delivery(delivery_id="d1", payload_digest="abc", source=f"src {fake_secret}")
    assert rt.delivery_ledger is not None
    assert stat.S_IMODE(os.stat(rt.delivery_ledger.path).st_mode) == 0o600
    before_unknown = rt.delivery_ledger.path.read_bytes()
    with pytest.raises(ValueError):
        rt.ack_delivery("unknown-delivery")
    assert rt.delivery_ledger.path.read_bytes() == before_unknown
    rt.ack_delivery("d1", recovered=True)

    # Metadata-only trace capture 0600 without prompt/secret
    span = rt.capture_trace({
        "event": "finish",
        "step": 3,
        "stop_reason": "finish",
        "prompt": f"hidden {fake_secret}",
    })
    assert span is not None
    assert fake_secret not in str(span)
    assert rt.trace_capture is not None
    assert stat.S_IMODE(os.stat(rt.trace_capture.path).st_mode) == 0o600

    # Swarm view.json 0600
    view, alert = rt.update_swarm_view(
        headline="Testing W1",
        members=[MemberState(name="w1", role="worker", state="working")],
    )
    assert view["headline"] == "Testing W1"
    assert alert is None
    assert rt.swarm.view_path is not None
    assert stat.S_IMODE(os.stat(rt.swarm.view_path).st_mode) == 0o600


def test_runtime_context_swarm_and_gates(tmp_path: Path) -> None:
    rt = RuntimeContext(state_dir=tmp_path, task_deadline_ts=1_000_000.0, standalone=True)

    # TODO merge keeps open items
    merged = rt.merge_todo_items(
        [{"content": "keep me", "status": "pending"}, {"content": "done me", "status": "in_progress"}],
        [{"content": "done me", "status": "completed"}],
    )
    contents = {item["content"]: item["status"] for item in merged}
    assert contents["keep me"] == "pending"
    assert contents["done me"] == "completed"

    # Promise guard
    verdict = rt.check_promise_stall(
        "Next I will run the tests and check the output.",
        had_tool_call_in_turn=True,
        emitted_next_action=False,
    )
    assert verdict.promised_without_action is True

    # Temporal remaining time (A20)
    rem = rt.subagent_remaining_time_s(now_ts=999_900.0, reserve_s=10.0)
    assert rem == 90.0

    # Idempotent spawn + cancel tree
    cid1, created1 = rt.register_spawn(parent_id="root", spawn_key="k1", child_id="c1")
    cid2, created2 = rt.register_spawn(parent_id="root", spawn_key="k1", child_id="c2")
    assert created1 is True and created2 is False and cid1 == cid2 == "c1"
    rt.register_spawn(parent_id="c1", spawn_key="k2", child_id="c1_sub")
    cancelled = rt.cancel_spawn_tree("c1")
    assert "c1" in cancelled and "c1_sub" in cancelled

    # Finish marker without live process
    reap_info = rt.record_finish_and_reap(worker_id="w1", exit_code=0)
    assert Path(reap_info["marker"]).exists()

    # Unchanged skip cache
    skip1, _ = rt.should_skip_unchanged("pytest", {"a": "1"})
    skip2, _ = rt.should_skip_unchanged("pytest", {"a": "1"})
    assert skip1 is False and skip2 is True

    # Failure dedup
    rec1, is_new1 = rt.ingest_failure("ValueError", "line 1\nline 2")
    rec2, is_new2 = rt.ingest_failure("ValueError", "line 1\nline 2")
    assert is_new1 is True and is_new2 is False and rec2.count == 2

    # Zone merge gates: fail-closed owned_paths + protected confirmation
    ok_empty, reason_empty = rt.check_zone_merge_safety(diff_text="+x=1", zones_owned=[[]])
    assert ok_empty is False and reason_empty is not None
    ok_prot, _ = rt.check_zone_merge_safety(diff_text="+x=1", touches_protected=True, protected_confirmed=False)
    assert ok_prot is False
    ok_ok, _ = rt.check_zone_merge_safety(diff_text="+x=1", touches_protected=True, protected_confirmed=True)
    assert ok_ok is True

    # Midflight steer + worktree gate + plugin fallback standalone + manifest lock
    rt.enqueue_steering("w1", "focus on tests")
    notes = rt.drain_steering("w1")
    assert len(notes) == 1 and notes[0].instruction == "focus on tests"

    ok_gate, _ = rt.evaluate_worker_gate([GateStepResult("lint", ("ruff",), 0)])
    assert ok_gate is True

    report = rt.load_plugins({"broken": lambda: (_ for _ in ()).throw(RuntimeError("init fail"))})
    assert report.standalone is True and report.loaded == ()

    manifest_path = tmp_path / "manifest.json"
    data = rt.update_manifest(manifest_path, lambda d: {**d, "ok": True})
    assert data["ok"] is True


def test_cli_extras_exposes_work_profile_and_standalone() -> None:
    parser = argparse.ArgumentParser()
    _add_cycle_profile_option(parser)
    ns = parser.parse_args(["--work-profile", "persistent", "--standalone"])
    assert ns.work_profile == "persistent"
    assert ns.standalone is True


def test_child_manager_cancel_cascades_spawn_tree(tmp_path: Path) -> None:
    children = ChildManager(
        runner=lambda *a, **kw: None,  # type: ignore[arg-type]
        limits=Limits(),
        depth=0,
        parent_rights=frozenset({"read"}),
        recipe_dir=tmp_path / "recipes",
    )
    rt = children._get_runtime()
    rt.register_spawn(parent_id="root", spawn_key="p", child_id="parent_c")
    rt.register_spawn(parent_id="parent_c", spawn_key="c", child_id="child_c")
    children.cancel_child("parent_c")
    assert "parent_c" in children._cancelled_ids
    assert "child_c" in children._cancelled_ids
