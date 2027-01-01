"""Tests for EventLedger (`SID-01`): seq monotonicity, replay, event_id dedup, conflict detection, EOF crash recovery."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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


@pytest.mark.parametrize("tail", [b'{"v":1,"event":"step","seq":2', b'{"note":"\xe2\x82', b'{"seq":2\r'])
def test_ledger_tolerates_truncated_eof_line_after_crash(tmp_path: Path, tail: bytes) -> None:
    cdir = tmp_path / "cycle"
    ledger = EventLedger(cdir)
    first = ledger.emit({"event": "cycle.started", "event_id": "ev-1", "cycle": "c1", "agent": "root"})
    # Append half-written line without newline (SIGKILL mid-write simulation).
    with ledger.path.open("ab") as f:
        f.write(tail)
    original = ledger.path.read_bytes()

    reloaded = EventLedger(cdir)
    assert len(reloaded.warnings) == 1
    assert reloaded.read_from() == [first]
    assert ledger.path.read_bytes() == original
    second = reloaded.emit({"event": "step", "event_id": "ev-2", "cycle": "c1", "agent": "root"})
    assert second["seq"] == 2

    reopened = EventLedger(cdir)
    assert reopened.read_from() == [first, second]
    assert ledger.path.read_bytes().startswith(original + b"\n")
    assert reopened.last_seq() == 2
    assert len(reopened.warnings) == 1
    assert "recovery" in reopened.warnings[0]
    third = reopened.emit({"event": "step", "event_id": "ev-3"})
    assert third["seq"] == 3
    assert EventLedger(cdir).read_from(2) == [second, third]
    assert ledger.path.read_bytes().startswith(original + b"\n")


def _record(seq: int = 1, event_id: str = "ev-1", **fields: Any) -> dict[str, Any]:
    return {"v": 1, "event": "step", "seq": seq, "event_id": event_id, **fields}


def _write_rows(tmp_path: Path, rows: list[Any], *, ending: bytes = b"\n") -> Path:
    cdir = tmp_path / "cycle"
    cdir.mkdir()
    (cdir / "events.jsonl").write_bytes(b"\n".join(json.dumps(row).encode() for row in rows) + ending)
    return cdir


_INVALID_IDENTITIES = [
    ("seq", 0), ("seq", -1), ("seq", True), ("seq", 1.0), ("seq", "1"),
    ("seq", None), ("seq", []), ("seq", {}),
    ("event_id", ""), ("event_id", None), ("event_id", 0), ("event_id", 1.0),
    ("event_id", True), ("event_id", []), ("event_id", {}),
]


@pytest.mark.parametrize("operation", ["reload", "emit"])
@pytest.mark.parametrize(("field", "value"), _INVALID_IDENTITIES)
def test_ledger_rejects_invalid_identity(tmp_path: Path, operation: str, field: str, value: Any) -> None:
    record = {**_record(), field: value}
    if operation == "reload":
        cdir = _write_rows(tmp_path, [record])
        original = (cdir / "events.jsonl").read_bytes()
        with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
            EventLedger(cdir)
        assert (cdir / "events.jsonl").read_bytes() == original
    else:
        ledger = EventLedger(tmp_path / "cycle")
        with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
            ledger.emit(record)
        assert ledger.last_seq() == 0
        assert ledger.read_from() == []
        assert not ledger.path.exists()


@pytest.mark.parametrize("seq", [True, 1.0, "1", None])
def test_ledger_validates_seq_before_duplicate_id_lookup(tmp_path: Path, seq: Any) -> None:
    ledger = EventLedger(tmp_path / "cycle")
    first = ledger.emit(_record())
    original = ledger.path.read_bytes()
    with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
        ledger.emit({**first, "seq": seq})
    assert ledger.path.read_bytes() == original
    assert ledger.read_from() == [first]


@pytest.mark.parametrize("ending", [b"", b"\n"])
@pytest.mark.parametrize("record", [[], None, {}, {"seq": 1}, {"event_id": "ev-1"},
                                    _record(seq=True), _record(event_id=42)])
def test_ledger_rejects_complete_invalid_record_even_at_eof(tmp_path: Path, record: Any, ending: bytes) -> None:
    cdir = _write_rows(tmp_path, [record], ending=ending)
    with pytest.raises(CycleProtocolError):
        EventLedger(cdir)


@pytest.mark.parametrize("rows", [
    [_record(2, "ev-2")],
    [_record(), _record(3, "ev-3")],
    [_record(2, "ev-2"), _record()],
    [_record(), _record(event_id="other")],
    [_record(), _record(note="changed")],
    [_record(), _record(2)],
])
def test_ledger_reload_rejects_gaps_and_conflicts(tmp_path: Path, rows: list[dict[str, Any]]) -> None:
    cdir = _write_rows(tmp_path, rows)
    original = (cdir / "events.jsonl").read_bytes()
    with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
        EventLedger(cdir)
    assert (cdir / "events.jsonl").read_bytes() == original


@pytest.mark.parametrize("record", [_record(3, "ev-3"), _record(event_id="other"),
                                    _record(note="changed"), _record(2)])
def test_ledger_emit_rejects_gaps_and_conflicts_without_mutation(tmp_path: Path, record: dict[str, Any]) -> None:
    ledger = EventLedger(tmp_path / "cycle")
    first = ledger.emit(_record())
    original = ledger.path.read_bytes()
    with pytest.raises(CycleProtocolError, match="sidecar_protocol"):
        ledger.emit(record)
    assert ledger.path.read_bytes() == original
    assert ledger.last_seq() == 1
    assert ledger.read_from() == [first]


def test_ledger_identical_duplicates_preserve_first_record_across_reload(tmp_path: Path) -> None:
    first, second = _record(ts="first"), _record(2, "ev-2", ts="second")
    cdir = _write_rows(tmp_path, [first, {**first, "ts": "retry"}, second, {**first, "ts": "retry-again"}])
    original = (cdir / "events.jsonl").read_bytes()
    ledger = EventLedger(cdir)
    assert ledger.warnings == []
    assert ledger.read_from() == [first, second]
    assert ledger.emit({**first, "ts": "another-retry"}) == first
    assert ledger.emit({"event": "step", "event_id": "ev-1"}) == first
    assert ledger.path.read_bytes() == original
    third = ledger.emit({"event": "step", "event_id": "ev-3"})
    assert third["seq"] == 3
    assert EventLedger(cdir).read_from() == [first, second, third]


def test_ledger_appends_after_complete_eof_record_without_newline(tmp_path: Path) -> None:
    first = _record()
    cdir = _write_rows(tmp_path, [first], ending=b"")
    original = (cdir / "events.jsonl").read_bytes()
    ledger = EventLedger(cdir)
    assert ledger.warnings == []
    assert ledger.emit(first) == first
    assert ledger.path.read_bytes() == original
    second = ledger.emit({"event": "step", "event_id": "ev-2"})
    assert ledger.path.read_bytes().startswith(original + b"\n")
    assert EventLedger(cdir).read_from() == [first, second]


@pytest.mark.parametrize("tail", [b'{"seq":2', b"\xff"])
@pytest.mark.parametrize("following_event", [False, True])
def test_ledger_rejects_unmarked_corrupt_complete_lines(tmp_path: Path, tail: bytes, following_event: bool) -> None:
    cdir = _write_rows(tmp_path, [_record()])
    with (cdir / "events.jsonl").open("ab") as f:
        f.write(tail + b"\n")
        if following_event:
            f.write(json.dumps(_record(2, "ev-2")).encode() + b"\n")
    with pytest.raises(CycleProtocolError, match="corrupt event ledger"):
        EventLedger(cdir)


def test_ledger_recovery_marker_does_not_mask_other_corruption(tmp_path: Path) -> None:
    ledger = EventLedger(tmp_path / "cycle")
    ledger.emit(_record())
    with ledger.path.open("ab") as f:
        f.write(b'{"seq":2')
    EventLedger(ledger.cycle_dir).emit({"event": "step", "event_id": "ev-2"})
    raw = ledger.path.read_bytes()
    # The marker must be bound to the exact torn bytes, not a blanket skip rule.
    ledger.path.write_bytes(raw.replace(b'{"seq":2', b'{"seq":9', 1))
    with pytest.raises(CycleProtocolError, match="corrupt event ledger"):
        EventLedger(ledger.cycle_dir)


def test_ledger_legacy_minimal_records_and_crlf_remain_readable(tmp_path: Path) -> None:
    first = {"seq": 1, "event_id": "legacy", "event": "finished", "summary": "legacy"}
    cdir = _write_rows(tmp_path, [first])
    path = cdir / "events.jsonl"
    path.write_bytes(b"\r\n" + path.read_bytes().replace(b"\n", b"\r\n") + b"\r\n")
    original = path.read_bytes()
    ledger = EventLedger(cdir)
    assert ledger.read_from() == [first]
    assert ledger.warnings == []
    second = ledger.emit({"event": "step"})
    assert second["seq"] == 2 and isinstance(second["event_id"], str) and second["event_id"]
    assert EventLedger(cdir).read_from() == [first, second]
    assert path.read_bytes().startswith(original)
