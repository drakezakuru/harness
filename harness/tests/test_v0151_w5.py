"""Tests for Sqwidix v0.1.5.1 W5 memory, /handoff, Architect/Editor, LSP, key rotation, MCP 2026, OTel waterfall."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sqwidix.architect_editor import LIBRARIAN_SPEC, ArchitectPlan
from sqwidix.session_transfer import build_handoff_bundle
from sqwidix.key_rotation import ApiKeyRotationPool
from sqwidix.lsp_adapter import build_repo_map_stdlib, parse_lsp_diagnostics
from sqwidix.mcp_elicitation import StatelessResourceSubscriptions, validate_elicitation
from sqwidix.otel_waterfall import OTelLatencyWaterfall
from sqwidix.tiered_memory import FactChain, TieredMemory, build_knowledge_note


def test_tiered_memory_and_fact_superseding() -> None:
    mem = TieredMemory()
    mem.put("invariants", "A20 time/steps only", pinned_readonly=True)
    with pytest.raises(PermissionError):
        mem.put("invariants", "overwrite attempt")
    mem.put("notes", "draft 1")
    mem.put("notes", "draft 2")
    assert mem.get("notes") is not None and mem.get("notes").content == "draft 2"

    chain = FactChain()
    chain.assert_fact("f1", "branch", "v0.1.5.0-work")
    chain.assert_fact("f2", "branch", "v0.1.5.1-work")
    active = chain.active_facts("branch")
    assert len(active) == 1 and active[0].fact_id == "f2"
    assert chain.history("branch")[0].superseded_by == "f2"

    note = build_knowledge_note(session_id="s1", title="Summary", decisions=["Keep A20"])
    assert "Keep A20" in note.summary


def test_handoff_bundle_preserves_decisions_and_open_todos() -> None:
    bundle = build_handoff_bundle(
        source_session="sess-old",
        goal="Complete v0.1.5.1",
        decisions=["Use stdlib only"],
        todos=[
            {"content": "Done item", "status": "completed"},
            {"content": "Open item", "status": "pending"},
        ],
        modified_files=["loop.py"],
    )
    md = bundle.render_markdown()
    assert "Use stdlib only" in md
    assert "Open item" in md
    assert "Done item" not in md


def test_architect_editor_and_lsp_stdlib_fallback(tmp_path: Path) -> None:
    plan = ArchitectPlan(
        objective="Add retry",
        target_files=("client.py",),
        steps=("Add backoff", "Write test"),
    )
    assert "Add backoff" in plan.render_editor_prompt()
    assert LIBRARIAN_SPEC["read_only"] is True

    diags = parse_lsp_diagnostics({
        "uri": "file:///repo/a.py",
        "diagnostics": [{"range": {"start": {"line": 4}}, "severity": 1, "message": "Syntax error"}],
    })
    assert len(diags) == 1 and diags[0].line == 5 and diags[0].severity == "error"

    (tmp_path / "sample.py").write_text("class Foo:\n    pass\n\ndef bar():\n    return 1\n", encoding="utf-8")
    rmap = build_repo_map_stdlib(tmp_path)
    assert rmap["sample.py"] == ["class Foo", "def bar"]


def test_key_rotation_never_logs_secrets() -> None:
    k1 = "sk-" + "rot-" + "FIRSTTESTKEY123456"
    k2 = "sk-" + "rot-" + "SECONDTESTKEY654321"
    pool = ApiKeyRotationPool([("slot-a", k1), ("slot-b", k2)])

    got1 = pool.acquire(now_ts=100.0)
    assert got1 == ("slot-a", k1)
    pool.mark_cooldown("slot-a", 60.0, now_ts=100.0)

    statuses = pool.statuses(now_ts=110.0)
    rendered = repr(statuses)
    assert k1 not in rendered and k2 not in rendered
    assert statuses[0].available is False and statuses[0].cooldown_remaining_s == 50.0

    got2 = pool.acquire(now_ts=110.0)
    assert got2 == ("slot-b", k2)


def test_mcp_elicitation_and_otel_waterfall(tmp_path: Path) -> None:
    req = validate_elicitation({
        "mode": "form",
        "prompt": "Confirm target directory",
        "schema": {"type": "object"},
    })
    payload = req.to_confirm_payload()
    assert payload["kind"] == "mcp_elicitation" and payload["mode"] == "form"

    with pytest.raises(ValueError):
        validate_elicitation({"mode": "url", "prompt": "Auth", "schema": {}, "target_url": "javascript:alert(1)"})

    subs = StatelessResourceSubscriptions()
    subs.subscribe("file:///a.py")
    assert subs.list_uris() == ["file:///a.py"]

    secret_val = "tok-" + "otel-" + "NEVERLOG999"
    wf = OTelLatencyWaterfall(tmp_path / "otel.jsonl")
    span = wf.record_span({
        "span_id": "sp1",
        "name": "tool_call",
        "start_ts": 10.0,
        "end_ts": 10.25,
        "prompt": secret_val,
    })
    assert "prompt" not in span and secret_val not in str(span)
    assert span["duration_ms"] == 250.0
    assert stat.S_IMODE(os.stat(wf.path).st_mode) == 0o600
