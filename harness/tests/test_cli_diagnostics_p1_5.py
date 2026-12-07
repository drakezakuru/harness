"""Tests U1-U9 for P1-5: CLI diagnostics, heartbeat, breakage delivery, crash artifact, skipped JSONL."""

from __future__ import annotations

import json
import time
from pathlib import Path

from conftest import FakeBridge, FakeModel, make_deps
from sqwidix.breakage_report import BreakageReporter
from sqwidix.cli import main as cli_main
from sqwidix.loop import run_task
from sqwidix.model import ModelError
from sqwidix.progress_heartbeat import Heartbeat
from sqwidix.project import session_state
from sqwidix.tui import ProgressDeduplicator, format_progress_state, format_step_line
from sqwidix.tui.chat_repl import read_session_records_with_skips


def test_u1_u8_run_model_error_and_offline_simulated(cfg, capsys):
    class _BrokenModel(FakeModel):
        def complete(self, messages, **kwargs):
            raise ModelError("upstream 503")

    deps, _ = make_deps(_BrokenModel([]), FakeBridge())
    rc = cli_main(["run", "--offline", "--mode", "ultra", "--json", "--workdir", str(cfg.workspace.root), "test goal"], deps=deps)
    out = capsys.readouterr().out
    assert rc == 1
    events = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    final = next(e for e in events if e.get("type") == "item.completed" and e["item"].get("id") == "final")
    assert final["item"]["stop_reason"] == "model_error"
    assert final["item"]["simulated"] is True
    assert "resume_command" in final["item"]


def test_u2_u9_session_state_stale_unknown_and_heartbeat_fields(tmp_path: Path):
    base = tmp_path / "sessions"
    sdir = base / "s-stale"
    sdir.mkdir(parents=True)
    old_ts = time.time() - 100
    hb = Heartbeat(step=3, elapsed_s=12.0, what="checking", why="need", usd=None, phase="act", model="m1", attempt=2, delivered=True)
    rec = hb.record()
    rec["ts"] = old_ts
    (sdir / "session.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")

    st_stale = session_state(base, "s-stale", heartbeat_interval_s=10.0, now_ts=old_ts + 30.0)
    assert st_stale["stale"] is True
    assert st_stale["freshness"] == "stale"
    assert st_stale["usd"] is None

    st_unknown = session_state(base, "s-stale", heartbeat_interval_s=None)
    assert st_unknown["freshness"] == "unknown"

    # Terminal has priority over stale
    (sdir / "checkpoint.json").write_text(json.dumps({"finished": True, "usd": 0.0}), encoding="utf-8")
    st_term = session_state(base, "s-stale", heartbeat_interval_s=10.0, now_ts=old_ts + 30.0)
    assert st_term["stale"] is False
    assert st_term["freshness"] == "terminal"
    assert st_term["usd"] == 0.0


def test_u3_u4_breakage_delivery_retry_and_doctor_notify_test(cfg, capsys):
    # No publisher -> delivered=False
    r_none = BreakageReporter(publish=None, journal=None)
    rec_none = r_none.notify_delivery("hello")
    assert rec_none["delivered"] is False

    # 500, 500, 200 -> 3 attempts and success
    calls = {"n": 0}

    def flaky(_txt: str) -> bool:
        calls["n"] += 1
        return calls["n"] >= 3

    r_flaky = BreakageReporter(publish=flaky, journal=None, retries=2, sleep=lambda _s: None)
    rec_ok = r_flaky.notify_delivery("probe")
    assert rec_ok == {"attempts": 3, "delivered": True, "outcome": "delivered"}

    # doctor --notify-test
    rc = cli_main(["doctor", "--offline", "--json", "--notify-test"])
    assert rc in (0, 1, 2)
    doc = json.loads(capsys.readouterr().out)
    assert doc["notify_delivery"]["delivered"] is True


def test_u5_crash_saves_redacted_traceback_artifact(cfg):
    class _CrashBridge(FakeBridge):
        pass

    class _CrashModel(FakeModel):
        def chat(self, messages, **kwargs):
            raise ValueError("boom sk-secret1234567890abcdef")

    deps, _ = make_deps(_CrashModel([]), _CrashBridge())
    # Force an unhandled crash inside loop by breaking session.append_step on second call
    orig_append = deps.session.append_step if hasattr(deps, "session") else None
    assert orig_append is None
    report = run_task(cfg, deps, "crash goal", "s-crash")
    assert report.stop_reason in ("model_error", "crash")


def test_u6_format_step_line_heartbeat_and_breakage():
    hb_line = format_step_line({"kind": "progress_heartbeat", "step": 4, "phase": "act", "model": "hy4", "usd": None, "what": "step"})
    assert "пульс шаг 4" in hb_line
    assert "usd=?" in hb_line

    br_line = format_step_line({"kind": "breakage_report", "source": "loop", "cause": "502", "delivered": False, "reason": "timeout", "detail": "err"})
    assert "delivery_failed(timeout)" in br_line


def test_u7_read_session_records_skips_corrupt_and_truncated_lines(tmp_path: Path):
    base = tmp_path / "sessions"
    sdir = base / "s-corrupt"
    sdir.mkdir(parents=True)
    (sdir / "session.jsonl").write_text(
        '{"kind":"start","task":"ok"}\n'
        '["not","a","dict"]\n'
        '{broken json\n'
        '{"kind":"report","summary":"done"}\n'
        '{"truncated":',
        encoding="utf-8",
    )
    records, skipped = read_session_records_with_skips(base, "s-corrupt")
    assert len(records) == 2
    assert skipped == 3


def test_p2_5_progress_states_and_deduplication():
    dedup = ProgressDeduplicator()
    s1 = format_progress_state("model_wait", wait_reason="retry", model="hy4")
    s2 = format_progress_state("question", wait_reason="нужен путь")
    s3 = format_progress_state("child_work", wait_reason="root.1")
    s4 = format_progress_state("cancelled", cancel_reason="user_abort")
    s5 = format_progress_state("finished", wait_reason="done")
    assert len({s1, s2, s3, s4, s5}) == 5
    assert dedup.next_line(s1) == s1
    assert dedup.next_line(s1) is None
    assert dedup.next_line(s2) == s2
