"""Contract tests against the shared Golden JSONL Corpus & terminal truth table (`SID-03`, `SID-09`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sqwidix.cycle_protocol import (
    ProtocolValidationError,
    normalize_host_input,
    reduce_cycle_state,
    validate_command,
    validate_event,
)

CORPUS_DIR = Path(__file__).resolve().parents[2] / "harness-app" / "tests" / "fixtures" / "protocol"


def _load_jsonl(name: str) -> list[dict]:
    return [json.loads(line) for line in (CORPUS_DIR / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def test_golden_corpus_valid_commands_events_answers() -> None:
    for cmd in _load_jsonl("commands.jsonl"):
        state = "waiting_plan" if cmd["cmd"] == "plan.approve" else "running"
        validate_command(cmd, state=state, permission="ask")

    for ans in _load_jsonl("answers.jsonl"):
        validate_command(ans)

    for ev in _load_jsonl("events.jsonl"):
        validate_event(ev)


def test_golden_corpus_invalid_frames_rejected() -> None:
    for bad in _load_jsonl("invalid.jsonl"):
        with pytest.raises(ProtocolValidationError):
            if "cmd" in bad:
                validate_command(bad)
            else:
                validate_event(bad)


def test_background_question_events_keep_existing_waits_and_validate_the_marker() -> None:
    for state in ("running", "waiting_user", "waiting_plan", "waiting_permission", "stopping"):
        assert reduce_cycle_state(state, {"event": "question", "background": True}) == (state, False)
        assert reduce_cycle_state(state, {"event": "question.answered", "background": True}) == (state, False)
    event = {"v": 1, "event": "question.answered", "event_id": "answered", "seq": 1,
             "cycle": "c-question", "session": "s-question", "agent": "root", "ts": "2027-01-01T00:00:00Z",
             "question_id": "q-question", "answer": "accepted", "by": "owner", "background": True}
    validate_event(event)
    for value in (1, None, "true"):
        with pytest.raises(ProtocolValidationError, match="background must be bool"):
            validate_event({**event, "background": value})


def test_resource_wait_is_a_resumable_partial_terminal_not_a_model_failure() -> None:
    event = {"v": 1, "event": "finished", "event_id": "resource-finish", "seq": 1,
             "cycle": "c-resource", "session": "s-resource", "agent": "root", "ts": "2027-01-02T00:00:00Z",
             "summary": "Queued work retained", "partial": True, "stop_reason": "waiting_resources", "exit_code": 1}
    validate_event(event)
    assert reduce_cycle_state("running", event) == ("stopped", True)


def test_host_alias_normalization_produces_canonical_output() -> None:
    for aliased in _load_jsonl("aliases.jsonl"):
        norm = normalize_host_input(aliased)
        validate_event(norm)
        assert not (set(norm) & {"type", "cycleId", "questionId", "optionIndex", "interrupted"})


@pytest.mark.parametrize(
    ("event", "expected_state", "expected_partial"),
    [
        ({"event": "finished", "partial": False, "stop_reason": "finish"}, "completed", False),
        ({"event": "finished", "partial": False, "stop_reason": "stopped"}, "error", True),
        ({"event": "finished", "partial": True, "stop_reason": "finish"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "deadline"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "budget_exceeded"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "seconds_exhausted"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "verification_failed"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "dispute_unresolved"}, "stopped", True),
        ({"event": "finished", "partial": True, "stop_reason": "model_error"}, "error", True),
        ({"event": "finished", "partial": True, "stop_reason": "protocol_errors"}, "error", True),
        ({"event": "finished", "partial": True, "stop_reason": "child_crash"}, "error", True),
        ({"event": "stopped", "aborted": False, "effect": "none", "reason": "user"}, "stopped", True),
        ({"event": "stopped", "aborted": True, "effect": "applied", "reason": "interrupt"}, "stopped", True),
        ({"event": "stopped", "aborted": False, "effect": "none", "reason": "model_error"}, "error", True),
        ({"event": "stopped", "aborted": False, "effect": "none", "reason": "crash"}, "crashed", True),
        ({"event": "error", "code": "provider_circuit_open", "fatal": True}, "error", True),
        ({"event": "waiting_children"}, "waiting_children", False),
        ({"event": "plan.ready"}, "waiting_plan", False),
    ],
)
def test_terminal_truth_table(event: dict, expected_state: str, expected_partial: bool) -> None:
    st, partial = reduce_cycle_state("running", event)
    assert (st, partial) == (expected_state, expected_partial)
