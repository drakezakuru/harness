"""Focused private-fixture tests for the bounded human session summary projection."""

from __future__ import annotations

import ast
import hashlib
import html
import io
import json
import os
import stat
from pathlib import Path

import pytest

from sqwidix import cli
from sqwidix.session_export_guard import (
    InvalidSessionID,
    UnsafeSessionSource,
    read_session_journal,
)
from sqwidix.session_summary import (
    MAX_CHECKPOINT_BYTES,
    MAX_FIELD_BYTES,
    MAX_ITEM_BYTES,
    MAX_LIST_ITEMS,
    MAX_JOURNAL_LINE_BYTES,
    MAX_OUTPUT_BYTES,
    JournalLineTooLarge,
    SCHEMA,
    build_summary,
    build_summary_output,
    read_session_snapshot,
    render_summary_json,
    render_summary_markdown,
    summarize_session,
)
from sqwidix.tui.chat_sessions import read_session_records_with_skips


def _dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True)
    os.chmod(path, 0o700)
    return path


def _fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sid: str = "s-summary",
    journal: bytes | None = None,
    checkpoint: bytes | None = None,
) -> dict[str, Path]:
    root = _dir(tmp_path / "private-root")
    home = _dir(root / "home")
    for var in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(home))
    ws = _dir(root / "ws")
    sessions = _dir(root / "sessions")
    sdir = _dir(sessions / sid)
    journal_path = sdir / "session.jsonl"
    if journal is None:
        journal = (
            b'{"kind":"start","task":"safe task","agent":"root"}\n'
            b'{"kind":"report","summary":"safe done","agent":"root","stop_reason":"finish",'
            b'"partial":false,"aborted":false}\n'
        )
    journal_path.write_bytes(journal)
    os.chmod(journal_path, 0o600)
    if checkpoint is not None:
        cp = sdir / "checkpoint.json"
        cp.write_bytes(checkpoint)
        os.chmod(cp, 0o600)
    cfg = root / "config.toml"
    cfg.write_text(
        f'[workspace]\nroot = "{ws}"\n[session]\ndir = "{sessions}"\n',
        encoding="utf-8",
    )
    os.chmod(cfg, 0o600)
    return {
        "root": root,
        "home": home,
        "ws": ws,
        "sessions": sessions,
        "sdir": sdir,
        "journal": journal_path,
        "cfg": cfg,
    }


def _json_lines(records: list[dict]) -> bytes:
    return b"".join(json.dumps(rec, ensure_ascii=False).encode("utf-8") + b"\n" for rec in records)


def test_session_summary_schema_typed_values_allowlist_and_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    secret_text = "Authorization: Bearer " + synth_key
    records = [
        {"kind": "start", "task": "GOAL_UNTRUSTED_MARKER " + secret_text, "agent": "root"},
        {"kind": "step", "agent": "root", "step": 2, "action": "read", "note": "READ_NOTE_MARKER",
         "query": "SECRET_QUERY_MARKER"},
        {"kind": "tool_intent", "tool": "write", "status": "pending", "step": 3,
         "args_summary": {"path": "/private/SECRET_MSG_MARKER"}, "file_evidence": {"path": "/private/x"}},
        {"kind": "turn_interrupted", "workspace_status": "checkpoint", "effects_may_repeat": True,
         "reason": "interrupted", "step": 4},
        {"kind": "report", "agent": "root", "summary": "PARTIAL_SUMMARY_MARKER " + secret_text,
         "stop_reason": "budget", "partial": True, "aborted": False,
         "report": "SECRET_MESSAGE_MARKER", "limitations": "LIMIT_MARKER", "assumptions": ["A"],
         "goal_verified": True, "acceptance": {"met": 1}, "steps": 3, "usd": 0.01},
        {"kind": "model_fallback", "requested_model": "req-synth",
         "model_fallback": {"actual_model": "act-synth", "reason": "fallback"}},
    ]
    checkpoint_obj = {
        "version": 3,
        "goal": "CHECKPOINT_GOAL_MARKER",
        "finished": False,
        "stop_reason": "budget",
        "aborted": False,
        "abort_effect": None,
        "phase": "build",
        "step": 3,
        "write_seq": 2,
        "pending_questions": ["q-synthetic"],
        "model_route": "main",
        "messages": ["SECRET_MESSAGE_MARKER"],
        "saved_approvals": {"approve": "SECRET_APPROVAL_MARKER"},
        "allowed_tools": ["write"],
        "recent": [{"action": "x"}],
        "todos": [{"id": "t"}],
    }
    fixture = _fixture(
        tmp_path,
        monkeypatch,
        journal=_json_lines(records),
        checkpoint=json.dumps(checkpoint_obj).encode("utf-8"),
    )
    journal_before = fixture["journal"].read_bytes()
    cp = fixture["sdir"] / "checkpoint.json"
    cp_before = cp.read_bytes()
    cp_mode = stat.S_IMODE(cp.stat().st_mode)

    snap = read_session_snapshot(fixture["sessions"], "s-summary", read_at="2026-12-29T00:00:00Z")
    out = build_summary_output(snap, json_mode=True)
    payload = json.loads(out.json_text)
    assert out.json_text.endswith("\n") and out.exit_code == 0
    assert out.json_text.count("\n") == 1
    assert payload["schema"] == SCHEMA and payload["version"] == 1 and payload["kind"] == "session.summary"
    assert set(payload) == {
        "schema", "version", "kind", "authority", "source", "goal", "state", "model",
        "build", "acceptance", "redaction", "limits", "truncated", "truncations", "omissions",
    }
    assert payload["authority"] == {
        "human_read_only": True, "model_context": False, "executes": False,
        "grants_permissions": False, "note": payload["authority"]["note"],
    }
    assert payload["source"]["session_id"] == "s-summary"
    assert payload["source"]["read_at"] == "2026-12-29T00:00:00Z"
    assert payload["source"]["staleness"] == "snapshot"
    assert payload["source"]["source_changed_during_read"] is False
    assert payload["source"]["journal"]["path"] == "session.jsonl"
    assert payload["source"]["journal"]["sha256"] == hashlib.sha256(journal_before).hexdigest()
    assert payload["source"]["journal"]["bytes"] == len(journal_before)
    assert payload["source"]["journal"]["valid_records"] == len(records)
    assert payload["source"]["journal"]["skipped_lines"] == 0
    assert payload["source"]["journal"]["utf8_replaced_lines"] == 0
    assert payload["source"]["journal"]["last_valid_seq"] == len(records)
    assert "oversized_lines" not in payload["source"]["journal"]
    assert payload["source"]["checkpoint"] == {
        "path": "checkpoint.json", "status": "present", "version": 3,
        "sha256": hashlib.sha256(cp_before).hexdigest(), "bytes": len(cp_before), "error": None,
    }

    assert payload["goal"]["status"] == "present"
    assert payload["goal"]["trust"] == "untrusted_recorded_text"
    assert payload["goal"]["value"] == "CHECKPOINT_GOAL_MARKER"
    assert payload["goal"]["provenance"]["source"] == "checkpoint.json"
    assert payload["goal"]["provenance"]["seq"] is None
    assert payload["goal"]["provenance"]["field"] == "goal"
    assert payload["goal"]["alternate"]["status"] == "present"
    assert payload["goal"]["alternate"]["value"].startswith("GOAL_UNTRUSTED_MARKER")
    assert payload["goal"]["alternate"]["provenance"]["source"] == "session.jsonl"
    assert payload["goal"]["alternate"]["provenance"]["seq"] == 1
    assert payload["goal"]["alternate"]["reason"] is None
    assert set(payload["goal"]["alternate"]) == {
        "status", "value", "provenance", "trust", "reason",
    }

    state = payload["state"]
    assert state["recorded_state"] == "checkpoint_incomplete"
    assert state["checkpoint"]["status"] == "present"
    assert state["checkpoint"]["finished"]["status"] == "present"
    assert state["checkpoint"]["finished"]["value"] is False
    assert state["checkpoint"]["stop_reason"]["value"] == "budget"
    assert state["checkpoint"]["aborted"]["value"] is False
    assert state["checkpoint"]["abort_effect"]["status"] == "not_recorded"
    assert state["checkpoint"]["phase"]["value"] == "build"
    assert state["checkpoint"]["step"]["value"] == 3
    assert state["checkpoint"]["write_seq"]["value"] == 2
    assert state["checkpoint"]["pending_questions"]["value"] == ["q-synthetic"]

    last_report = state["last_report"]
    assert last_report["status"] == "present" and last_report["seq"] == 5
    assert last_report["finish_type"] == "partial"
    assert last_report["summary"]["status"] == "present"
    assert last_report["summary"]["value"].startswith("PARTIAL_SUMMARY_MARKER")
    assert last_report["summary"]["provenance"]["actor"] == "model_reported"
    assert last_report["summary"]["provenance"]["source"] == "session.jsonl"
    assert last_report["summary"]["provenance"]["seq"] == 5

    last_step = state["last_step"]
    assert last_step["status"] == "present"
    assert last_step["value"]["seq"] == 2
    assert last_step["value"]["actor"] == "root"
    assert last_step["value"]["action"] == "read"
    assert last_step["value"]["note"] == "READ_NOTE_MARKER"

    in_flight = state["last_in_flight"]
    assert in_flight["status"] == "present" and in_flight["note"] == "last recorded entries only; not live"
    assert len(in_flight["entries"]) == 2
    first, second = in_flight["entries"]
    assert first["seq"] == 3 and first["kind"] == "tool_intent"
    assert first["actor"]["status"] == "not_recorded" and first["actor"]["value"] is None
    assert first["status"]["status"] == "present" and first["status"]["value"] == "pending"
    assert first["tool"]["value"] == "write"
    assert first["step"]["value"] == 3
    assert second["seq"] == 4 and second["kind"] == "turn_interrupted"
    assert second["workspace_status"]["value"] == "checkpoint"
    assert second["effects_may_repeat"]["value"] is True
    assert second["reason"]["value"] == "interrupted"

    assert payload["model"]["status"] == "present"
    assert payload["model"]["observed"]["status"] == "present"
    assert payload["model"]["observed"]["value"] == {
        "requested_model": "req-synth", "actual_model": "act-synth", "reason": "fallback",
    }
    assert payload["model"]["observed"]["provenance"]["seq"] == 6
    assert payload["model"]["route"]["status"] == "present" and payload["model"]["route"]["value"] == "main"
    assert payload["model"]["route"]["provenance"]["source"] == "checkpoint.json"
    assert "not current model" in payload["model"]["note"]
    assert payload["build"]["status"] == "unknown" and payload["build"]["value"] is None
    assert payload["acceptance"]["status"] == "not_recorded" and payload["acceptance"]["value"] is None
    assert payload["redaction"]["applied"] is True
    assert payload["limits"] == {
        "field_bytes": MAX_FIELD_BYTES, "item_bytes": MAX_ITEM_BYTES, "list_items": MAX_LIST_ITEMS,
        "output_bytes": MAX_OUTPUT_BYTES, "checkpoint_bytes": MAX_CHECKPOINT_BYTES,
    }
    assert payload["truncated"] is False and payload["truncations"] == [] and payload["omissions"] == []

    md = out.markdown_text
    assert md.startswith("# Session summary `s-summary`")
    assert "## Source" in md and "## Goal (recorded, untrusted text)" in md
    assert "## Last reported summary (model-reported, not fact)" in md
    assert "## Recorded state (last recorded, not live)" in md
    assert "recorded_state: checkpoint_incomplete" in md
    assert "acceptance_history: not_recorded" in md
    assert "build: unknown" in md
    assert "CHECKPOINT_GOAL_MARKER [checkpoint.json/goal]" in md
    assert "GOAL_UNTRUSTED_MARKER" in md
    assert "PARTIAL_SUMMARY_MARKER" in md
    assert "[session.jsonl seq=5]" in md
    assert "last in-flight (recorded): seq=3 kind=tool_intent" in md
    assert "READ_NOTE_MARKER" in md
    assert synth_key not in md and "Bearer " + synth_key not in md
    assert synth_key not in out.json_text
    assert "[секрет вырезан]" in md and "[секрет вырезан]" in out.json_text

    for banned in (
        "SECRET_MESSAGE_MARKER", "SECRET_APPROVAL_MARKER", "SECRET_MSG_MARKER", "LIMIT_MARKER",
        "SECRET_QUERY_MARKER",
        str(fixture["root"]), "saved_approvals", "allowed_tools", "messages", "todos", "recent",
    ):
        assert banned not in out.json_text
        assert banned not in md
    assert '"acceptance":{' in out.json_text
    assert payload["acceptance"]["status"] == "not_recorded"
    assert payload["acceptance"]["provenance"] is None
    assert payload["state"]["last_report"]["summary"]["provenance"]["actor"] == "model_reported"
    assert payload["state"]["recorded_state"] == "checkpoint_incomplete"
    assert fixture["journal"].read_bytes() == journal_before
    assert cp.read_bytes() == cp_before
    assert stat.S_IMODE(cp.stat().st_mode) == cp_mode


def test_utf8_u2028_skip_parity_and_absolute_physical_sequence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw = (
        b'{"kind":"start","task":"utf task","agent":"root"}\n'
        b"\n"
        b'["not","dict"]\n'
        b'{broken RAW_BAD_BODY_MARKER\n'
        b'{"kind":"note","text":"bad\xffbyte"}\n'
        b'{"kind":"note","text":"sep \xe2\x80\xa8 and \xe2\x80\xa9 kept"}\n'
        b'{"kind":"report","summary":"done","agent":"root","stop_reason":"finish","partial":false,"aborted":false}\n'
        b'{"kind":"note","text":"literal \xef\xbf\xbd valid"}\n'
        b'{"kind":"note","text":"truncated\xff'
    )
    fixture = _fixture(tmp_path, monkeypatch, journal=raw)
    legacy, legacy_skipped = read_session_records_with_skips(fixture["sessions"], "s-summary")
    snap = read_session_snapshot(fixture["sessions"], "s-summary")
    out = build_summary_output(snap, json_mode=True)
    payload = json.loads(out.json_text)
    j = payload["source"]["journal"]
    assert j["skipped_lines"] == legacy_skipped == 3
    assert j["utf8_replaced_lines"] == 2
    assert j["blank_lines"] == 1
    assert j["physical_lines"] == 9
    assert j["valid_records"] == len(legacy) == 5
    assert j["last_valid_seq"] == 8
    assert out.exit_code == 1
    assert payload["state"]["last_report"]["seq"] == 7
    assert payload["state"]["last_step"]["status"] == "absent"
    assert "oversized_lines" not in j
    md = render_summary_markdown(payload)
    assert "utf8_replaced_lines=2" in md
    assert "RAW_BAD_BODY_MARKER" not in out.json_text and "RAW_BAD_BODY_MARKER" not in md
    assert payload["source"]["staleness"] == "snapshot"


def test_redaction_and_untrusted_markdown_escaping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    synth_key = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
    injected = (
        "line1\n## INJECTED_HEADING\n```\n<script>alert(1)</script>"
        " ![x](https://example.invalid/pixel.png) [link](javascript:alert(1))"
        " ![y](HTTPS://example.invalid/b.png) [z](JaVaScRiPt:alert(3))"
        " \u202e\u2066 bidi\x00control Authorization: Bearer " + synth_key
    )
    records = [
        {"kind": "start", "task": injected + " ALTERNATE_GOAL", "agent": "root"},
        {"kind": "step", "agent": "root", "step": 1, "action": "read", "note": injected},
        {"kind": "report", "summary": injected, "agent": "root", "stop_reason": "finish",
         "partial": False, "aborted": False},
    ]
    cp = json.dumps({"version": 3, "goal": injected, "pending_questions": [injected]}).encode()
    fixture = _fixture(tmp_path, monkeypatch, journal=_json_lines(records), checkpoint=cp)
    out = summarize_session(fixture["sessions"], "s-summary", json_mode=False)
    text = out.text
    assert synth_key not in text
    assert "line1" in text and "INJECTED_HEADING" in text
    assert "\n## INJECTED_HEADING" not in text
    assert "\n```" not in text
    assert "```" not in text.replace("&#96;&#96;&#96;", "")
    assert "<script>" not in text and "&lt;script&gt;" in text
    assert "\u202e" not in text and "\u2066" not in text and "\x00" not in text
    assert "[секрет вырезан]" in text
    goal_line = next(line for line in text.splitlines() if "line1" in line)
    for raw_token in (
        "![x](", "](https://", "javascript:", "HTTPS://", "JaVaScRiPt:",
        "<script>", "<script", "data:", "file://",
    ):
        assert raw_token not in goal_line
    assert "&#33;&#91;x&#93;&#40;" in goal_line
    assert "javascript" in goal_line.lower()
    # Real semantics: decoded entities restore the literal plain text, while the raw
    # Markdown line contains no active image/link/HTML/URI syntax.
    decoded_goal = html.unescape(goal_line)
    assert "![x](https://example.invalid/pixel.png)" in decoded_goal
    assert "[link](javascript:alert(1))" in decoded_goal
    assert "![y](HTTPS://example.invalid/b.png)" in decoded_goal
    assert "[z](JaVaScRiPt:alert(3))" in decoded_goal
    assert "<script>alert(1)</script>" in decoded_goal
    json_out = summarize_session(fixture["sessions"], "s-summary", json_mode=True)
    assert synth_key not in json_out.text
    payload = json.loads(json_out.text)
    for value in (payload["goal"]["value"], payload["goal"]["alternate"]["value"],
                  payload["state"]["last_report"]["summary"]["value"],
                  payload["state"]["last_step"]["value"]["note"],
                  payload["state"]["checkpoint"]["pending_questions"]["value"][0]):
        assert "\n" not in value and "\u202e" not in value and "\x00" not in value
    assert "## INJECTED_HEADING" in payload["goal"]["value"]


def test_last_in_flight_collapses_valid_intent_lifecycle_without_rereading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    records = [
        {"kind": "start", "task": "intent task", "agent": "root"},
        {"kind": "tool_intent", "intent_id": "i-run", "tool": "write", "status": "pending", "step": 1},
        {"kind": "tool_intent", "intent_id": "i-run", "tool": "write", "status": "running", "step": 1},
        {"kind": "tool_intent", "intent_id": "i-done", "tool": "edit", "status": "running", "step": 2},
        {"kind": "tool_intent", "intent_id": "i-done", "tool": "edit", "status": "completed", "step": 2},
        {"kind": "tool_intent", "intent_id": "i-done", "tool": "edit", "status": "invalid-status", "step": 2},
        {"kind": "tool_intent", "intent_id": "i-invalid", "tool": "read", "status": "pending", "step": 3},
        {"kind": "tool_intent", "intent_id": "i-invalid", "tool": "read", "status": "bogus", "step": 3},
        {"kind": "tool_intent", "tool": "shell", "status": "pending", "step": 4},
        {"kind": "tool_intent", "intent_id": "", "tool": "shell", "status": "running", "step": 5},
        {"kind": "tool_intent", "intent_id": 123, "tool": "shell", "status": "interrupted", "step": 6},
        {"kind": "turn_interrupted", "workspace_status": "kept", "effects_may_repeat": False, "step": 7,
         "intent_id": "i-run"},
        {"kind": "tool_intent", "intent_id": "i-only-invalid", "tool": "x", "status": "unknown", "step": 8},
    ]
    fixture = _fixture(tmp_path, monkeypatch, journal=_json_lines(records))
    snap = read_session_snapshot(fixture["sessions"], "s-summary", read_at="2026-12-29T00:00:00Z")
    journal_before = fixture["journal"].read_bytes()
    fixture["journal"].write_bytes(b"")  # projection must use the existing snapshot records only
    payload = json.loads(build_summary_output(snap, json_mode=True).json_text)
    fixture["journal"].write_bytes(journal_before)
    in_flight = payload["state"]["last_in_flight"]
    assert in_flight["status"] == "present"
    assert in_flight["omitted_count"] == 0
    assert [entry["seq"] for entry in in_flight["entries"]] == [3, 7, 9, 10, 11, 12]
    assert [entry["kind"] for entry in in_flight["entries"]] == [
        "tool_intent", "tool_intent", "tool_intent", "tool_intent", "tool_intent", "turn_interrupted",
    ]
    assert [entry["status"]["value"] for entry in in_flight["entries"][:5]] == [
        "running", "pending", "pending", "running", "interrupted",
    ]
    assert all(set(entry) == {
        "seq", "kind", "actor", "status", "tool", "step", "reason", "workspace_status", "effects_may_repeat",
    } for entry in in_flight["entries"])
    assert "intent_id" not in json.dumps(payload)


def test_last_in_flight_completed_only_is_not_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    records = [
        {"kind": "start", "task": "done task", "agent": "root"},
        {"kind": "tool_intent", "intent_id": "i-done", "tool": "write", "status": "pending", "step": 1},
        {"kind": "tool_intent", "intent_id": "i-done", "tool": "write", "status": "completed", "step": 1},
    ]
    fixture = _fixture(tmp_path, monkeypatch, journal=_json_lines(records))
    payload = json.loads(summarize_session(fixture["sessions"], "s-summary", json_mode=True).text)
    in_flight = payload["state"]["last_in_flight"]
    assert in_flight == {
        "status": "not_recorded", "entries": [], "omitted_count": 0,
        "note": "last recorded entries only; not live",
    }
    assert not any(om["path"] == "state.last_in_flight.entries" for om in payload["omissions"])


def test_last_in_flight_cap_and_omission_apply_after_collapse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    records: list[dict] = [{"kind": "start", "task": "cap task", "agent": "root"}]
    for i in range(MAX_LIST_ITEMS + 4):
        records.append({"kind": "tool_intent", "intent_id": f"i-{i}", "tool": "write",
                        "status": "pending", "step": i + 1})
        records.append({"kind": "tool_intent", "intent_id": f"i-{i}", "tool": "write",
                        "status": "running", "step": i + 1})
    fixture = _fixture(tmp_path, monkeypatch, journal=_json_lines(records))
    snap = read_session_snapshot(fixture["sessions"], "s-summary")
    payload = json.loads(build_summary_output(snap, json_mode=True).json_text)
    in_flight = payload["state"]["last_in_flight"]
    assert in_flight["status"] == "present"
    assert len(in_flight["entries"]) == MAX_LIST_ITEMS
    assert in_flight["omitted_count"] == 4
    assert [entry["status"]["value"] for entry in in_flight["entries"]] == ["running"] * MAX_LIST_ITEMS
    assert in_flight["entries"][0]["seq"] == 11
    assert in_flight["entries"][-1]["seq"] == 25
    omissions = [om for om in payload["omissions"] if om["path"] == "state.last_in_flight.entries"]
    assert omissions == [{
        "path": "state.last_in_flight.entries", "omitted_count": 4,
        "pointer": {"source": "session.jsonl", "seq": 3, "field": "tool_intent"},
    }]
    assert "intent_id" not in json.dumps(payload)

    zero = build_summary(snap, list_cap=0)
    zero_in_flight = zero["state"]["last_in_flight"]
    assert zero_in_flight["status"] == "not_recorded"
    assert zero_in_flight["entries"] == [] and zero_in_flight["omitted_count"] == MAX_LIST_ITEMS + 4
    assert [om for om in zero["omissions"] if om["path"] == "state.last_in_flight.entries"] == [{
        "path": "state.last_in_flight.entries", "omitted_count": MAX_LIST_ITEMS + 4,
        "pointer": {"source": "session.jsonl", "seq": 3, "field": "tool_intent"},
    }]


def test_bounds_truncations_omissions_and_output_fit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    long_goal = "G" * 5000
    long_summary = "S" * 5000
    long_step = "N" * 5000
    pending = ["Q" * 1000 for _ in range(MAX_LIST_ITEMS + 4)]
    records = [
        {"kind": "start", "task": long_goal, "agent": "root"},
        {"kind": "step", "agent": "root", "step": 1, "action": "read", "note": long_step},
        {"kind": "report", "summary": long_summary, "agent": "root", "stop_reason": "finish",
         "partial": False, "aborted": False},
    ]
    for i in range(MAX_LIST_ITEMS + 4):
        records.append({"kind": "tool_intent", "tool": "write", "status": "pending", "step": i + 1,
                        "reason": "R" * 1000})
    cp = json.dumps({
        "version": 3, "goal": long_goal, "finished": False,
        "pending_questions": pending, "model_route": "R" * 3000,
    }).encode()
    fixture = _fixture(tmp_path, monkeypatch, journal=_json_lines(records), checkpoint=cp)
    out = summarize_session(fixture["sessions"], "s-summary", json_mode=True)
    assert len(out.json_text.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert len(out.markdown_text.encode("utf-8")) <= MAX_OUTPUT_BYTES
    payload = json.loads(out.json_text)
    assert payload["truncated"] is True
    assert payload["truncations"], payload["omissions"]
    for trunc in payload["truncations"]:
        assert set(trunc) == {"path", "original_bytes", "kept_bytes", "pointer"}
        assert trunc["original_bytes"] > trunc["kept_bytes"]
        assert trunc["pointer"]["source"] in ("session.jsonl", "checkpoint.json")
        assert set(trunc["pointer"]) == {"source", "seq", "field"}
        assert not str(trunc["pointer"]).startswith("/")
        assert str(fixture["root"]) not in json.dumps(trunc)
    for om in payload["omissions"]:
        assert set(om) == {"path", "omitted_count", "pointer"}
        assert om["omitted_count"] > 0
        assert om["pointer"]["source"] in ("session.jsonl", "checkpoint.json")
    assert any(t["path"] == "goal" for t in payload["truncations"])
    assert any(t["path"] == "state.last_report.summary" for t in payload["truncations"])
    entries_count = len(payload["state"]["last_in_flight"]["entries"])
    assert entries_count <= MAX_LIST_ITEMS
    assert payload["state"]["last_in_flight"]["omitted_count"] == (MAX_LIST_ITEMS + 4) - entries_count
    assert len(payload["state"]["checkpoint"]["pending_questions"]["value"]) <= MAX_LIST_ITEMS
    assert any(o["path"] == "state.checkpoint.pending_questions" for o in payload["omissions"])
    for field in ("finished", "step", "write_seq"):
        # Non-string fields are never truncated.
        assert isinstance(payload["state"]["checkpoint"][field], dict)

    one_root = _dir(tmp_path / "one")
    one_fixture = _fixture(
        one_root,
        monkeypatch,
        sid="s-one",
        journal=_json_lines([
            {"kind": "start", "task": "A" * (MAX_FIELD_BYTES + 100), "agent": "root"},
            {"kind": "report", "summary": "B" * (MAX_ITEM_BYTES + 100), "agent": "root",
             "stop_reason": "finish", "partial": False, "aborted": False},
        ]),
        checkpoint=json.dumps({"version": 3, "pending_questions": ["C" * (MAX_ITEM_BYTES + 100)]}).encode(),
    )
    one = summarize_session(one_fixture["sessions"], "s-one", json_mode=True)
    one_payload = json.loads(one.text)
    assert len(one_payload["goal"]["value"].encode("utf-8")) <= MAX_FIELD_BYTES
    assert len(one_payload["state"]["last_report"]["summary"]["value"].encode("utf-8")) <= MAX_FIELD_BYTES
    assert len(one_payload["state"]["checkpoint"]["pending_questions"]["value"][0].encode("utf-8")) <= MAX_ITEM_BYTES


def test_checkpoint_absent_valid_invalid_and_preflight_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fixture = _fixture(tmp_path, monkeypatch)
    snap_absent = read_session_snapshot(fixture["sessions"], "s-summary")
    assert snap_absent.checkpoint.status == "absent" and snap_absent.exit_code == 0
    out_absent = build_summary_output(snap_absent, json_mode=True)
    p_absent = json.loads(out_absent.text)
    assert p_absent["source"]["checkpoint"] == {
        "path": "checkpoint.json", "status": "absent", "version": None,
        "sha256": None, "bytes": None, "error": None,
    }
    assert p_absent["state"]["checkpoint"]["status"] == "absent"
    assert p_absent["state"]["recorded_state"] == "last_report_only"
    assert p_absent["state"]["checkpoint"]["finished"]["status"] == "absent"

    cases = [
        (b"{broken", "invalid_json", 1),
        (b'{"version":3,"goal":"bad\xffutf8"}', "invalid_utf8", 1),
        (b'{"version":99,"goal":"v"}', "unsupported_version", 1),
        (b'["not","dict"]', "invalid_json", 1),
    ]
    for index, (raw, error, expected_exit) in enumerate(cases):
        root = _fixture(tmp_path / f"case-{index}", monkeypatch, sid="s-case", checkpoint=raw)
        snap = read_session_snapshot(root["sessions"], "s-case")
        assert snap.checkpoint.status == "invalid" and snap.checkpoint.error == error
        assert snap.exit_code == expected_exit
        out = build_summary_output(snap, json_mode=True)
        payload = json.loads(out.text)
        cp = payload["source"]["checkpoint"]
        assert cp["status"] == "invalid" and cp["error"] == error
        assert cp["sha256"] == hashlib.sha256(raw).hexdigest()
        assert cp["bytes"] == len(raw)
        if error == "unsupported_version":
            assert cp["version"] == 99
        else:
            assert cp["version"] is None
        assert payload["state"]["checkpoint"]["status"] == "invalid"
        assert payload["goal"]["status"] == "present"  # journal start fallback still works

    # Preflight >16 MiB checkpoint: status invalid/too_large before any checkpoint read.
    big_root = _fixture(tmp_path / "big", monkeypatch, sid="s-big")
    big = big_root["sdir"] / "checkpoint.json"
    with open(big, "wb") as fh:
        fh.truncate(MAX_CHECKPOINT_BYTES + 1)
    os.chmod(big, 0o600)
    read_inodes: list[int] = []
    real_read = os.read

    def record_read(fd: int, n: int) -> bytes:
        try:
            read_inodes.append(os.fstat(fd).st_ino)
        except OSError:
            pass
        return real_read(fd, n)

    monkeypatch.setattr(os, "read", record_read)
    snap_big = read_session_snapshot(big_root["sessions"], "s-big")
    cp_big = snap_big.checkpoint
    assert cp_big.status == "invalid" and cp_big.error == "too_large"
    assert cp_big.sha256 is None and cp_big.bytes is None and cp_big.version is None
    assert snap_big.exit_code == 1
    assert big.stat().st_ino not in read_inodes
    out_big = build_summary_output(snap_big, json_mode=True)
    p_big = json.loads(out_big.text)
    assert p_big["source"]["checkpoint"]["error"] == "too_large"
    assert p_big["source"]["checkpoint"]["bytes"] is None


def test_private_source_symlink_fifo_loose_mode_rejections_without_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for bad in ("ok\n", "ok\r", "../x", "a" * 65, "secrets", "foo.session", ""):
        with pytest.raises(InvalidSessionID):
            read_session_snapshot(tmp_path, bad)

    fixture = _fixture(tmp_path, monkeypatch)
    journal = fixture["journal"]
    before = journal.read_bytes()

    os.chmod(fixture["sdir"], 0o755)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-summary")
    assert stat.S_IMODE(fixture["sdir"].stat().st_mode) == 0o755
    os.chmod(fixture["sdir"], 0o700)

    os.chmod(journal, 0o644)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-summary")
    assert stat.S_IMODE(journal.stat().st_mode) == 0o644
    os.chmod(journal, 0o600)
    assert journal.read_bytes() == before

    # symlinked journal
    outside = _dir(fixture["root"] / "outside")
    outside_file = outside / "session.jsonl"
    outside_file.write_bytes(b'{"kind":"start","task":"OUTSIDE_MARKER"}\n')
    os.chmod(outside_file, 0o600)
    sym_dir = _dir(fixture["sessions"] / "s-sym")
    (sym_dir / "session.jsonl").symlink_to(outside_file)
    os.chmod(sym_dir, 0o700)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-sym")
    assert outside_file.read_bytes() == b'{"kind":"start","task":"OUTSIDE_MARKER"}\n'

    # FIFO journal and checkpoint never block and never read
    fifo_dir = _dir(fixture["sessions"] / "s-fifo")
    os.mkfifo(fifo_dir / "session.jsonl", 0o600)
    os.chmod(fifo_dir / "session.jsonl", 0o600)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-fifo")
    assert stat.S_ISFIFO((fifo_dir / "session.jsonl").stat().st_mode)

    cp_fifo_dir = _dir(fixture["sessions"] / "s-cpfifo")
    (cp_fifo_dir / "session.jsonl").write_bytes(before)
    os.chmod(cp_fifo_dir / "session.jsonl", 0o600)
    os.mkfifo(cp_fifo_dir / "checkpoint.json", 0o600)
    os.chmod(cp_fifo_dir / "checkpoint.json", 0o600)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-cpfifo")
    assert stat.S_ISFIFO((cp_fifo_dir / "checkpoint.json").stat().st_mode)

    # symlinked checkpoint
    sym_cp_dir = _dir(fixture["sessions"] / "s-symcp")
    (sym_cp_dir / "session.jsonl").write_bytes(before)
    os.chmod(sym_cp_dir / "session.jsonl", 0o600)
    (sym_cp_dir / "checkpoint.json").symlink_to(outside_file)
    with pytest.raises(UnsafeSessionSource):
        read_session_snapshot(fixture["sessions"], "s-symcp")


def test_multichunk_journal_and_changed_during_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    records = [{"kind": "note", "idx": i, "text": "X" * 200} for i in range(600)]
    records += [{"kind": "report", "summary": "done", "agent": "root", "stop_reason": "finish",
                 "partial": False, "aborted": False}]
    raw = _json_lines(records)
    assert len(raw) > 65536 * 2
    fixture = _fixture(tmp_path, monkeypatch, journal=raw)
    snap = read_session_snapshot(fixture["sessions"], "s-summary")
    assert snap.journal.valid_records == len(records)
    assert snap.journal.bytes_read == len(raw)
    assert snap.journal.sha256 == hashlib.sha256(raw).hexdigest()
    assert snap.changed_during_read is False

    journal = fixture["journal"]
    real_read = os.read
    done = {"value": False}

    def mutating_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        if not done["value"] and chunk:
            done["value"] = True
            with open(journal, "ab") as fh:
                fh.write(b'{"kind":"note","text":"late append"}\n')
        return chunk

    monkeypatch.setattr(os, "read", mutating_read)
    snap2 = read_session_snapshot(fixture["sessions"], "s-summary")
    monkeypatch.setattr(os, "read", real_read)
    assert snap2.changed_during_read is True
    assert snap2.staleness == "changed_during_read"
    assert snap2.exit_code == 3
    out = build_summary_output(snap2, json_mode=True)
    p = json.loads(out.text)
    assert p["source"]["source_changed_during_read"] is True
    assert p["source"]["staleness"] == "changed_during_read"
    assert "changed_during_read" in out.markdown_text

    # Checkpoint changed during its own read is also stale.
    cp_root = _dir(tmp_path / "cp-change")
    cp_fixture = _fixture(
        cp_root,
        monkeypatch,
        sid="s-cp-change",
        checkpoint=json.dumps({"version": 3, "goal": "g"}).encode(),
    )
    cp = cp_fixture["sdir"] / "checkpoint.json"
    cp_ino = cp.stat().st_ino
    done_cp = {"value": False}

    def mutating_cp_read(fd: int, n: int) -> bytes:
        chunk = real_read(fd, n)
        try:
            ino = os.fstat(fd).st_ino
        except OSError:
            ino = -1
        if ino == cp_ino and chunk and not done_cp["value"]:
            done_cp["value"] = True
            with open(cp, "ab") as fh:
                fh.write(b" ")
        return chunk

    monkeypatch.setattr(os, "read", mutating_cp_read)
    snap3 = read_session_snapshot(cp_fixture["sessions"], "s-cp-change")
    monkeypatch.setattr(os, "read", real_read)
    assert done_cp["value"] is True
    assert snap3.changed_during_read is True
    assert snap3.exit_code == 3


def test_no_handoff_bundle_provider_or_write_imports():
    source_path = Path(__file__).resolve().parents[1] / "src" / "harness" / "session_summary.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    flat = " ".join(sorted(imported))
    assert "session_transfer" not in flat
    assert "HandoffBundle" not in flat
    assert "provider" not in flat
    assert "socket" not in flat
    assert "subprocess" not in flat
    assert "urllib" not in flat
    assert "requests" not in flat
    assert "_open_private_session_dir" in flat
    assert "_safe_checkpoint_data" not in flat  # local helper only, not imported


def test_oversized_journal_line_fails_closed_without_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    raw = b'{"kind":"start","task":"' + (b"A" * (MAX_JOURNAL_LINE_BYTES + 10)) + b'"}\n'
    fixture = _fixture(tmp_path, monkeypatch, journal=raw)
    before = fixture["journal"].read_bytes()
    with pytest.raises(JournalLineTooLarge) as caught:
        read_session_snapshot(fixture["sessions"], "s-summary")
    assert caught.value.code == "journal_line_too_large"
    assert fixture["journal"].read_bytes() == before
    assert "A" * 32 not in str(caught.value)
    out, err = io.StringIO(), io.StringIO()
    rc = cli.main(
        ["sessions", "export", "s-summary", "--summary", "--json", "--config", str(fixture["cfg"])],
        stdout=out,
        stderr=err,
        stdin=io.StringIO(""),
    )
    assert rc == 2
    payload = json.loads(out.getvalue())
    assert payload["type"] == "error" and payload["code"] == "journal_line_too_large"
    assert payload["exit_code"] == 2
    assert "A" * 32 not in out.getvalue() and "A" * 32 not in err.getvalue()
    target = fixture["root"] / "too-large.md"
    rc2 = cli.main(
        ["sessions", "export", "s-summary", "--summary", "-o", str(target), "--config", str(fixture["cfg"])],
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stdin=io.StringIO(""),
    )
    assert rc2 == 2 and not target.exists()


def test_strict_typed_invalid_fields_conservative_and_no_old_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cp = json.dumps({"version": 3, "goal": "typed checkpoint goal"}).encode()
    base = [{"kind": "start", "task": "typed task", "agent": "root"}]
    report_cases = [
        ({"partial": "yes", "stop_reason": "finish", "aborted": False, "summary": "ok"},
         "unknown", "partial", "invalid"),
        ({"partial": False, "stop_reason": 123, "aborted": False, "summary": "ok"},
         "unknown", "stop_reason", "invalid"),
        ({"partial": False, "stop_reason": "finish", "aborted": "no", "summary": "ok"},
         "unknown", "aborted", "invalid"),
        ({"partial": False, "stop_reason": "finish", "aborted": False, "summary": 123},
         "unknown", "summary", "invalid"),
        ({"partial": "yes", "stop_reason": 123, "aborted": [], "summary": {}},
         "unknown", "summary", "invalid"),
        ({"partial": False, "stop_reason": "finish", "aborted": False, "summary": "ok"},
         "finish", None, None),
        ({"partial": True, "stop_reason": "budget", "aborted": False, "summary": "half"},
         "partial", None, None),
        ({"partial": False, "stop_reason": "user_cancel", "aborted": True, "summary": "stop"},
         "aborted", None, None),
    ]
    for index, (fields, expected_finish, invalid_field, status) in enumerate(report_cases):
        records = base + [{"kind": "report", "agent": "root", **fields}]
        fixture = _fixture(
            tmp_path / f"report-{index}",
            monkeypatch,
            sid="s-typed",
            journal=_json_lines(records),
            checkpoint=cp,
        )
        payload = json.loads(summarize_session(fixture["sessions"], "s-typed", json_mode=True).text)
        last_report = payload["state"]["last_report"]
        assert last_report["status"] == "present"
        assert last_report["finish_type"] == expected_finish
        if invalid_field is not None:
            assert last_report[invalid_field]["status"] == status
            assert last_report[invalid_field]["value"] is None
            assert last_report[invalid_field]["reason"]

    # Latest invalid step must not fall back to an earlier valid success step.
    step_records = [
        {"kind": "start", "task": "typed task", "agent": "root"},
        {"kind": "step", "agent": "root", "step": 1, "action": "read", "note": "old valid"},
        {"kind": "step", "agent": 123, "step": "bad", "action": {"x": 1}, "note": ["bad"]},
        {"kind": "report", "agent": "root", "summary": "ok", "stop_reason": "finish",
         "partial": False, "aborted": False},
    ]
    step_fixture = _fixture(
        tmp_path / "bad-step", monkeypatch, sid="s-step",
        journal=_json_lines(step_records), checkpoint=cp,
    )
    step_payload = json.loads(summarize_session(step_fixture["sessions"], "s-step", json_mode=True).text)
    last_step = step_payload["state"]["last_step"]
    assert last_step["status"] == "invalid"
    assert last_step["value"] is None
    assert "invalid" in (last_step["reason"] or "")
    assert last_step["provenance"]["seq"] == 3
    assert "old valid" not in json.dumps(step_payload, ensure_ascii=False)

    null_step_records = [
        {"kind": "start", "task": "typed task", "agent": "root"},
        {"kind": "step", "agent": None, "step": None, "action": None, "note": None},
    ]
    null_step_fixture = _fixture(
        tmp_path / "null-step", monkeypatch, sid="s-null-step",
        journal=_json_lines(null_step_records), checkpoint=cp,
    )
    null_step_payload = json.loads(
        summarize_session(null_step_fixture["sessions"], "s-null-step", json_mode=True).text
    )
    assert null_step_payload["state"]["last_step"]["status"] == "invalid"
    assert null_step_payload["state"]["last_step"]["value"] is None

    # Latest malformed model_fallback must mark both model and observed invalid,
    # and must not fall back to an earlier valid observed model.
    model_records = [
        {"kind": "start", "task": "typed task", "agent": "root"},
        {"kind": "model_fallback", "requested_model": "req-old",
         "model_fallback": {"actual_model": "act-old", "reason": "fallback"}},
        {"kind": "model_fallback", "requested_model": 123,
         "model_fallback": {"actual_model": ["bad"], "reason": 5}},
    ]
    model_fixture = _fixture(
        tmp_path / "bad-model", monkeypatch, sid="s-model",
        journal=_json_lines(model_records), checkpoint=cp,
    )
    model_payload = json.loads(summarize_session(model_fixture["sessions"], "s-model", json_mode=True).text)
    assert model_payload["model"]["status"] == "invalid"
    assert model_payload["model"]["observed"]["status"] == "invalid"
    assert model_payload["model"]["observed"]["value"] is None
    assert model_payload["model"]["observed"]["provenance"]["seq"] == 3
    assert "act-old" not in json.dumps(model_payload, ensure_ascii=False)

    # Invalid latest journal goal (valid JSON but wrong task type) must be invalid,
    # not silently replaced by an older valid start task.
    goal_records = [
        {"kind": "start", "task": "old valid goal", "agent": "root"},
        {"kind": "resume", "task": 123},
    ]
    goal_fixture = _fixture(
        tmp_path / "bad-goal", monkeypatch, sid="s-goal",
        journal=_json_lines(goal_records),
    )
    goal_payload = json.loads(summarize_session(goal_fixture["sessions"], "s-goal", json_mode=True).text)
    assert goal_payload["goal"]["status"] == "invalid"
    assert goal_payload["goal"]["value"] is None
    assert "old valid goal" not in json.dumps(goal_payload, ensure_ascii=False)

    resume_fixture = _fixture(
        tmp_path / "resume-no-task", monkeypatch, sid="s-resume",
        journal=_json_lines([
            {"kind": "start", "task": "resume goal", "agent": "root"},
            {"kind": "resume", "from_step": 1},
        ]),
    )
    resume_payload = json.loads(summarize_session(resume_fixture["sessions"], "s-resume", json_mode=True).text)
    assert resume_payload["goal"]["status"] == "present"
    assert resume_payload["goal"]["value"] == "resume goal"
