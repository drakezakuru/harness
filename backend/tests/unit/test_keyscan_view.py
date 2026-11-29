"""Чтение журнала keyscan для API: хвост файла, битые строки, только публичные поля (sha256 не выходит)."""

import json

from swarmdeck.services import keyscan_view


def write_jsonl(path, rows):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def row(ts, provider="groq", valid="live", masked="gsk_12…3456", source="github: https://github.com/o/r/blob/HEAD/.env"):
    return {"ts": ts, "provider": provider, "masked": masked, "sha256": "f" * 64, "valid": valid, "source": source}


def test_missing_file_is_not_configured_but_not_an_error(tmp_path):
    rows, exists = keyscan_view.read_window(str(tmp_path / "нет.jsonl"))
    assert rows == [] and exists is False


def test_newest_first_and_broken_lines_are_skipped(tmp_path):
    findings = tmp_path / "findings.jsonl"
    findings.write_text(
        json.dumps(row("2026-10-17T01:00:00Z")) + "\n"
        + "{обрыв строки\n"
        + json.dumps(row("2026-10-18T02:00:00Z", provider="xai")) + "\n",
        encoding="utf-8",
    )
    rows, exists = keyscan_view.read_window(str(findings))
    assert exists is True
    assert [r["provider"] for r in rows] == ["xai", "groq"]


def test_only_public_fields_leave_the_file_and_fingerprint_does_not(tmp_path):
    findings = tmp_path / "findings.jsonl"
    write_jsonl(findings, [row("2026-10-18T02:00:00Z")])
    rows, _ = keyscan_view.read_window(str(findings))
    assert set(rows[0]) == {"ts", "provider", "masked", "valid", "source"}
    assert "f" * 64 not in json.dumps(rows)  # отпечаток ключа наружу не уходит (→ п. B50)


def test_window_reads_only_the_tail(tmp_path):
    findings = tmp_path / "findings.jsonl"
    write_jsonl(findings, [row(f"2026-10-18T02:{i:02d}:00Z") for i in range(50)])
    rows, _ = keyscan_view.read_window(str(findings), max_bytes=400)
    assert 0 < len(rows) < 50  # хвост по байтам, а не весь файл в память
    assert rows == sorted(rows, key=lambda r: r["ts"], reverse=True)


def test_usable_keeps_only_working_statuses_and_counts_cover_the_whole_window(tmp_path):
    rows = [
        row("1", valid="live"), row("2", valid="dead"), row("3", valid="live-limited"),
        row("4", valid="unknown"), row("5", valid="no-funds"), row("6", valid="live-unprobed"),
    ]
    assert [r["ts"] for r in keyscan_view.usable(rows, 10)] == ["1", "3", "5", "6"]
    assert keyscan_view.usable(rows, 2) == [rows[0], rows[2]]
    assert keyscan_view.count_by_status(rows) == {"live": 1, "dead": 1, "live-limited": 1, "unknown": 1, "no-funds": 1, "live-unprobed": 1}
    assert keyscan_view.latest(rows, 3) == rows[:3]
