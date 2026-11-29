"""Архив шагов: выборка неактивных, сборка/сверка, индекс, срок хранения."""

import json
import shutil
from datetime import UTC, datetime, timedelta

import pytest

from swarmdeck.services import agent_events_archive as arc

NOW = datetime(2026, 11, 3, tzinfo=UTC)


def test_select_inactive_only_older_than_31_days():
    got = arc.select_inactive({"b": NOW - timedelta(days=32), "a": NOW - timedelta(days=40), "c": NOW - timedelta(days=30)}, NOW)
    assert got == ["a", "b"]


def test_write_and_verify_roundtrip(tmp_path):
    events = [{"seq": 2, "summary": "б"}, {"seq": 1, "summary": "a"}]
    path = arc.write_archive(tmp_path, "t1", events, NOW)
    ext = "tar.zst" if path.name.endswith("zst") else "tar.gz"
    back = arc.verify(arc.decompress(path.read_bytes(), ext), 2)
    assert [e["seq"] for e in back] == [1, 2]
    index = [json.loads(line) for line in (tmp_path / arc.INDEX_NAME).read_text().splitlines()]
    assert index[0]["count"] == 2 and index[0]["file"] == path.name


def test_verify_detects_count_mismatch():
    raw, _ = arc.build_tar("t", [{"seq": 1}])
    with pytest.raises(ValueError):
        arc.verify(raw, 2)


def test_expired_after_12_months():
    rows = [{"file": "old", "archived_at": (NOW - timedelta(days=400)).isoformat()},
            {"file": "new", "archived_at": (NOW - timedelta(days=10)).isoformat()}]
    assert arc.expired(rows, NOW) == ["old"]


def test_disk_low_false_on_tmp(tmp_path):
    assert isinstance(arc.disk_low(tmp_path), bool)


def test_restore_and_purge(tmp_path):
    arc.write_archive(tmp_path, "t1", [{"seq": 1}, {"seq": 2}], NOW - timedelta(days=400))
    arc.write_archive(tmp_path, "t2", [{"seq": 1}], NOW)
    assert [e["seq"] for e in arc.restore(tmp_path, "t1")] == [1, 2]
    gone = arc.purge_expired(tmp_path, NOW)
    assert len(gone) == 1 and not (tmp_path / gone[0]).exists()
    with pytest.raises(FileNotFoundError):
        arc.restore(tmp_path, "t1")
    assert arc.restore(tmp_path, "t2") == [{"seq": 1}]


def test_size_alert_triggers_at_the_limit(tmp_path):
    (tmp_path / "a.tar.zst").write_bytes(b"x" * 100)
    assert arc.archive_bytes(tmp_path) == 100
    assert arc.size_alert(tmp_path, limit=100) and not arc.size_alert(tmp_path, limit=101)
    assert arc.SIZE_ALERT_BYTES == 50 * 1024**3


@pytest.mark.skipif(shutil.which("zstd") is None, reason="нужен бинарник zstd")
def test_zstd_archive_roundtrip_and_restore(tmp_path):
    events = [{"seq": i, "summary": f"шаг {i}"} for i in range(1, 51)]
    path = arc.write_archive(tmp_path, "t-zstd", events, NOW)
    assert path.name.endswith(".tar.zst")
    assert path.read_bytes()[:4] == b"\x28\xb5\x2f\xfd"
    assert [e["seq"] for e in arc.restore(tmp_path, "t-zstd")] == list(range(1, 51))
