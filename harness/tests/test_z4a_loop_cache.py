"""Comprehensive tests for Wave 2 Zone Z4A-LOOP-CACHE (`0.1.4.1`).

Covers all 6 items:
- H08-S03-01: Polling-window observation micro-compaction (A20: steps only, no token budgets)
- H08-S03-02: ClosedWindow superseded `read` collapsing strictly inside the polling window
- H08-S06-06: PromptPrefixPin legitimate transitions vs undeclared drift + no disk rebuild in tool loop
- H08-S06-12 + H08-S10-08: Unified RepeatGuard (unordered parallel rounds, shown/returned hashes,
  display-only field stripping, exact rounds, periods 1..10, mutating churn 4/16, note_tree_moved reset)
- H08-S06-10: Autonomous goal no_progress_circuit_breaker (ignoring no-op edits, empty responses,
  increasing backoff in seconds/steps, clean stop)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.compaction import (
    CLEARED_OBSERVATION_MARKER,
    CLOSED_WINDOW_MARKER,
    ClosedWindow,
    is_polling_step,
    micro_compact_observations,
)
from sqwidix.goal import (
    PAUSE_NO_PROGRESS,
    GoalSpec,
    no_progress_circuit_breaker,
    parse_checks,
)
from sqwidix.loop import _build, run_task
from sqwidix.model import ModelReply
from sqwidix.prompt_prefix_pin import (
    REASON_CHANGE_GOAL,
    REASON_CHANGE_MODE,
    REASON_CHANGE_MODEL,
    REASON_RESET_COMPACTION,
    PromptPrefixPin,
    PromptRebuildForbiddenError,
)
from sqwidix.repeat_guard import (
    RepeatGuard,
    ToolCallObservation,
    canonical_call_signature,
    strip_display_fields,
)
from sqwidix.session import Session


def _session_rows(cfg: Any, session_id: str, kind: str | None = None) -> list[dict[str, Any]]:
    path = Path(cfg.session.dir) / session_id / "session.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if kind is None:
        return rows
    return [row for row in rows if row.get("kind") == kind]


def _checkpoint_messages(cfg: Any, session_id: str) -> list[dict[str, str]]:
    cp = json.loads((Path(cfg.session.dir) / session_id / "checkpoint.json").read_text(encoding="utf-8"))
    return cp["messages"]


# =============================================================================
# 1. H08-S03-01: Polling-window observation micro-compaction
# =============================================================================


def test_is_polling_step_respects_interval_and_last_polled() -> None:
    assert is_polling_step(1, polling_interval_steps=1) is True
    assert is_polling_step(0, polling_interval_steps=4) is False
    assert is_polling_step(1, polling_interval_steps=4) is False
    assert is_polling_step(3, polling_interval_steps=4) is False
    assert is_polling_step(4, polling_interval_steps=4) is True
    assert is_polling_step(5, polling_interval_steps=4, last_polled_step=4) is False
    assert is_polling_step(7, polling_interval_steps=4, last_polled_step=4) is False
    assert is_polling_step(8, polling_interval_steps=4, last_polled_step=4) is True


def test_micro_compact_batches_only_on_polling_steps() -> None:
    base_messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Задача: test"},
        {"role": "assistant", "content": act("read", path="a.txt")},
        {"role": "user", "content": "A" * 400},
        {"role": "assistant", "content": act("read", path="b.txt")},
        {"role": "user", "content": "B" * 400},
        {"role": "assistant", "content": act("read", path="c.txt")},
        {"role": "user", "content": "C" * 400},
        {"role": "assistant", "content": act("read", path="d.txt")},
        {"role": "user", "content": "D" * 400},
    ]

    # Non-polling steps 1, 2, 3 MUST leave messages completely untouched.
    for step in (1, 2, 3):
        res = micro_compact_observations(
            base_messages,
            step=step,
            polling_interval_steps=4,
            keep_groups=2,
            max_chars=500,
        )
        assert res.polled is False
        assert res.elided_count == 0
        assert res.closed_window_count == 0
        assert res.messages == base_messages

    # Polling step 4 elides old observations in a single batch.
    polled = micro_compact_observations(
        base_messages,
        step=4,
        polling_interval_steps=4,
        keep_groups=2,
        max_chars=500,
    )
    assert polled.polled is True
    assert polled.elided_count == 2
    assert polled.chars_after < polled.chars_before
    assert polled.messages[0] == base_messages[0]
    assert polled.messages[3]["content"].startswith(CLEARED_OBSERVATION_MARKER)
    assert polled.messages[5]["content"].startswith(CLEARED_OBSERVATION_MARKER)
    assert polled.messages[7]["content"] == "C" * 400
    assert polled.messages[9]["content"] == "D" * 400


def test_loop_polling_interval_preserves_prefix_on_non_polling_turns(tmp_path: Path) -> None:
    cfg = make_config(
        tmp_path,
        context={"max_chars": 900, "keep_groups": 1, "compaction": "mechanical"},
        limits={"steps": 12, "repeated_actions": 10, "no_progress_steps": 20},
    )
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for i in range(5):
        (ws / f"f{i}.txt").write_text(f"FILE_{i}_" + ("x" * 350), encoding="utf-8")

    observed_calls: list[list[dict[str, str]]] = []
    idx = {"n": 0}

    def script(messages: list[dict[str, str]]) -> str:
        observed_calls.append([dict(m) for m in messages])
        if idx["n"] < 5:
            p = f"f{idx['n']}.txt"
            idx["n"] += 1
            return act("read", path=p)
        return act("finish", summary="done")

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), compaction_polling_steps=4)
    report = run_task(cfg, deps, "read files", "s-poll")
    assert report.stop_reason == "finish"

    # Steps 1, 2, 3 (calls 1, 2, 3) are non-polling: earlier observations must NOT be cleared yet.
    for call_idx in (1, 2, 3):
        joined = "\n".join(m["content"] for m in observed_calls[call_idx])
        assert CLEARED_OBSERVATION_MARKER not in joined

    # Step 4 (call 4) IS a polling step: old observations are elided in one batch.
    joined_4 = "\n".join(m["content"] for m in observed_calls[4])
    assert CLEARED_OBSERVATION_MARKER in joined_4


# =============================================================================
# 2. H08-S03-02: ClosedWindow strictly inside polling window
# =============================================================================


def test_closed_window_never_runs_outside_polling_window() -> None:
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Задача: read twice"},
        {"role": "assistant", "content": act("read", path="app.py")},
        {"role": "user", "content": "v1 content of app.py"},
        {"role": "assistant", "content": act("read", path="./app.py")},
        {"role": "user", "content": "v2 content of app.py"},
    ]

    # Direct ClosedWindow call with in_polling_window=False MUST be a strict no-op.
    unchanged, count = ClosedWindow.collapse(msgs, in_polling_window=False)
    assert count == 0
    assert unchanged == msgs

    # Via micro_compact_observations on a non-polling step: MUST NOT run ClosedWindow.
    non_poll = micro_compact_observations(msgs, step=2, polling_interval_steps=4, max_chars=999_999)
    assert non_poll.polled is False
    assert non_poll.closed_window_count == 0
    assert non_poll.messages[3]["content"] == "v1 content of app.py"

    # On polling step 4: ClosedWindow collapses earlier read of app.py, keeps newer read intact.
    poll = micro_compact_observations(msgs, step=4, polling_interval_steps=4, max_chars=999_999)
    assert poll.polled is True
    assert poll.closed_window_count == 1
    assert poll.messages[3]["content"].startswith(CLOSED_WINDOW_MARKER)
    assert "app.py" in poll.messages[3]["content"]
    assert poll.messages[5]["content"] == "v2 content of app.py"


def test_closed_window_ignores_failed_newer_read() -> None:
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Задача: read"},
        {"role": "assistant", "content": act("read", path="app.py")},
        {"role": "user", "content": "good content"},
        {"role": "assistant", "content": act("read", path="app.py")},
        {"role": "user", "content": "Ошибка инструмента: permission denied"},
    ]
    updated, count = ClosedWindow.collapse(msgs, in_polling_window=True)
    assert count == 0
    assert updated[3]["content"] == "good content"


def test_loop_closed_window_runs_only_on_polling_turn(tmp_path: Path) -> None:
    cfg = make_config(
        tmp_path,
        context={"max_chars": 100_000, "keep_groups": 5, "compaction": "mechanical"},
        limits={"steps": 10, "repeated_actions": 10, "no_progress_steps": 20},
    )
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "same.txt").write_text("alpha-v1", encoding="utf-8")
    (ws / "other.txt").write_text("beta", encoding="utf-8")

    seen_calls: list[list[dict[str, str]]] = []
    actions = [
        act("read", path="same.txt"),
        act("read", path="other.txt"),
        act("read", path="same.txt"),  # step 3 finishes -> non-polling turn
        act("read", path="other.txt"),  # step 4 finishes -> polling turn (interval=4)
        act("finish", summary="ok"),
    ]

    def script(messages: list[dict[str, str]]) -> str:
        seen_calls.append([dict(m) for m in messages])
        return actions[len(seen_calls) - 1]

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), compaction_polling_steps=4)
    report = run_task(cfg, deps, "read same twice", "s-cw")
    assert report.stop_reason == "finish"

    # At call 3 (step=3, non-polling), both reads of same.txt are in history, NOT collapsed yet.
    assert not any(CLOSED_WINDOW_MARKER in m["content"] for m in seen_calls[3])
    # At call 4 (step=4, polling), earlier read of same.txt (and other.txt) IS collapsed.
    assert any(CLOSED_WINDOW_MARKER in m["content"] and "same.txt" in m["content"] for m in seen_calls[4])


# =============================================================================
# 3. H08-S06-06: PromptPrefixPin
# =============================================================================


def test_prompt_prefix_pin_legit_transitions_vs_undeclared_drift() -> None:
    pin = PromptPrefixPin(system_prompt="SYS v1", context_block="CTX v1", model="m1", mode="careful", goal="g1")
    initial_hash = pin.pinned_hash

    assert pin.verify(system_prompt="SYS v1", context_block="CTX v1", step=1).ok is True

    # Undeclared drift on system_prompt: detected AND old pin is preserved (NOT silently accepted).
    drift1 = pin.verify(system_prompt="SYS DRIFTED", context_block="CTX v1", step=2)
    assert drift1.ok is False
    assert drift1.reasons == ("drift:system_prompt",)
    assert drift1.pinned_hash == initial_hash
    assert pin.pinned_hash == initial_hash
    assert pin.drift_count == 1

    # Repeating the same drifted prompt STILL fails verification against the preserved old pin.
    drift2 = pin.verify(system_prompt="SYS DRIFTED", context_block="CTX v1", step=3)
    assert drift2.ok is False
    assert drift2.pinned_hash == initial_hash
    assert pin.drift_count == 2

    # Undeclared drift on context_block:
    drift_ctx = pin.verify(system_prompt="SYS v1", context_block="CTX DRIFTED", step=4)
    assert drift_ctx.ok is False
    assert drift_ctx.reasons == ("drift:context_block",)
    assert pin.pinned_hash == initial_hash

    # Invalid transition reason is rejected.
    with pytest.raises(ValueError, match="undeclared prefix transition"):
        pin.transition("drift:manual", system_prompt="SYS v2", step=5)

    # All 4 legitimate transition reasons update the baseline cleanly.
    for reason, new_sys in (
        (REASON_CHANGE_MODEL, "SYS model2"),
        (REASON_CHANGE_MODE, "SYS mode2"),
        (REASON_CHANGE_GOAL, "SYS goal2"),
        (REASON_RESET_COMPACTION, "SYS compact"),
    ):
        ev = pin.transition(reason, system_prompt=new_sys, step=6)
        assert ev.accepted is True
        assert ev.reason == reason
        assert pin.verify(system_prompt=new_sys, context_block="CTX v1", step=6).ok is True


def test_prompt_prefix_pin_forbids_disk_rebuild_inside_active_tool_loop(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    Path(cfg.workspace.root).mkdir(parents=True, exist_ok=True)
    model = FakeModel([act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge())
    session = Session(Path(cfg.session.dir), "s-pin")
    loop = _build(cfg, deps, session)

    # Outside the active tool loop: allowed.
    rebuilt = loop.rebuild_system_prompt_from_disk()
    assert isinstance(rebuilt, str) and rebuilt

    # Inside the active tool loop: strictly forbidden.
    with loop._prefix_pin.active_tool_loop():
        with pytest.raises(PromptRebuildForbiddenError):
            loop.rebuild_system_prompt_from_disk()

    # After exiting the tool loop: allowed again.
    assert loop.rebuild_system_prompt_from_disk()


def test_loop_logs_undeclared_prefix_drift_and_keeps_old_pin(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 5})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "a.txt").write_text("hello", encoding="utf-8")

    deps, _ = make_deps(FakeModel([]), FakeBridge())
    session = Session(Path(cfg.session.dir), "s-drift")
    loop = _build(cfg, deps, session)
    old_hash = loop._prefix_pin.pinned_hash

    call_n = {"i": 0}

    def script(_messages: list[dict[str, str]]) -> str:
        call_n["i"] += 1
        if call_n["i"] == 1:
            # Inject an undeclared mutation into messages[0] before the next step.
            loop.messages[0]["content"] += "\nUNDECLARED MUTATION"
            return act("read", path="a.txt")
        return act("finish", summary="ok")

    loop.model = FakeModel(script)
    report = loop.run()
    assert report.stop_reason == "finish"
    assert loop._prefix_pin.pinned_hash == old_hash
    assert loop._prefix_pin.drift_count >= 1
    drift_rows = _session_rows(cfg, "s-drift", kind="prefix_drift")
    assert drift_rows and "drift:system_prompt" in drift_rows[0]["reasons"]


# =============================================================================
# 4. H08-S06-12 + H08-S10-08: Unified RepeatGuard
# =============================================================================


def test_repeat_guard_unordered_parallel_rounds_and_description_stripping() -> None:
    cleaned = strip_display_fields({"path": "a.py", "description": "read file", "nested": {"label": "x", "k": 1}})
    assert cleaned == {"path": "a.py", "nested": {"k": 1}}

    sig1 = canonical_call_signature("read", {"path": "a.py", "description": "first"})
    sig2 = canonical_call_signature("read", {"path": "a.py", "description": "second"})
    assert sig1 == sig2

    guard = RepeatGuard(max_identical_rounds=3)
    r1 = [
        ToolCallObservation("read", {"path": "a.py", "description": "d1"}, shown="A", returned="rawA"),
        ToolCallObservation("read", {"path": "b.py", "description": "d2"}, shown="B", returned="rawB"),
    ]
    # Reversed order + different descriptions, same shown & returned -> identical round!
    r2 = [
        ToolCallObservation("read", {"path": "b.py", "description": "d99"}, shown="B", returned="rawB"),
        ToolCallObservation("read", {"path": "a.py", "description": "d88"}, shown="A", returned="rawA"),
    ]
    assert guard.record_round(r1).triggered is False
    assert guard.record_round(r2).triggered is False
    v3 = guard.record_round(r1)
    assert v3.triggered is True
    assert v3.kind == "identical_rounds"
    assert v3.streak == 3


def test_repeat_guard_tracks_both_shown_and_returned_hashes() -> None:
    guard = RepeatGuard(max_identical_rounds=2)
    v1 = guard.record_call("read", {"path": "a.py"}, shown="shown1", returned="raw1")
    # Different shown text -> NOT identical
    v2 = guard.record_call("read", {"path": "a.py"}, shown="shown2", returned="raw1")
    # Different returned text -> NOT identical
    v3 = guard.record_call("read", {"path": "a.py"}, shown="shown2", returned="raw2")
    assert not v1.triggered and not v2.triggered and not v3.triggered
    # Now exact match on both shown and returned -> triggers!
    v4 = guard.record_call("read", {"path": "a.py"}, shown="shown2", returned="raw2")
    assert v4.triggered is True and v4.kind == "identical_rounds"


@pytest.mark.parametrize("period", [1, 2, 3, 5, 10])
def test_repeat_guard_detects_periodic_cycles_1_to_10(period: int) -> None:
    # Set max_identical_rounds high enough so period=1 is also exercised via periodic_cycle.
    guard = RepeatGuard(max_identical_rounds=5, min_cycle_repeats=3, max_cycle_period=10)
    verdicts = []
    for rep in range(3):
        for i in range(period):
            v = guard.record_call("read", {"path": f"p{i}.txt"}, shown=f"s{i}", returned=f"r{i}")
            verdicts.append(v)
    # No trigger before the final step of the 3rd repeat.
    assert all(not v.triggered for v in verdicts[:-1])
    last = verdicts[-1]
    assert last.triggered is True
    assert last.kind == "periodic_cycle"
    assert last.period == period
    assert last.streak == 3


def test_repeat_guard_mutating_churn_window_and_note_tree_moved_reset() -> None:
    guard = RepeatGuard(max_identical_rounds=10, min_cycle_repeats=10, churn_window=16, churn_threshold=4)

    # 3 mutating calls interleaved with reads -> not yet churn.
    for i in range(3):
        assert guard.record_call("edit", {"path": f"f{i}.py"}, shown=f"e{i}", returned=f"r{i}").triggered is False
        assert guard.record_call("read", {"path": f"f{i}.py"}, shown=f"rd{i}", returned=f"rr{i}").triggered is False

    # 4th mutating call within 16-call window -> mutating_churn!
    v = guard.record_call("edit", {"path": "f3.py"}, shown="e3", returned="r3")
    assert v.triggered is True
    assert v.kind == "mutating_churn"
    assert v.tool == "edit"
    assert v.streak == 4

    # Real workspace tree mutation resets streak, history, and churn window.
    guard.note_tree_moved()
    assert guard.identical_streak == 0
    assert guard.history_len == 0
    assert guard.tree_moves == 1
    assert guard.record_call("edit", {"path": "f4.py"}, shown="e4", returned="r4").triggered is False


def test_loop_repeat_guard_resets_only_on_real_tree_mutation(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 15, "repeated_actions": 10, "no_progress_steps": 20})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "a.txt").write_text("alpha", encoding="utf-8")
    (ws / "b.txt").write_text("beta", encoding="utf-8")

    # Period-2 cycle: first read caches in ReadTracker; 3 subsequent identical pairs
    # trigger periodic_cycle (period=2, streak=3) with identical shown+returned hashes!
    model = FakeModel([
        act("read", path="a.txt"),
        act("read", path="b.txt"),
        act("read", path="a.txt"),
        act("read", path="b.txt"),
        act("read", path="a.txt"),
        act("read", path="b.txt"),
        act("read", path="a.txt"),
        act("read", path="b.txt"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "cycle test", "s-rg")
    assert report.stop_reason == "finish"
    rg_rows = _session_rows(cfg, "s-rg", kind="repeat_guard")
    assert any(r["repeat_kind"] == "periodic_cycle" and r["period"] == 2 for r in rg_rows)


# =============================================================================
# 5. H08-S06-10: no_progress_circuit_breaker (goal.py + autonomous goal loop)
# =============================================================================


def test_no_progress_circuit_breaker_backoff_noop_and_reset() -> None:
    cb = no_progress_circuit_breaker(
        max_no_progress_turns=4,
        max_empty_responses=3,
        base_backoff_s=0.5,
        max_backoff_s=10.0,
        backoff_factor=2.0,
        base_backoff_steps=1,
    )

    d1 = cb.record_turn(committed_file_change=False)
    assert not d1.tripped and d1.streak == 1 and d1.backoff_seconds == 0.5 and d1.backoff_steps == 1

    # No-op edit is ignored as progress (streak still increases, backoff doubles!).
    d2 = cb.record_turn(committed_file_change=True, noop_edit=True)
    assert not d2.tripped and d2.streak == 2 and d2.backoff_seconds == 1.0 and d2.backoff_steps == 2

    # Real committed_file_change resets streak and backoff!
    d_ok = cb.record_turn(committed_file_change=True, noop_edit=False)
    assert not d_ok.tripped and d_ok.streak == 0 and d_ok.backoff_seconds == 0.0

    # Consecutive no-progress turns ramp up and cleanly trip on turn 4.
    backoffs = []
    for _ in range(4):
        d = cb.record_turn(committed_file_change=False)
        backoffs.append(d.backoff_seconds)
    assert backoffs == [0.5, 1.0, 2.0, 4.0]
    assert cb.tripped is True
    assert cb.last_decision is not None
    assert cb.last_decision.reason == "no_progress_circuit_breaker"


def test_no_progress_circuit_breaker_empty_responses() -> None:
    cb = no_progress_circuit_breaker(max_no_progress_turns=10, max_empty_responses=3, base_backoff_s=0.25)
    d1 = cb.record_turn(empty_response=True)
    d2 = cb.record_turn(empty_response=True)
    d3 = cb.record_turn(empty_response=True)
    assert not d1.tripped and d1.backoff_seconds == 0.25
    assert not d2.tripped and d2.backoff_seconds == 0.5
    assert d3.tripped is True and d3.reason == "empty_response_circuit_breaker" and d3.empty_streak == 3


def test_goal_loop_circuit_breaker_stops_on_noop_edits_with_increasing_backoff(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, limits={"steps": 15, "repeated_actions": 10, "no_progress_steps": 20})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "target.txt").write_text("same-content", encoding="utf-8")

    # Every turn writes the EXACT same bytes -> noop_edit=True, committed_file_change=False!
    model = FakeModel([act("write", path="target.txt", content="same-content")] * 10)
    goal = GoalSpec("update target", parse_checks(["contains:updated"]))
    cb = no_progress_circuit_breaker(max_no_progress_turns=3, base_backoff_s=0.5, backoff_factor=2.0)
    sleeps: list[float] = []

    deps, _ = make_deps(model, FakeBridge(), goal=goal, goal_circuit_breaker=cb, sleep=sleeps.append)
    report = run_task(cfg, deps, "update target", "s-goal-cb")

    assert report.stop_reason == "no_progress"
    assert report.partial is True
    assert report.pause_reason == PAUSE_NO_PROGRESS
    assert report.steps == 3  # stopped cleanly after 3 no-op turns instead of burning all 10 steps
    assert sleeps == [0.5, 1.0]  # increasing backoff between turns 1->2 and 2->3
    cb_rows = _session_rows(cfg, "s-goal-cb", kind="goal.circuit_breaker")
    assert cb_rows and cb_rows[0]["reason"] == "no_progress_circuit_breaker"


def test_goal_loop_circuit_breaker_stops_on_empty_model_responses(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, model={"empty_retries": 2}, limits={"steps": 10})
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)

    empty_replies = [ModelReply(text="", finish_reason="stop", input_tokens=10, output_tokens=0, usage_known=True)] * 6
    model = FakeModel(empty_replies)
    goal = GoalSpec("finish goal", parse_checks(["contains:ok"]))
    cb = no_progress_circuit_breaker(max_no_progress_turns=10, max_empty_responses=3, base_backoff_s=0.25)
    sleeps: list[float] = []

    deps, _ = make_deps(model, FakeBridge(), goal=goal, goal_circuit_breaker=cb, sleep=sleeps.append)
    report = run_task(cfg, deps, "finish goal", "s-goal-empty")

    assert report.stop_reason == "no_progress"
    assert report.partial is True
    assert report.pause_reason == PAUSE_NO_PROGRESS
    assert sleeps == [0.25, 0.5]
    cb_rows = _session_rows(cfg, "s-goal-empty", kind="goal.circuit_breaker")
    assert cb_rows and cb_rows[0]["reason"] == "empty_response_circuit_breaker"
