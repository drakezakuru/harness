"""Малые проверки скриптов a14-inventory без БД (P42/P43)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
retention = _load("a14_retention", SCRIPTS / "retention_artifacts_checkpoints.py")
drill = _load("a14_restore_drill", SCRIPTS / "restore_drill.py")


def test_normalize_dsn_keeps_password_out_of_repr() -> None:
    assert retention._normalize_dsn("postgresql+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert retention._normalize_dsn("postgresql://u:p@h/db") == "postgresql://u:p@h/db"


def test_ref_filter_covers_plain_uuid_references() -> None:
    text = retention._ref_filter("a")
    for table in (
        "artifact_pins",
        "artifact_tasks",
        "protected_files",
        "file_versions",
        "file_write_intents",
        "agent_checkpoints",
        "evidence",
        "external_operations",
        "journal_entries",
        "outbox_events",
        "rollback_points",
        "session_runs",
        "source_items",
        "task_waits",
        "tasks",
        "telegram_media_jobs",
        "telegram_reconciliations",
    ):
        assert f"FROM {table}" in text


def test_unlink_blob_only_regular_file_inside_root(tmp_path: Path) -> None:
    root = tmp_path / "store"
    key = "blobs/x/aa/" + "a" * 64
    target = root.joinpath(*key.split("/"))
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    ok, error = retention._unlink_blob(root, key)
    assert (ok, error) == (True, None)
    assert not target.exists()

    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"x")
    ok, error = retention._unlink_blob(root, "../outside.txt")
    assert not ok
    assert error == "путь вне storage-root"
    assert outside.exists()

    link = root / "link"
    link.symlink_to(outside)
    ok, error = retention._unlink_blob(root, "link")
    assert not ok
    assert error == "не обычный файл"
    assert outside.exists()


def test_delete_checkpoints_is_refused_by_b21_policy(monkeypatch, capsys) -> None:
    code = retention.main(
        [
            "--dsn",
            "postgresql:///unused",
            "--storage-root",
            "/tmp",
            "--delete-checkpoints",
        ]
    )
    assert code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "B21" in payload["error"]


def test_latest_archive_ignores_symlink_and_orders(tmp_path: Path) -> None:
    prefix, suffix = "swarmdeck-backup-", ".tar.gz"
    (tmp_path / f"{prefix}20260101{suffix}").write_bytes(b"old")
    (tmp_path / f"{prefix}20260103{suffix}").write_bytes(b"new")
    (tmp_path / f"{prefix}20260102{suffix}").symlink_to(tmp_path / f"{prefix}20260103{suffix}")
    assert drill._latest(tmp_path, prefix, suffix).name == f"{prefix}20260103{suffix}"


def test_secret_file_requires_600(tmp_path: Path) -> None:
    path = tmp_path / "dsn"
    path.write_text("postgresql:///db")
    os.chmod(path, 0o644)
    with pytest.raises(SystemExit):
        drill._read_secret_file(path)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    assert drill._read_secret_file(path) == "postgresql:///db"

def test_report_file_error_is_reported_not_crash(monkeypatch, capsys) -> None:
    monkeypatch.setattr(retention, "run", lambda cfg, dsn: (0, {"ok": True}))
    code = retention.main(
        [
            "--dsn",
            "postgresql:///unused",
            "--storage-root",
            "/tmp",
            "--report-file",
            "/nonexistent-a14-dir/report.json",
        ]
    )
    assert code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "report_file_error" in payload
