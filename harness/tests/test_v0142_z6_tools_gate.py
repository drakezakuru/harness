"""Comprehensive unit and integration tests for Wave 2 Zone Z6-TOOLS-GATE (`0.1.4.2`).

Covers all 4 items:
1. H08-S05-05: Optional `hashline` edit mode (`line_hash`, `line_anchor`, `format_hashlines`,
   `apply_hashline_edits`, strict `HashlineMismatchError` refusal, `LocalPort.read_hashlines` / `edit_hashlines`).
2. H08-S05-06: Compact 1-line `shell-mismatch-hint` (`detect_shell_mismatch_hint`) and native-tool
   anti-pattern interceptor (`detect_native_tool_antipattern`, `shell_observation_hints`).
3. H08-S09-06: Truncated JSON repair diagnostics on a copy (`repair_json_copy`, `diagnose_truncated_json`,
   strictly no mutation and no implicit non-streaming retry per B29) + `ObservationArchive` / `archive_read`.
4. H08-S10-02: One-shot `CompletionGate` / `evaluate_completion_gate` wired into `loop.py` for tasks
   without a formal WORK checklist.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.acceptance import (
    CompletionGate,
    evaluate_completion_gate,
    extract_finish_claims,
)
from sqwidix.compaction import (
    ArchiveNotFoundError,
    ClosedWindow,
    ObservationArchive,
    archive_read,
    micro_compact_observations,
)
from sqwidix.edit_blocks import (
    EditProtocolError,
    HashlineMismatchError,
    apply_hashline_edits,
    format_hashlines,
    line_anchor,
    line_hash,
    parse_hashline_anchor,
)
from sqwidix.json_repair import (
    diagnose_truncated_json,
    repair_json_copy,
)
from sqwidix.loop import protocol_correction, run_task
from sqwidix.port import ToolError
from sqwidix.shell_hints import (
    classify_native_tool_antipattern,
    detect_native_tool_antipattern,
    detect_shell_mismatch_hint,
    shell_observation_hints,
)
from sqwidix.tools import LocalPort


# =============================================================================
# 1. H08-S05-05: Hashline edit mode
# =============================================================================


def test_line_hash_is_deterministic_and_newline_invariant() -> None:
    h1 = line_hash("def greet(name):")
    h2 = line_hash("def greet(name):\n")
    h3 = line_hash("def greet(name):\r\n")
    assert len(h1) == 4
    assert h1 == h2 == h3
    # Leading indentation matters for content identity
    assert line_hash("    return 1") != line_hash("return 1")
    anchor = line_anchor(7, "def greet(name):")
    assert anchor == f"L7:{h1}"
    assert parse_hashline_anchor(anchor) == (7, h1)


def test_format_hashlines_and_apply_hashline_edits_roundtrip() -> None:
    original = "alpha = 1\nbeta = 2\ngamma = 3\n"
    view = format_hashlines(original)
    rows = view.splitlines()
    assert len(rows) == 3
    assert rows[0].startswith(f"L1:{line_hash('alpha = 1')}| alpha = 1")
    assert rows[1].startswith(f"L2:{line_hash('beta = 2')}| beta = 2")
    assert rows[2].startswith(f"L3:{line_hash('gamma = 3')}| gamma = 3")

    # Apply multi-edit (replace line 1, insert after line 2, delete line 3)
    updated = apply_hashline_edits(
        original,
        [
            {"anchor": line_anchor(1, "alpha = 1"), "replace": "alpha = 10"},
            {"anchor": line_anchor(2, "beta = 2"), "op": "insert_after", "replace": "delta = 25"},
            {"anchor": line_anchor(3, "gamma = 3"), "op": "delete"},
        ],
    )
    assert updated == "alpha = 10\nbeta = 2\ndelta = 25\n"


def test_apply_hashline_edits_range_and_crlf_preservation() -> None:
    original = "one\r\ntwo\r\nthree\r\nfour\r\n"
    updated = apply_hashline_edits(
        original,
        [
            {
                "start": line_anchor(2, "two"),
                "end": line_anchor(3, "three"),
                "replace": "TWO\nTHREE",
            }
        ],
    )
    assert updated == "one\r\nTWO\r\nTHREE\r\nfour\r\n"


def test_apply_hashline_edits_strictly_refuses_stale_hash_without_partial_mutation() -> None:
    original = "line1\nline2\nline3\n"
    valid_a1 = line_anchor(1, "line1")
    stale_a2 = f"L2:{line_hash('completely different')}"

    with pytest.raises(HashlineMismatchError) as exc_info:
        apply_hashline_edits(
            original,
            [
                {"anchor": valid_a1, "replace": "CHANGED"},
                {"anchor": stale_a2, "replace": "STALE"},
            ],
        )
    err = exc_info.value
    assert err.line == 2
    assert err.kind == "hash_mismatch"
    assert err.actual_hash == line_hash("line2")
    assert err.actual_line == "line2"


def test_apply_hashline_edits_rejects_out_of_range_and_overlaps() -> None:
    original = "a\nb\n"
    with pytest.raises(HashlineMismatchError) as exc_info:
        apply_hashline_edits(original, [{"anchor": "L9:abcd", "replace": "x"}])
    assert exc_info.value.kind == "out_of_range"

    with pytest.raises(EditProtocolError):
        apply_hashline_edits(
            original,
            [
                {"start": line_anchor(1, "a"), "end": line_anchor(2, "b"), "replace": "x"},
                {"anchor": line_anchor(2, "b"), "replace": "y"},
            ],
        )


def test_local_port_read_hashlines_and_edit_hashlines(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")
    port = LocalPort(tmp_path)

    view = port.read_hashlines("sample.py")
    assert f"L1:{line_hash('x = 1')}| x = 1" in view
    assert f"L2:{line_hash('y = 2')}| y = 2" in view

    msg = port.edit_hashlines(
        "sample.py",
        [{"anchor": line_anchor(2, "y = 2"), "replace": "y = 42"}],
    )
    assert "edit_hashlines" in msg
    assert "синтаксис: ok" in msg
    assert target.read_text(encoding="utf-8") == "x = 1\ny = 42\n"

    # Stale anchor now fails cleanly via ToolError
    with pytest.raises(ToolError, match="несовпадение хеша"):
        port.edit_hashlines(
            "sample.py",
            [{"anchor": line_anchor(2, "y = 2"), "replace": "y = 99"}],
        )
    assert target.read_text(encoding="utf-8") == "x = 1\ny = 42\n"


# =============================================================================
# 2. H08-S05-06: Shell mismatch hints & native tool anti-pattern detector
# =============================================================================


@pytest.mark.parametrize(
    ("command", "stderr", "expected_substr"),
    [
        ("if [[ -f a.txt ]]; then echo ok; fi", "/bin/sh: 1: [[: not found", "[[ ... ]]"),
        ("source .venv/bin/activate", "/bin/sh: 1: source: not found", "POSIX `. <file>`"),
        ("set -euo pipefail && pytest", "/bin/sh: 1: set: Illegal option -o pipefail", "pipefail"),
        ("grep foo <<< 'foo bar'", "/bin/sh: 1: Syntax error: redirection unexpected", "<<<"),
        ("Get-ChildItem -Recurse", "bash: Get-ChildItem: command not found", "PowerShell"),
        ("echo $env:PATH", "bash: syntax error", "$env:VAR"),
        ("set -gx FOO bar", "bash: set: -g: invalid option", "fish"),
        ("export FOO=1", "'export' is not recognized as an internal or external command", "PowerShell/cmd.exe"),
    ],
)
def test_detect_shell_mismatch_hint_compact_single_line(
    command: str, stderr: str, expected_substr: str
) -> None:
    hint = detect_shell_mismatch_hint(command, stderr, exit_code=2)
    assert hint is not None
    assert "\n" not in hint
    assert hint.startswith("[shell-mismatch-hint]")
    assert expected_substr in hint


def test_detect_shell_mismatch_hint_returns_none_on_success_or_normal_error() -> None:
    assert detect_shell_mismatch_hint("[[ -f a ]]", "/bin/sh: [[: not found", exit_code=0) is None
    assert detect_shell_mismatch_hint("pytest -q", "FAILED tests/test_a.py::test_x", exit_code=1) is None


@pytest.mark.parametrize(
    ("command", "expected_tool", "expected_action"),
    [
        ("cat src/app.py", "cat", "read"),
        ("cd repo && rg TODO src/", "rg", "grep"),
        ("grep -rn 'needle' .", "grep", "grep"),
        ("find . -name '*.py'", "find", "search_files"),
        ("sudo /usr/bin/cat README.md", "cat", "read"),
    ],
)
def test_detect_native_tool_antipattern_flags_shell_substitutes(
    command: str, expected_tool: str, expected_action: str
) -> None:
    classified = classify_native_tool_antipattern(command)
    assert classified is not None
    assert classified.shell_command == expected_tool
    assert expected_action in classified.suggested_actions
    hint = detect_native_tool_antipattern(command)
    assert hint == classified.hint
    assert "\n" not in hint


def test_detect_native_tool_antipattern_ignores_normal_commands() -> None:
    assert detect_native_tool_antipattern("pytest -q tests/test_cat.py") is None
    assert detect_native_tool_antipattern("python -c \"print('find grep cat')\"") is None
    assert detect_native_tool_antipattern("git status -sb") is None


def test_shell_observation_hints_combines_mismatch_and_antipattern() -> None:
    hints = shell_observation_hints(
        "set -o pipefail && grep foo bar.txt",
        "/bin/sh: 1: set: Illegal option -o pipefail",
        exit_code=2,
    )
    assert len(hints) == 2
    assert any(h.startswith("[shell-mismatch-hint]") for h in hints)
    assert any(h.startswith("[native-tool-hint]") for h in hints)


# =============================================================================
# 3. H08-S09-06: Truncated JSON diagnostics (copy-only) + archive_read
# =============================================================================


def test_repair_json_copy_and_diagnose_truncated_field_without_mutating_original() -> None:
    raw = '{"action": "write", "params": {"path": "app.py", "content": "def hello():\\n    return 1'
    snapshot = str(raw)

    repaired_text, closed = repair_json_copy(raw)
    assert raw == snapshot  # original untouched
    assert closed == ('"', "}", "}")
    parsed = json.loads(repaired_text)
    assert parsed["action"] == "write"
    assert parsed["params"]["path"] == "app.py"

    diag = diagnose_truncated_json(raw)
    assert diag.valid is False
    assert diag.repaired is True
    assert diag.intended_action == "write"
    assert diag.truncated_field == "params.content"
    assert diag.closed_tokens == ('"', "}", "}")
    assert "params.content" in diag.hint
    assert "write" in diag.hint


def test_diagnose_truncated_json_valid_and_dangling_colon() -> None:
    valid = diagnose_truncated_json('{"action": "read", "params": {"path": "a.py"}}')
    assert valid.valid is True
    assert valid.repaired is False
    assert valid.intended_action == "read"
    assert valid.hint == ""

    dangling = diagnose_truncated_json('{"action": "edit", "params": {"path": "a.py", "replace":')
    assert dangling.valid is False
    assert dangling.repaired is True
    assert dangling.truncated_field == "params.replace"
    assert dangling.parsed == {"action": "edit", "params": {"path": "a.py", "replace": None}}


def test_protocol_correction_includes_json_repair_diagnostic_only() -> None:
    truncated = '{"action": "write", "params": {"path": "x.py", "content": "print(1)'
    msg = protocol_correction("invalid_json", "Expecting ',' delimiter", None, truncated)
    assert "[json-repair-diagnostic]" in msg
    assert "params.content" in msg


def test_observation_archive_and_paginated_archive_read(tmp_path: Path) -> None:
    archive = ObservationArchive(storage_dir=tmp_path / "obs-archive")
    payload = "".join(f"line-{i:03d}: payload data\n" for i in range(40))
    entry = archive.archive(payload, source="read:big.txt", step=3)
    assert entry.archive_id in archive
    assert entry.total_chars == len(payload)
    assert len(archive) == 1

    # Paginated reads via archive_read reconstruct the full raw payload
    chunks: list[str] = []
    offset = 0
    while True:
        sl = archive_read(entry.archive_id, offset=offset, limit=120, archive=archive)
        chunks.append(sl.content)
        if not sl.has_more:
            assert sl.next_offset is None
            break
        assert sl.next_offset is not None and sl.next_offset > offset
        offset = sl.next_offset
    assert "".join(chunks) == payload

    with pytest.raises(ArchiveNotFoundError):
        archive_read("../escape", archive=archive)
    with pytest.raises(ArchiveNotFoundError):
        archive_read("arc-9999-deadbeef", archive=archive)
    with pytest.raises(ValueError):
        archive_read(entry.archive_id, offset=-1, archive=archive)
    with pytest.raises(ValueError):
        archive_read(entry.archive_id, limit=0, archive=archive)


def test_micro_compact_and_closed_window_archive_raw_observations() -> None:
    archive = ObservationArchive()
    messages = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Задача: inspect"},
        {"role": "assistant", "content": act("read", path="a.py")},
        {"role": "user", "content": "OLD_A_CONTENT " + "x" * 300},
        {"role": "assistant", "content": act("read", path="a.py")},
        {"role": "user", "content": "NEW_A_CONTENT " + "y" * 300},
        {"role": "assistant", "content": act("grep", pattern="foo")},
        {"role": "user", "content": "GREP_RESULT " + "z" * 300},
    ]

    res = micro_compact_observations(
        messages,
        step=5,
        polling_interval_steps=5,
        keep_groups=1,
        max_chars=100,
        archive=archive,
    )
    assert res.polled is True
    assert res.closed_window_count == 1
    assert res.elided_count >= 1
    assert len(archive) >= 2

    # Both archived entries are readable via archive_read
    entries = archive.list_entries()
    contents = [archive_read(e.archive_id, offset=0, limit=500, archive=archive).content for e in entries]
    assert any(c.startswith("OLD_A_CONTENT") for c in contents)
    assert any(c.startswith("NEW_A_CONTENT") for c in contents)


# =============================================================================
# 4. H08-S10-02: One-shot CompletionGate before finish
# =============================================================================


def test_evaluate_completion_gate_claims_and_oneshot() -> None:
    assert extract_finish_claims("Готово, ответил на вопрос.") == ()
    assert extract_finish_claims("Я исправил баг и тесты прошли.") == ("edit", "test")
    assert extract_finish_claims("Fixed the bug; all tests passed.") == ("edit", "test")
    # Negated honest reporting should not trigger false positives
    assert extract_finish_claims("Не исправил файл, тесты не запускались.") == ()

    # Missing both edit and test evidence -> blocked on first attempt
    v1 = evaluate_completion_gate(
        "Исправил ошибку в app.py, тесты прошли.",
        has_edit_evidence=False,
        has_test_evidence=False,
    )
    assert v1.allowed is False
    assert v1.missing_evidence == ("edit", "test")
    assert "[completion-gate]" in v1.observation

    # One-shot: second attempt is allowed even if still missing (never loops infinitely)
    v2 = evaluate_completion_gate(
        "Исправил ошибку в app.py, тесты прошли.",
        has_edit_evidence=False,
        has_test_evidence=False,
        already_triggered=True,
    )
    assert v2.allowed is True
    assert v2.bypassed_after_oneshot is True

    # With matching evidence -> allowed immediately
    v3 = evaluate_completion_gate(
        "Edited app.py and fixed the bug.",
        has_edit_evidence=True,
        has_test_evidence=False,
    )
    assert v3.allowed is True


def test_loop_completion_gate_oneshot_blocks_unverified_claim_then_allows_second_finish(
    tmp_path: Path,
) -> None:
    cfg = make_config(tmp_path)
    # Model claims "Исправил ошибку" without ever calling write/edit;
    # completion-gate returns one step back, then second finish succeeds cleanly.
    model = FakeModel([
        act("finish", summary="Исправил ошибку в main.py"),
        act("finish", summary="Уточнение: правки не вносились, только анализ."),
    ])
    deps, _ = make_deps(model, bridge=FakeBridge())
    report = run_task(cfg, deps, "проверь main.py", "s-cg-1")
    assert report.stop_reason == "finish"
    assert report.partial is False
    assert report.steps == 2
    assert len(model.calls) == 2
    # Second model call saw the completion-gate diagnostic
    last_user_msgs = [m["content"] for m in model.calls[1] if m["role"] == "user"]
    assert any("[completion-gate]" in text for text in last_user_msgs)


def test_loop_completion_gate_allows_when_real_edit_was_recorded(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([
        act("write", path="main.py", content="print('fixed')\n"),
        act("finish", summary="Отредактировал main.py и исправил вывод."),
    ])
    deps, _ = make_deps(model, bridge=FakeBridge())
    report = run_task(cfg, deps, "поправь main.py", "s-cg-2")
    assert report.stop_reason == "finish"
    assert report.partial is False
    assert report.steps == 2
    assert (Path(cfg.workspace.root) / "main.py").read_text(encoding="utf-8") == "print('fixed')\n"
