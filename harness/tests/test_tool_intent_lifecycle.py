"""Bounded tool-intent lifecycle: definitive pre-mutation failure vs uncertain outcomes."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.crash_recovery import (
    INFLIGHT_INTENT_STATUSES,
    UNKNOWN_OUTCOME_MARKER,
    VALID_TOOL_INTENT_STATUSES as RECOVERY_VALID_TOOL_INTENT_STATUSES,
    find_inflight_intents,
    latest_tool_intents,
    recover_interrupted_session,
)
from sqwidix.actions import Action
from sqwidix.loop import TOOL_INTENT_FAILURE_OUTCOME, _build, run_task
from sqwidix.port import ToolError
from sqwidix.session import (
    VALID_TOOL_INTENT_STATUSES,
    Session,
    read_tool_intents,
)
from sqwidix.session_summary import summarize_session


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "isolated-home"
    home.mkdir()
    tmp = tmp_path / "isolated-tmp"
    tmp.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home / var.lower()))
    monkeypatch.setenv("TMPDIR", str(tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    return home, tmp


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg):
    _isolate(tmp_path, monkeypatch)
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    return ws


def _journal(cfg, sid: str = "s-intent") -> list[dict]:
    path = Path(cfg.session.dir) / sid / "session.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _intents(cfg, sid: str = "s-intent") -> list[dict]:
    return [row for row in _journal(cfg, sid) if row.get("kind") == "tool_intent"]


def _track_path_access(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    accessed: list[Path] = []
    for name in ("read_bytes", "read_text", "open"):
        real = getattr(Path, name)

        def wrapper(path_self, *args, __real=real, **kwargs):
            accessed.append(Path(path_self))
            return __real(path_self, *args, **kwargs)

        monkeypatch.setattr(Path, name, wrapper)
    return accessed


def test_definitive_failed_edit_is_terminal_not_recovered_and_not_in_flight(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    target = ws / "a.txt"
    target.write_text("alpha\n", encoding="utf-8")

    model = FakeModel([
        act("edit", path="a.txt", search="missing-text", replace="x"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"
    assert target.read_text(encoding="utf-8") == "alpha\n"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running", "failed"]
    assert rows[0]["intent_id"] == rows[1]["intent_id"]
    assert rows[1]["tool"] == "intent:edit" and rows[1]["step"] == 1
    assert rows[1]["outcome"] == TOOL_INTENT_FAILURE_OUTCOME == "failed_target_unchanged"

    session = Session(Path(cfg.session.dir), "s-intent")
    assert find_inflight_intents(session.dir) == []
    recovery = recover_interrupted_session(session)
    assert recovery.interrupted_intents == ()
    assert recovery.injected_markers == ()
    assert [row["status"] for row in read_tool_intents(session.dir)] == ["running", "failed"]
    assert [row["status"] for row in _intents(cfg)] == ["running", "failed"]

    summary = json.loads(summarize_session(Path(cfg.session.dir), "s-intent", json_mode=True).text)
    in_flight = summary["state"]["last_in_flight"]
    assert in_flight == {
        "status": "not_recorded", "entries": [], "omitted_count": 0,
        "note": "last recorded entries only; not live",
    }
    assert "intent_id" not in json.dumps(summary)


def test_timeout_intent_stays_in_flight_and_is_recovered_unknown(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path, tools={"timeout_s": 0.05, "max_consecutive_timeouts": 3})
    _workspace(tmp_path, monkeypatch, cfg)

    def slow_mcp(*_args, **_kwargs):
        time.sleep(0.15)
        return "late"

    model = FakeModel([
        act("mcp_call", server="srv", tool="slow", arguments={}),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), mcp_call=slow_mcp, confirm=lambda *_args: True)
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish" and report.tool_timeouts == 1

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running"]
    assert rows[0]["tool"] == "intent:mcp_call" and rows[0]["step"] == 1
    session = Session(Path(cfg.session.dir), "s-intent")
    assert {row["intent_id"] for row in find_inflight_intents(session.dir)} == {rows[0]["intent_id"]}

    recovery = recover_interrupted_session(session)
    assert {row["intent_id"] for row in recovery.interrupted_intents} == {rows[0]["intent_id"]}
    assert len(recovery.injected_markers) == 1
    marker = recovery.injected_markers[0]
    assert marker["kind"] == UNKNOWN_OUTCOME_MARKER and marker["prior_status"] == "running"
    assert [row["status"] for row in _intents(cfg)] == ["running", "interrupted"]
    assert _intents(cfg)[-1]["outcome"] == UNKNOWN_OUTCOME_MARKER


def test_invoked_mcp_error_stays_uncertain_not_failed(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    _workspace(tmp_path, monkeypatch, cfg)

    def failing_mcp(*_args, **_kwargs):
        raise ToolError("mcp failed after invocation")

    model = FakeModel([
        act("mcp_call", server="srv", tool="boom", arguments={}),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), mcp_call=failing_mcp, confirm=lambda *_args: True)
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running"]
    session = Session(Path(cfg.session.dir), "s-intent")
    assert {row["intent_id"] for row in find_inflight_intents(session.dir)} == {rows[0]["intent_id"]}
    recovery = recover_interrupted_session(session)
    assert len(recovery.injected_markers) == 1
    assert recovery.injected_markers[0]["kind"] == UNKNOWN_OUTCOME_MARKER
    assert [row["status"] for row in _intents(cfg)] == ["running", "interrupted"]


def test_post_mutation_observer_error_does_not_blind_success_or_mark_failed(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)

    def observer_raises(_rel: str) -> None:
        raise OSError("observer failed after write")

    model = FakeModel([
        act("write", path="out.txt", content="persisted"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), write_observer=observer_raises)
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"
    assert (ws / "out.txt").read_text(encoding="utf-8") == "persisted"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running"]
    session = Session(Path(cfg.session.dir), "s-intent")
    assert {row["intent_id"] for row in find_inflight_intents(session.dir)} == {rows[0]["intent_id"]}
    recovery = recover_interrupted_session(session)
    assert len(recovery.injected_markers) == 1
    assert recovery.injected_markers[0]["kind"] == UNKNOWN_OUTCOME_MARKER
    assert [row["status"] for row in _intents(cfg)] == ["running", "interrupted"]


def test_successful_write_completed_lifecycle_unchanged(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    model = FakeModel([
        act("write", path="ok.txt", content="hi"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"
    assert (ws / "ok.txt").read_text(encoding="utf-8") == "hi"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running", "completed"]
    assert rows[0]["intent_id"] == rows[1]["intent_id"]
    session = Session(Path(cfg.session.dir), "s-intent")
    assert find_inflight_intents(session.dir) == []
    recovery = recover_interrupted_session(session)
    assert recovery.interrupted_intents == () and recovery.injected_markers == ()
    summary = json.loads(summarize_session(Path(cfg.session.dir), "s-intent", json_mode=True).text)
    assert summary["state"]["last_in_flight"]["status"] == "not_recorded"
    assert summary["state"]["last_in_flight"]["entries"] == []


def test_valid_statuses_reject_invalid_journal_rows_and_redact_failed(tmp_path: Path):
    assert VALID_TOOL_INTENT_STATUSES == frozenset({"pending", "running", "completed", "interrupted", "failed"})
    assert RECOVERY_VALID_TOOL_INTENT_STATUSES == VALID_TOOL_INTENT_STATUSES
    assert INFLIGHT_INTENT_STATUSES == frozenset({"pending", "running", "interrupted"})

    sess = Session(tmp_path / "sessions", "s-validate").create()
    for status in ("failed", "pending", "running", "completed", "interrupted"):
        rec = sess.record_tool_intent(intent_id=f"i-{status}", tool="write", status=status, step=1)
        assert rec["status"] == status
    for bad in ("bogus", "unknown", "error", "", None):
        with pytest.raises(ValueError, match="invalid tool_intent status"):
            sess.record_tool_intent(intent_id="i-bad", tool="write", status=bad, step=1)  # type: ignore[arg-type]

    sess.append_step({"kind": "tool_intent", "intent_id": "i-junk", "tool": "write", "status": "bogus", "step": 2})
    valid_ids = {row["intent_id"] for row in read_tool_intents(sess.dir)}
    assert "i-junk" not in valid_ids and "i-failed" in valid_ids
    assert "i-junk" not in latest_tool_intents(sess.dir)
    inflight_ids = {row["intent_id"] for row in find_inflight_intents(sess.dir)}
    assert inflight_ids == {"i-pending", "i-running", "i-interrupted"}

    secret = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    failed = sess.record_tool_intent(
        intent_id="i-secret",
        tool="write",
        status="failed",
        step=3,
        args_summary={"detail": secret, "authorization": "Bearer " + secret},
        outcome="failed_target_unchanged",
    )
    assert failed["status"] == "failed"
    raw = (sess.dir / "session.jsonl").read_text(encoding="utf-8")
    assert secret not in raw
    assert secret not in json.dumps(failed)
    assert "failed_target_unchanged" in raw


def test_mutation_snapshot_and_digest_fail_closed_outside_workspace(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (ws / "link.txt").symlink_to(outside)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    session = Session(Path(cfg.session.dir), "s-contain").create()
    loop = _build(cfg, deps, session)
    accessed = _track_path_access(monkeypatch)

    bad_actions = [
        Action("write", {"path": str(outside), "content": "x"}),
        Action("write", {"path": "../outside.txt", "content": "x"}),
        Action("write", {"path": ".", "content": "x"}),
        Action("edit", {"path": "link.txt"}),
    ]
    for action in bad_actions:
        assert loop._mutation_target_state(action) is None
        assert loop._workspace_file_digest(action) is None
    assert outside.resolve() not in {p.resolve() for p in accessed}
    inside = loop._mutation_target_state(Action("write", {"path": "inside.txt", "content": "x"}))
    assert inside == ("missing",)


def test_edit_through_symlink_escape_stays_uncertain(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret-outside\n", encoding="utf-8")
    (ws / "escape.txt").symlink_to(outside)
    accessed = _track_path_access(monkeypatch)

    model = FakeModel([
        act("edit", path="escape.txt", search="secret-outside", replace="x"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), confirm=lambda *_args: True)
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"
    assert outside.resolve() not in {p.resolve() for p in accessed}
    assert outside.read_text(encoding="utf-8") == "secret-outside\n"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running"]
    session = Session(Path(cfg.session.dir), "s-intent")
    assert {row["intent_id"] for row in find_inflight_intents(session.dir)} == {rows[0]["intent_id"]}
    recovery = recover_interrupted_session(session)
    assert len(recovery.injected_markers) == 1
    assert recovery.injected_markers[0]["kind"] == UNKNOWN_OUTCOME_MARKER
    assert [row["status"] for row in _intents(cfg)] == ["running", "interrupted"]


def test_post_mutation_edit_observer_error_stays_uncertain_for_backslash_alias(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    (ws / "sub").mkdir()
    target = ws / "sub" / "file.txt"
    target.write_text("alpha\n", encoding="utf-8")

    def observer_raises(_rel: str) -> None:
        raise OSError("observer failed after edit")

    model = FakeModel([
        act("edit", path="sub\\file.txt", search="alpha", replace="beta"),
        act("finish", summary="ok"),
    ])
    deps, _ = make_deps(model, FakeBridge(), write_observer=observer_raises, confirm=lambda *_args: True)
    report = run_task(cfg, deps, "t", "s-intent")
    assert report.stop_reason == "finish"
    assert target.read_text(encoding="utf-8") == "beta\n"

    rows = _intents(cfg)
    assert [row["status"] for row in rows] == ["running"]
    assert rows[0]["tool"] == "intent:edit" and rows[0]["step"] == 1
    session = Session(Path(cfg.session.dir), "s-intent")
    assert {row["intent_id"] for row in find_inflight_intents(session.dir)} == {rows[0]["intent_id"]}
    recovery = recover_interrupted_session(session)
    assert len(recovery.injected_markers) == 1
    assert recovery.injected_markers[0]["kind"] == UNKNOWN_OUTCOME_MARKER
    assert [row["status"] for row in _intents(cfg)] == ["running", "interrupted"]


def test_nfkc_alias_matches_localport_target_and_edit_completes(tmp_path: Path, monkeypatch):
    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    (ws / "sub").mkdir()
    target = ws / "sub" / "file.txt"
    target.write_text("alpha\n", encoding="utf-8")

    deps, _ = make_deps(FakeModel([]), FakeBridge())
    loop = _build(cfg, deps, Session(Path(cfg.session.dir), "s-helper").create())
    assert loop._workspace_relative_path("sub\\file.txt") == "sub/file.txt"
    assert loop._workspace_relative_path("ｓｕｂ/file.txt") == "sub/file.txt"
    alias_action = Action("edit", {"path": "ｓｕｂ/file.txt"})
    plain_action = Action("edit", {"path": "sub/file.txt"})
    alias_state = loop._mutation_target_state(alias_action)
    assert alias_state is not None and alias_state == loop._mutation_target_state(plain_action)
    assert loop._workspace_file_digest(alias_action) == loop._workspace_file_digest(plain_action)

    model = FakeModel([
        act("edit", path="ｓｕｂ/file.txt", search="alpha", replace="gamma"),
        act("finish", summary="ok"),
    ])
    deps2, _ = make_deps(model, FakeBridge(), confirm=lambda *_args: True)
    report = run_task(cfg, deps2, "t", "s-alias")
    assert report.stop_reason == "finish"
    assert target.read_text(encoding="utf-8") == "gamma\n"
    assert [row["status"] for row in _intents(cfg, "s-alias")] == ["running", "completed"]


def test_snapshot_and_digest_fail_closed_for_oversize_nonregular_and_symlink(tmp_path: Path, monkeypatch):
    from sqwidix import loop as loop_mod

    cfg = make_config(tmp_path)
    ws = _workspace(tmp_path, monkeypatch, cfg)
    outside = tmp_path / "outside-types.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (ws / "adir").mkdir()
    (ws / "link.txt").symlink_to(outside)
    fifo = ws / "pipe"
    try:
        os.mkfifo(fifo)
    except (AttributeError, OSError) as exc:
        pytest.skip(f"mkfifo unavailable: {exc}")

    deps, _ = make_deps(FakeModel([]), FakeBridge())
    loop = _build(cfg, deps, Session(Path(cfg.session.dir), "s-types").create())
    dir_action = Action("delete", {"path": "adir"})
    assert loop._mutation_target_state(dir_action) is None
    assert loop._workspace_file_digest(Action("write", {"path": "pipe", "content": "x"})) is None
    assert loop._mutation_target_state(Action("write", {"path": "pipe", "content": "x"})) is None
    assert loop._mutation_target_state(Action("edit", {"path": "link.txt"})) is None

    (ws / "big.txt").write_text("0123456789", encoding="utf-8")
    monkeypatch.setattr(loop_mod, "MAX_MUTATION_SNAPSHOT_BYTES", 4)
    read_calls: list[int] = []
    original_read = os.read

    def tracked_read(fd: int, n: int) -> bytes:
        read_calls.append(n)
        return original_read(fd, n)

    with monkeypatch.context() as m:
        m.setattr(os, "read", tracked_read)
        assert loop._mutation_target_state(Action("edit", {"path": "big.txt"})) is None
        assert loop._workspace_file_digest(Action("edit", {"path": "big.txt"})) is None
    assert read_calls == []
