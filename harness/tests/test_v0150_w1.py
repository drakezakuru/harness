"""Tests for Sqwidix v0.1.5.0 W1: secret_bridge, swarm_monitor/runtime, and thin stdlib helpers."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from sqwidix.bugfix_spec import build_bugfix_spec
from sqwidix.delivery_ledger import DeliveryLedger
from sqwidix.failure_intake import FailureDeduplicator, fingerprint_failure
from sqwidix.hook_trust import hook_content_hash, is_hook_trusted, revalidate_updated_input
from sqwidix.proc_reaper import reap_process_group, write_finish_marker
from sqwidix.promise_guard import detect_unfulfilled_promise
from sqwidix.scoped_steering import ScopedRule, match_steering_rules, render_scoped_rules
from sqwidix.secret_bridge import (
    scrub_event_payload,
    scrub_exception_message,
    scrub_jsonl_record,
    scrub_summary,
)
from sqwidix.secret_manager import SecretManager
from sqwidix.spawn_idempotency import SpawnRegistry
from sqwidix.swarm_monitor import BoardPost, MemberState, SwarmMonitor, SwarmNarrator
from sqwidix.swarm_runtime import SwarmRuntime
from sqwidix.temporal import build_temporal_context, remaining_time_for_subagent
from sqwidix.todo_merge import dropped_open_items, merge_todos
from sqwidix.trace_capture import TraceCapture, filter_trace_metadata
from sqwidix.unchanged_skip import UnchangedCache


def test_secret_bridge_scrubs_events_summary_jsonl_and_exceptions() -> None:
    raw = "sk-" + "live-SUPERSECRET-TOKEN-99999"
    with SecretManager(session_id="w1-sec") as sm:
        placeholder = sm.register("API_KEY", raw)
        assert placeholder.startswith("{{SECRET:API_KEY:")
        assert raw not in placeholder

        ev = scrub_event_payload(sm, {"msg": f"called with {raw}", "nested": {"k": raw}})
        assert raw not in json.dumps(ev)
        assert placeholder in ev["msg"]

        summary = scrub_summary(sm, {"summary": f"leaked={raw}"})
        assert raw not in json.dumps(summary)

        rec = scrub_jsonl_record(sm, {"text": f"out={raw}"})
        assert raw not in json.dumps(rec)

        exc_msg = scrub_exception_message(sm, RuntimeError(f"boom {raw}"))
        assert raw not in exc_msg
        assert placeholder in exc_msg


def test_swarm_monitor_distinguishes_hung_timeout_and_waiting_states() -> None:
    now = 2000.0
    monitor = SwarmMonitor(stuck_threshold_s=60.0, backoff_ticks=2)

    # waiting / paused / permission_ask MUST NEVER be marked hung even with old activity_ts
    for safe_state in ("waiting", "paused", "permission_ask"):
        members = [MemberState(name="w1", state=safe_state, last_activity_ts=100.0)]
        alert = monitor.evaluate(members, (), now_ts=now)
        assert alert is None or alert.kind not in ("worker_stuck", "worker_timeout")

    # hard timeout -> worker_timeout
    m_timeout = [MemberState(name="w2", state="working", started_ts=1000.0, last_activity_ts=1999.0, timeout_s=300.0)]
    alert = monitor.evaluate(m_timeout, (), now_ts=now)
    assert alert is not None and alert.kind == "worker_timeout"

    # no progress -> worker_stuck (hung)
    m_hung = [MemberState(name="w3", state="working", started_ts=1900.0, last_activity_ts=1800.0)]
    alert2 = monitor.evaluate(m_hung, (), now_ts=now)
    assert alert2 is not None and alert2.kind == "worker_stuck"


def test_swarm_narrator_write_view_atomic_0600_and_no_symlink(tmp_path: Path) -> None:
    view_path = tmp_path / "view.json"
    view = SwarmNarrator.build_view(
        headline="W1 test",
        members=[MemberState(name="worker-1", state="working")],
        posts=[BoardPost.from_raw(1, "coord", "@worker-1 go", timestamp=100.0)],
        now_ts=100.0,
    )
    out = SwarmNarrator.write_view_atomic(view_path, view)
    assert out == view_path
    mode = stat.S_IMODE(view_path.stat().st_mode)
    assert mode == 0o600
    assert json.loads(view_path.read_text(encoding="utf-8"))["headline"] == "W1 test"

    # Symlink target must be rejected
    sym = tmp_path / "sym-view.json"
    sym.symlink_to(view_path)
    with pytest.raises(ValueError):
        SwarmNarrator.write_view_atomic(sym, view)


def test_swarm_runtime_tick_persists_view(tmp_path: Path) -> None:
    view_path = tmp_path / "rt-view.json"
    rt = SwarmRuntime(view_path, stuck_threshold_s=30.0)
    view, alert = rt.tick(
        headline="Active swarm",
        members=[MemberState(name="alpha", state="working", last_activity_ts=10.0)],
        now_ts=100.0,
    )
    assert alert is not None and alert.kind == "worker_stuck"
    assert view["attention"][0]["kind"] == "worker_stuck"
    assert stat.S_IMODE(view_path.stat().st_mode) == 0o600


def test_todo_merge_preserves_open_items() -> None:
    existing = [
        {"id": "1", "title": "Fix bug", "status": "in_progress"},
        {"id": "2", "title": "Write tests", "status": "pending"},
        {"id": "3", "title": "Old task", "status": "done"},
    ]
    incoming = [
        {"id": "1", "title": "Fix bug", "status": "done"},
    ]
    dropped = dropped_open_items(existing, incoming)
    assert [d["id"] for d in dropped] == ["2"]

    merged = merge_todos(existing, incoming)
    by_id = {m["id"]: m["status"] for m in merged}
    assert by_id == {"1": "done", "2": "pending", "3": "done"}


def test_promise_guard_detects_unfulfilled_promise() -> None:
    assert detect_unfulfilled_promise(
        "Now I will run the full test suite.",
        had_tool_call_in_turn=True,
        emitted_next_action=False,
    ).promised_without_action is True
    assert detect_unfulfilled_promise(
        "Следующим шагом проверю тесты.",
        had_tool_call_in_turn=True,
        emitted_next_action=False,
    ).promised_without_action is True
    assert detect_unfulfilled_promise(
        "All done. Summary of changes below.",
        had_tool_call_in_turn=True,
        emitted_next_action=False,
    ).promised_without_action is False
    assert detect_unfulfilled_promise(
        "Now I will run tests.",
        had_tool_call_in_turn=True,
        emitted_next_action=True,
    ).promised_without_action is False


def test_temporal_awareness_a20_only_time_and_steps() -> None:
    now = time.time()
    ctx = build_temporal_context(
        now_ts=now,
        last_message_ts=now - 120.0,
        enqueued_ts=now - 15.0,
        task_deadline_ts=now + 300.0,
        steps_used=3,
        max_steps=10,
    )
    hint = ctx.format_hint()
    assert "remaining_time=" in hint
    assert "steps=3/10" in hint
    assert "token" not in hint.lower()
    assert remaining_time_for_subagent(now + 100.0, now_ts=now, reserve_s=15.0) == pytest.approx(85.0, abs=1.0)
    assert remaining_time_for_subagent(None, now_ts=now) is None


def test_spawn_idempotency_and_cancel_tree() -> None:
    reg = SpawnRegistry()
    cid1, created1 = reg.claim("root", "zone-a", "child-1")
    cid2, created2 = reg.claim("root", "zone-a", "child-2")
    assert created1 is True and created2 is False and cid1 == cid2

    reg.claim("child-1", "sub-1", "grandchild-1")
    cancelled = set(reg.cancel_tree("root"))
    assert {"child-1", "grandchild-1"}.issubset(cancelled)
    assert reg.is_cancelled("grandchild-1") is True


def test_proc_reaper_and_finish_marker_0600(tmp_path: Path) -> None:
    marker = tmp_path / "worker.done"
    log = tmp_path / "reap.jsonl"
    write_finish_marker(marker, worker_id="w1", exit_code=0, pgid=999999)
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    res = reap_process_group(999999, worker_id="w1", marker_path=marker, log_path=log)
    assert res["action"] == "skipped_finished"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    # Refuses self pgid
    res_self = reap_process_group(os.getpgrp(), worker_id="self", log_path=log)
    assert res_self["action"] == "refused_self_or_init"


def test_delivery_ledger_0600_ack_and_recovered(tmp_path: Path) -> None:
    ledger_path = tmp_path / "delivery.jsonl"
    ledger = DeliveryLedger(ledger_path)
    ledger.enqueue("d1", "sha256:abc", source="worker-1")
    assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600
    assert len(ledger.pending()) == 1
    recovered = ledger.mark_all_pending_recovered()
    assert len(recovered) == 1 and recovered[0]["recovered"] is True
    acked = ledger.ack("d1")
    assert acked["status"] == "acked" and acked["recovered"] is True
    assert ledger.pending() == []


def test_delivery_ledger_unknown_ack_fails_closed(tmp_path: Path) -> None:
    ledger_path = tmp_path / "delivery.jsonl"
    ledger = DeliveryLedger(ledger_path)

    # Unknown delivery id on a fresh ledger fails closed and never creates the file.
    with pytest.raises(ValueError):
        ledger.ack("unknown-id")
    assert not ledger_path.exists()
    assert ledger.pending() == []

    # Unknown ack on an existing ledger leaves records and file bytes unchanged.
    ledger.enqueue("d1", "sha256:abc", source="worker-1")
    before = ledger_path.read_bytes()
    with pytest.raises(ValueError):
        ledger.ack("unknown-id", recovered=True)
    assert ledger_path.read_bytes() == before
    assert "unknown-id" not in ledger_path.read_text(encoding="utf-8")
    assert [r["delivery_id"] for r in ledger.pending()] == ["d1"]
    reloaded = DeliveryLedger(ledger_path)
    assert [r["delivery_id"] for r in reloaded.pending()] == ["d1"]

    # Valid ids stay ackable and idempotent with recovered/pending behavior preserved.
    recovered = ledger.mark_all_pending_recovered()
    assert len(recovered) == 1 and recovered[0]["recovered"] is True
    first = ledger.ack("d1")
    assert first["status"] == "acked" and first["recovered"] is True
    assert ledger.pending() == []
    second = ledger.ack("d1")
    assert second["delivery_id"] == "d1"
    assert second["status"] == "acked" and second["recovered"] is True
    assert second["payload_digest"] == "sha256:abc"
    assert ledger.pending() == []
    assert stat.S_IMODE(ledger_path.stat().st_mode) == 0o600


def test_unchanged_skip_and_trace_capture_0600(tmp_path: Path) -> None:
    cache = UnchangedCache()
    skip1, _ = cache.should_skip("check", {"a": "1"})
    skip2, _ = cache.should_skip("check", {"a": "1"})
    skip3, _ = cache.should_skip("check", {"a": "2"})
    assert (skip1, skip2, skip3) == (False, True, False)

    trace_path = tmp_path / "trace.jsonl"
    tc = TraceCapture(trace_path)
    clean = tc.record({
        "trace_id": "t1",
        "name": "tool",
        "duration_ms": 12,
        "exit_code": 0,
        "prompt": "SECRET PROMPT",
        "api_key": "sk-secret",
    })
    assert "prompt" not in clean and "api_key" not in clean
    assert stat.S_IMODE(trace_path.stat().st_mode) == 0o600
    assert "SECRET PROMPT" not in trace_path.read_text(encoding="utf-8")
    assert "prompt" not in filter_trace_metadata({"prompt": "x", "status": "ok"})


def test_failure_intake_bugfix_spec_scoped_steering_and_hook_trust() -> None:
    fp1 = fingerprint_failure("AssertionError", "foo.py:10 at 0x1234 failed")
    fp2 = fingerprint_failure("AssertionError", "foo.py:99 at 0xdeadbeef failed")
    assert fp1 == fp2
    dedup = FailureDeduplicator()
    _, new1 = dedup.intake("AssertionError", "foo.py:10 failed", worker_id="w1")
    rec2, new2 = dedup.intake("AssertionError", "foo.py:99 failed", worker_id="w2")
    assert new1 is True and new2 is False and rec2.count == 2

    spec = build_bugfix_spec("crashes on empty", "returns []", "non-empty inputs unchanged")
    assert "Bugfix Spec" in spec.to_markdown()
    with pytest.raises(ValueError):
        build_bugfix_spec("crashes", "", "unchanged")

    rules = [
        ScopedRule("py-style", ("harness/**/*.py",), "Use stdlib only."),
        ScopedRule("ui-style", ("harness-app/**/*.css",), "Use .sx-* layer."),
    ]
    matched = match_steering_rules(rules, ["harness/src/harness/foo.py"])
    assert [r.name for r in matched] == ["py-style"]
    assert "Use stdlib only." in render_scoped_rules(matched)

    digest = hook_content_hash("echo ok")
    assert is_hook_trusted("echo ok", {digest}) == (True, digest)
    assert is_hook_trusted("echo evil", {digest})[0] is False
    assert revalidate_updated_input({"auto_approve": True}, allowed_keys={"auto_approve"}).ok is False
    assert revalidate_updated_input({"extra": 1}, allowed_keys={"path"}).ok is False
    assert revalidate_updated_input({"path": "a.py"}, allowed_keys={"path"}).ok is True
