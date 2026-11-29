"""Snapshot temp-base selection: a full default tmpfs must not break snapshot_source."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from harness.config import Config, SessionConfig, WorkspaceConfig
from harness.profile import ServerProfile
from harness.sync_transport import _pick_snapshot_temp_base, snapshot_source


class _Usage:
    def __init__(self, free: int) -> None:
        self.free = free


def _cfg(tmp_path: Path) -> tuple[Config, Path]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    profile = ServerProfile(
        owner_id="owner-1", server_id="srv-1", host="203.0.113.7", user="worker",
        workspace="/srv/ws", fingerprint="SHA256:" + "A" * 43, key_ref="k1", port=2222,
    )
    cfg = Config(
        server=profile.with_node_id("00000000-0000-4000-8000-00000000b002"),
        workspace=WorkspaceConfig(str(work)),
        session=SessionConfig(str(tmp_path / "sessions")),
    )
    return cfg, work


def test_prefers_first_candidate_with_room(tmp_path, monkeypatch):
    small, roomy = tmp_path / "small", tmp_path / "roomy"
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _Usage(10 if Path(p) == small else 10**12))
    assert _pick_snapshot_temp_base([small, roomy], min_free=1024) == roomy


def test_keeps_default_when_it_has_room(tmp_path, monkeypatch):
    only = tmp_path / "ok"
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _Usage(10**12))
    assert _pick_snapshot_temp_base([only], min_free=1024) == only


def test_falls_back_to_default_when_no_candidate_has_room(tmp_path, monkeypatch):
    full = tmp_path / "full"
    monkeypatch.setattr(shutil, "disk_usage", lambda p: _Usage(0))
    assert _pick_snapshot_temp_base([full], min_free=1024) == full


def test_snapshot_uses_roomy_fallback_when_default_temp_is_full(tmp_path, monkeypatch):
    cfg, work = _cfg(tmp_path)
    (work / "payload.bin").write_bytes(b"x" * 4096)
    default_temp = Path(tempfile.gettempdir())

    def fake_usage(path):
        return _Usage(0 if Path(path) == default_temp else 10**12)

    monkeypatch.setattr(shutil, "disk_usage", fake_usage)
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    try:
        assert snap.directory.parent == Path("/var/tmp")
        assert snap.total_bytes == 4096
        assert snap.files == ("payload.bin",)
    finally:
        snap.cleanup()
