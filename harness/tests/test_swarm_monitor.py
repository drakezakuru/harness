from __future__ import annotations

import json
from pathlib import Path

from sqwidix.swarm_monitor import (
    BoardPost,
    ChurnTracker,
    MemberState,
    SwarmMonitor,
    SwarmNarrator,
)


def test_swarm_monitor_detects_worker_stuck_and_unanswered_mention() -> None:
    monitor = SwarmMonitor(stuck_threshold_s=60.0, backoff_ticks=2, max_alerts_per_stall=2)

    # 1. Зависший working-воркер
    members = [
        MemberState(name="coordinator", role="coordinator", state="waiting", last_read_seq=1),
        MemberState(name="worker-1", role="worker", state="working", last_activity_ts=100.0),
    ]
    alert = monitor.evaluate(members, [BoardPost.from_raw(1, "coordinator", "go")], now_ts=200.0)
    assert alert is not None
    assert alert.kind == "worker_stuck"
    assert alert.action == "restart"
    assert alert.target == "worker-1"

    # 2. Неотвеченный @mention: сначала nudge, затем escalate
    m2 = [
        MemberState(name="coordinator", role="coordinator", state="waiting", last_read_seq=2, last_post_seq=2),
        MemberState(name="verifier", role="worker", state="waiting", last_post_seq=0, last_nudged_seq=0),
    ]
    posts = [BoardPost.from_raw(2, "coordinator", "@verifier проверь патч")]
    a1 = monitor.evaluate(m2, posts, now_ts=210.0)
    assert a1 is not None and a1.action == "nudge" and a1.target == "verifier"

    m2[1].last_nudged_seq = 2
    a2 = monitor.evaluate(m2, posts, now_ts=220.0)
    assert a2 is not None and a2.action == "escalate" and a2.target == "coordinator"

    # Anti-spam backoff: следующий тик без изменений глушится
    assert monitor.evaluate(m2, posts, now_ts=230.0) is None


def test_swarm_narrator_writes_atomic_view_json(tmp_path: Path) -> None:
    members = [
        MemberState(name="coordinator", role="coordinator", state="waiting"),
        MemberState(name="worker-a", role="worker", state="working"),
    ]
    posts = [BoardPost.from_raw(5, "coordinator", "working on Wave 1")]
    view = SwarmNarrator.build_view(
        headline="Wave 1 implementation",
        members=members,
        posts=posts,
        phase_label="Core",
        phase_index=1,
        phase_total=3,
        now_ts=1700000000.0,
    )
    out_file = SwarmNarrator.write_view_atomic(tmp_path / "view.json", view)
    parsed = json.loads(out_file.read_text(encoding="utf-8"))
    assert parsed["version"] == 1
    assert parsed["as_of_seq"] == 5
    assert "worker-a" in parsed["running_summary"]
    assert parsed["now"]["worker-a"] == "working"


def test_churn_tracker_alerts_cooldown_and_window() -> None:
    tracker = ChurnTracker(threshold=3, window_s=60.0, cooldown_edits=2)

    # Below threshold: no alert
    assert tracker.record_edit("./src/map.py", worker="w1", step=1, now_ts=100.0) is None
    assert tracker.record_edit("src/map.py", worker="w2", step=2, now_ts=110.0) is None

    # Hits threshold (3): alert emitted with normalized path and unique workers
    alert = tracker.record_edit("src\\map.py", worker="w1", step=3, now_ts=120.0)
    assert alert is not None
    assert alert.kind == "file_churn"
    assert alert.path == "src/map.py"
    assert alert.count == 3
    assert alert.threshold == 3
    assert alert.workers == ("w1", "w2")
    assert alert.action == "pause_and_review"

    # Cooldown suppresses immediate 4th edit; 5th edit triggers again
    assert tracker.record_edit("src/map.py", worker="w3", step=4, now_ts=125.0) is None
    alert2 = tracker.record_edit("src/map.py", worker="w3", step=5, now_ts=130.0)
    assert alert2 is not None and alert2.count == 5

    # hot_paths shows src/map.py; after window expiry it drops out
    hot = tracker.hot_paths(now_ts=135.0)
    assert len(hot) == 1 and hot[0]["path"] == "src/map.py" and hot[0]["count"] == 5
    assert tracker.hot_paths(now_ts=250.0) == []

    # Negative: empty path is ignored, invalid config raises ValueError
    assert tracker.record_edit("   ", worker="w1", now_ts=260.0) is None
    for kwargs in ({"threshold": 1}, {"window_s": 0}, {"cooldown_edits": 0}):
        try:
            ChurnTracker(**kwargs)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for {kwargs}")
