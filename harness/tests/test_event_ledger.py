"""Tests for EventLedger (`SID-01`): seq monotonicity, replay, event_id dedup, conflict detection, EOF crash recovery."""

from __future__ import annotations

from pathlib import Path

import pytest

from sqwidix.cycle import CycleProtocolError, EventLedger


def test_ledger_monotonic_replay_and_dedup(tmp_path: Path) -> None:
    cdir = tmp_path / "cycle"
    ledger = EventLedger(cdir)
    assert ledger.last_seq() == 0

    e1 = ledger.emit({"event": "cycle.started", "event_id": "ev-1", "cycle": "c1", "agent": "root"})
    e2 = ledger.emit({"event": "step", "event_id": "ev-2", "cycle": "c1", "agent": "root", "step": 1})
    assert (e1["seq"], e2["seq"]) == (1, 2)
    assert ledger.last_seq() == 2

    # Same event_id + identical payload -> idempotent (no duplicate line, returns existing seq)
    dup = ledger.emit({"event": "step", "event_id": "ev-2", "cycle": "c1", "agent": "root", "step": 1})
    assert dup["seq"] == 2
    assert len(ledger.read_from(1)) == 2

    # Replay from seq 2 skips seq 1
    assert [e["event_id"] for e in ledger.read_from(2)] == ["ev-2"]


def test_ledger_conflict_on_same_seq_different_payload_raises(tmp_path: Path) -> None:
    ledger = EventLedger(tmp_path / "cycle")
    ledger.emit({"event": "cycle.started", "event_id": "ev-1", "cycle": "c1", "agent": "root"})
    with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
        ledger.emit({"event": "step", "event_id": "ev-99", "seq": 1, "cycle": "c1", "agent": "root"})


def test_ledger_tolerates_truncated_eof_line_after_crash(tmp_path: Path) -> None:
    cdir = tmp_path / "cycle"
    ledger = EventLedger(cdir)
    ledger.emit({"event": "cycle.started", "event_id": "ev-1", "cycle": "c1", "agent": "root"})
    # Append half-written line without newline (SIGKILL mid-write simulation)
    with ledger.path.open("ab") as f:
        f.write(b'{"v":1,"event":"step","seq":2')

    reloaded = EventLedger(cdir)
    assert len(reloaded.warnings) == 1
    assert [e["event_id"] for e in reloaded.read_from(1)] == ["ev-1"]
    e2 = reloaded.emit({"event": "step", "event_id": "ev-2", "cycle": "c1", "agent": "root"})
    assert e2["seq"] == 2
