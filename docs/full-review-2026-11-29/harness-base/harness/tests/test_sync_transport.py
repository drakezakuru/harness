"""Tests for Stage A: harness.sync_transport (pinned host key, dry-run preview,
staging upload with SHA-256 revision, download to local staging, diff and conflict-safe apply)."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import sync_transport
from harness.config import Config, SessionConfig, WorkspaceConfig
from harness.profile import ServerProfile
from harness.sync_preview import offline_upload_preview
from harness.sync_transport import (
    TransportError,
    _pick_snapshot_temp_base,
    apply_local_diff,
    compute_local_diff,
    download_staging,
    dry_run_preview,
    fingerprint_from_known_hosts_line,
    load_local_revision,
    select_pinned_known_hosts,
    snapshot_source,
    upload_staging,
    verify_ssh_key_file,
)


def _make_known_hosts_line(host: str, raw_key: bytes, key_type: str = "ssh-ed25519") -> tuple[str, str]:
    b64_key = base64.b64encode(raw_key).decode("ascii")
    fp_digest = base64.b64encode(hashlib.sha256(raw_key).digest()).decode("ascii").rstrip("=")
    return f"{host} {key_type} {b64_key}", f"SHA256:{fp_digest}"


KEY_BLOB_A = b"test-ed25519-public-key-blob-alpha-0001"
KEY_BLOB_B = b"test-ed25519-public-key-blob-bravo-0002"
KNOWN_LINE_A, FP_A = _make_known_hosts_line("example.invalid", KEY_BLOB_A)
KNOWN_LINE_B, FP_B = _make_known_hosts_line("example.invalid", KEY_BLOB_B)


def make_env(tmp_path: Path):
    work = tmp_path / "workspace"
    work.mkdir(exist_ok=True)
    sessions = tmp_path / "sessions"
    key_file = tmp_path / "id_ed25519_test"
    key_file.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic\n-----END OPENSSH PRIVATE KEY-----\n")
    os.chmod(key_file, 0o600)

    prof = ServerProfile(
        owner_id="owner-1",
        server_id="srv-1",
        host="example.invalid",
        user="worker",
        workspace="/srv/project",
        fingerprint=FP_A,
        key_ref="local-key-1",
        port=2222,
    )
    cfg = Config(
        server=prof,
        workspace=WorkspaceConfig(str(work)),
        session=SessionConfig(str(sessions)),
    )
    return cfg, work, key_file


def test_fingerprint_pinning_and_mismatch_rejection():
    assert fingerprint_from_known_hosts_line(KNOWN_LINE_A) == FP_A
    assert fingerprint_from_known_hosts_line("# comment") is None
    assert fingerprint_from_known_hosts_line("invalid line") is None

    selected = select_pinned_known_hosts([KNOWN_LINE_B, KNOWN_LINE_A], FP_A)
    assert selected == [KNOWN_LINE_A]

    with pytest.raises(TransportError, match="mismatch"):
        select_pinned_known_hosts([KNOWN_LINE_B], FP_A)


def test_ssh_key_file_permissions_enforced(tmp_path: Path):
    _, _, key_file = make_env(tmp_path)
    assert verify_ssh_key_file(key_file) == key_file

    os.chmod(key_file, 0o644)
    with pytest.raises(TransportError, match="0600"):
        verify_ssh_key_file(key_file)

    os.chmod(key_file, 0o600)
    link = tmp_path / "key_link"
    link.symlink_to(key_file)
    with pytest.raises(TransportError, match="regular file"):
        verify_ssh_key_file(link)


def test_dry_run_preview_builds_pinned_rsync_and_parses_itemize(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("print('hi')\n")
    (work / "README.md").write_text("# Readme\n")
    (work / ".env").write_text("SECRET=never-sent\n")

    captured: dict = {}

    def fake_runner(argv, *, input=None, capture_output=False, text=False, timeout=None, check=False):
        captured["argv"] = argv
        captured["input"] = input
        # Verify pinned known_hosts file exists during execution and has mode 0600
        rsh_arg = next(a for a in argv if a.startswith("--rsh="))
        assert "StrictHostKeyChecking=yes" in rsh_arg
        assert "StrictHostKeyChecking=no" not in rsh_arg
        assert "-p 2222" in rsh_arg
        stdout = ">f+++++++++ README.md\n>fcst...... src/app.py\n.d..t...... src/\n"
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    res = dry_run_preview(
        cfg,
        owner_id="owner-1",
        staging_id="stage-01",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=fake_runner,
    )
    assert res.added == ("README.md",)
    assert res.updated == ("src/app.py",)
    assert res.preview.files == ("README.md", "src/app.py")
    assert ".env" not in captured["input"]
    assert "--dry-run" in captured["argv"]


def test_dry_run_rejects_wrong_fingerprint_before_running_rsync(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("x = 1\n")

    called = False

    def fake_runner(*args, **kwargs):
        nonlocal called
        called = True
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    with pytest.raises(TransportError, match="mismatch"):
        dry_run_preview(
            cfg,
            owner_id="owner-1",
            staging_id="stage-01",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_B],
            runner=fake_runner,
        )
    assert not called


def test_upload_staging_writes_revision_and_excludes_harness_staging(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("print('v1')\n")
    (work / "notes.txt").write_text("hello\n")

    calls: list[list[str]] = []

    def fake_runner(argv, *, input=None, **kwargs):
        calls.append(argv)
        assert "--dry-run" not in argv
        assert "--files-from=-" in argv
        return subprocess.CompletedProcess(argv, 0, stdout=">f+++++++++ main.py\n>f+++++++++ notes.txt\n", stderr="")

    rev = upload_staging(
        cfg,
        owner_id="owner-1",
        staging_id="snap-10",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=fake_runner,
        clock=lambda: 1700000000.0,
    )
    assert rev.revision.startswith("rev-snap-10-")
    assert rev.files_count == 2
    assert set(rev.file_hashes) == {"main.py", "notes.txt"}
    assert rev.destination == "worker@example.invalid:/srv/project/staging/snap-10/"

    loaded = load_local_revision(work, "snap-10")
    assert loaded is not None
    assert loaded.revision == rev.revision
    assert loaded.manifest_sha256 == rev.manifest_sha256

    # Ensure `.harness-staging` created by upload_staging is excluded from subsequent previews
    next_preview = offline_upload_preview(cfg, owner_id="owner-1", staging_id="snap-11")
    assert next_preview.files == ("main.py", "notes.txt")


def test_download_diff_and_conflict_preserving_apply(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    # 1. Initial local workspace state at upload time
    (work / "clean_mod.py").write_text("line1\n")
    (work / "both_edited.py").write_text("base\n")
    (work / "untouched.py").write_text("same\n")
    (work / "local_extra.py").write_text("local only\n")

    upload_staging(
        cfg,
        owner_id="owner-1",
        staging_id="snap-20",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
    )

    # 2. Simulate user editing `both_edited.py` locally AFTER upload
    (work / "both_edited.py").write_text("local change by user\n")

    # 3. Simulate `download_staging` populating `.harness-staging/downloads/snap-20`
    def fake_download_runner(argv, **kw):
        staging_target = Path(argv[-1].rstrip("/"))
        (staging_target / "clean_mod.py").write_text("line1\nserver added line2\n")
        (staging_target / "both_edited.py").write_text("remote change by agent\n")
        (staging_target / "untouched.py").write_text("same\n")
        (staging_target / "new_from_agent.py").write_text("brand new file\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    dl = download_staging(
        cfg,
        owner_id="owner-1",
        staging_id="snap-20",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=fake_download_runner,
    )
    assert set(dl.files) == {"both_edited.py", "clean_mod.py", "new_from_agent.py", "untouched.py"}

    # 4. Compute diff
    diff = compute_local_diff(cfg, owner_id="owner-1", staging_id="snap-20")
    assert diff.added == ("new_from_agent.py",)
    assert diff.modified == ("clean_mod.py",)
    assert diff.conflicts == ("both_edited.py",)
    assert diff.unchanged == ("untouched.py",)
    assert diff.local_only == ("local_extra.py",)

    mod_entry = next(e for e in diff.entries if e.path == "clean_mod.py")
    assert "+server added line2" in mod_entry.unified_diff

    # 5. Apply diff: modified & added overwrite/create; conflict keeps local AND writes .conflict-snap-20
    applied = apply_local_diff(cfg, owner_id="owner-1", staging_id="snap-20")
    assert set(applied.applied) == {"clean_mod.py", "new_from_agent.py"}
    assert applied.conflict_copies == ("both_edited.py.conflict-snap-20",)

    assert (work / "clean_mod.py").read_text() == "line1\nserver added line2\n"
    assert (work / "new_from_agent.py").read_text() == "brand new file\n"
    # Local user change is intact!
    assert (work / "both_edited.py").read_text() == "local change by user\n"
    # Remote conflicting version is saved alongside it!
    assert (work / "both_edited.py.conflict-snap-20").read_text() == "remote change by agent\n"
    assert (work / "local_extra.py").read_text() == "local only\n"


def test_download_rejects_symlinks_in_staging(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "a.txt").write_text("ok\n")

    def malicious_download_runner(argv, **kw):
        staging_target = Path(argv[-1].rstrip("/"))
        (staging_target / "escape").symlink_to("/etc/passwd")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(TransportError, match="symlinks"):
        download_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-bad",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=malicious_download_runner,
        )


# --- partial upload: a failed rsync must never record an "uploaded" revision ---------------


def test_partial_upload_failure_is_atomic_and_records_no_revision(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("print('v1')\n")
    calls: list[list[str]] = []

    def failing_runner(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(
            argv, 23, stdout=">f+++++++++ main.py\n", stderr="rsync: connection unexpectedly closed",
        )

    with pytest.raises(TransportError, match="code 23"):
        upload_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-fail",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=failing_runner,
        )
    assert len(calls) == 1
    # No workspace_revision is published for a transfer that never completed.
    assert load_local_revision(work, "snap-fail") is None
    assert not (work / ".harness-staging" / "revisions" / "snap-fail.json").exists()


# --- integrity: the snapshot under transfer is re-hashed, not trusted from the preview ------


def test_upload_detects_source_mutation_during_transfer(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    target = work / "main.py"
    target.write_text("print('v1')\n")

    def mutating_runner(argv, **kwargs):
        target.write_text("print('edited while uploading')\n")
        return subprocess.CompletedProcess(argv, 0, stdout=">f+++++++++ main.py\n", stderr="")

    with pytest.raises(TransportError, match="changed during upload"):
        upload_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-mut",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=mutating_runner,
        )
    assert load_local_revision(work, "snap-mut") is None


def test_snapshot_private_copy_tamper_is_detected(tmp_path: Path):
    cfg, work, _key_file = make_env(tmp_path)
    (work / "src").mkdir()
    (work / "src" / "app.py").write_text("print('hi')\n")
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="snap-src")
    try:
        snap.verify_intact()  # a pristine private copy is accepted
        (snap.directory / "src" / "app.py").write_text("evil replacement\n")
        with pytest.raises(TransportError, match="no longer intact"):
            snap.verify_intact()
    finally:
        snap.cleanup()


# --- download: atomic publish, and a failed transfer keeps the previous good tree ----------


def test_failed_re_download_preserves_previous_good_staging(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("print('v1')\n")

    def good_runner(argv, **kwargs):
        target = Path(argv[-1].rstrip("/"))
        (target / "result.txt").write_text("good\n")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    first = download_staging(
        cfg,
        owner_id="owner-1",
        staging_id="snap-atomic",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=good_runner,
    )
    final = Path(first.local_staging_dir)
    assert (final / "result.txt").read_text() == "good\n"

    def failing_runner(argv, **kwargs):
        target = Path(argv[-1].rstrip("/"))
        (target / "result.txt").write_text("partial\n")
        (target / "half.txt").write_text("incomplete\n")
        return subprocess.CompletedProcess(argv, 12, stdout="", stderr="rsync: connection unexpectedly closed")

    with pytest.raises(TransportError, match="code 12"):
        download_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-atomic",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=failing_runner,
        )
    # The previously published tree is intact; no partial bytes or half files leaked into it.
    assert (final / "result.txt").read_text() == "good\n"
    assert not (final / "half.txt").exists()
    incoming = work / ".harness-staging" / "incoming"
    assert not incoming.exists() or not any(incoming.iterdir())


def test_failed_first_download_publishes_nothing(tmp_path: Path):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("x = 1\n")

    def failing_runner(argv, **kwargs):
        target = Path(argv[-1].rstrip("/"))
        (target / "half.txt").write_text("incomplete\n")
        return subprocess.CompletedProcess(argv, 12, stdout="", stderr="boom")

    with pytest.raises(TransportError, match="code 12"):
        download_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-none",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=failing_runner,
        )
    assert not (work / ".harness-staging" / "downloads" / "snap-none").exists()


def test_revision_publish_failure_records_nothing_and_leaves_no_temp(tmp_path: Path, monkeypatch):
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("print('v1')\n")
    real_replace = os.replace

    def failing_replace(src, dst):
        if Path(dst).name == "snap-rev-fail.json":
            raise OSError("simulated revision publish failure")
        return real_replace(src, dst)

    monkeypatch.setattr(sync_transport.os, "replace", failing_replace)
    with pytest.raises(TransportError, match="publish workspace revision"):
        upload_staging(
            cfg,
            owner_id="owner-1",
            staging_id="snap-rev-fail",
            key_resolver=lambda ref: key_file,
            known_hosts_lines=[KNOWN_LINE_A],
            runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
        )
    assert load_local_revision(work, "snap-rev-fail") is None
    revisions = work / ".harness-staging" / "revisions"
    assert not revisions.exists() or not any(p.suffix == ".tmp" for p in revisions.iterdir())


def test_download_publish_rename_failure_restores_previous_tree(tmp_path: Path, monkeypatch):
    final = tmp_path / "downloads" / "snap"
    final.mkdir(parents=True)
    (final / "good.txt").write_text("good\n")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "new.txt").write_text("new\n")
    real_rename = sync_transport._atomic_rename

    def failing_incoming_rename(src_fd, src, dst_fd, dst, flags):
        if Path(src) == incoming:
            raise OSError("simulated final rename failure")
        return real_rename(src_fd, src, dst_fd, dst, flags)

    monkeypatch.setattr(sync_transport, "_atomic_rename", failing_incoming_rename)
    with pytest.raises(OSError, match="simulated final rename failure"):
        sync_transport._publish_download_tree(final, incoming)
    # The old published tree is back in place; no partial/new bytes were exposed and no backup remains.
    assert (final / "good.txt").read_text() == "good\n"
    assert not (final / "new.txt").exists()
    assert not list(final.parent.glob(".snap.previous-*"))
    assert (incoming / "new.txt").read_text() == "new\n"


def test_re_download_keeps_previous_tree_visible_at_atomic_boundary(tmp_path: Path, monkeypatch):
    final = tmp_path / "downloads" / "snap"
    final.mkdir(parents=True)
    (final / "old.txt").write_text("old\n")
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    (incoming / "new.txt").write_text("new\n")
    real_rename = sync_transport._atomic_rename
    real_replace = os.replace

    def exchange(src_fd, src, dst_fd, dst, flags):
        assert flags == 2
        assert (final / "old.txt").read_text() == "old\n"
        real_rename(src_fd, src, dst_fd, dst, flags)
        assert (final / "new.txt").read_text() == "new\n"
        assert (incoming / "old.txt").read_text() == "old\n"

    def replace(src, dst):
        real_replace(src, dst)
        assert final.is_dir(), "readers must never see a gap at the published path"

    monkeypatch.setattr(sync_transport, "_atomic_rename", exchange)
    monkeypatch.setattr(sync_transport.os, "replace", replace)
    sync_transport._publish_download_tree(final, incoming)
    assert sorted(p.name for p in final.iterdir()) == ["new.txt"]


def test_verified_download_publication_refuses_nonatomic_fallback(tmp_path: Path, monkeypatch):
    incoming = tmp_path / "incoming"
    incoming.mkdir()
    final = tmp_path / "downloads" / "snap"

    def unavailable():
        raise TransportError("renameat2 unavailable")

    monkeypatch.setattr(sync_transport, "_require_atomic_rename", unavailable)
    with pytest.raises(TransportError, match="atomic download publication"):
        sync_transport._publish_new_download_tree(final, incoming)
    assert incoming.is_dir()
    assert not final.exists()


# --- snapshot temp base selection (ENOSPC hardening) -------------------------------------


def test_pick_snapshot_temp_base_skips_unusable_and_falls_back(tmp_path: Path, monkeypatch):
    good = tmp_path / "good"
    good.mkdir()
    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("x")

    # An unusable first candidate is skipped in favour of a writable directory.
    assert _pick_snapshot_temp_base([not_a_dir, good], min_free=1) == good

    # When no candidate reports enough free space, fall back to the first deterministically.
    monkeypatch.setattr(sync_transport.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    assert _pick_snapshot_temp_base([good, not_a_dir], min_free=1) == good
    assert _pick_snapshot_temp_base([], min_free=1) == Path(sync_transport.tempfile.gettempdir())


def test_transport_scratch_dirs_use_enospc_aware_temp_base(tmp_path: Path, monkeypatch):
    """The pinned-SSH scratch dirs must not land on a full default tmpfs.

    A full ``/tmp`` is exactly the condition that broke the loopback probe in this session;
    every scratch ``mkdtemp`` in the transport path now goes through the same roomy-base
    selector already used by ``snapshot_source``.
    """
    cfg, work, key_file = make_env(tmp_path)
    (work / "main.py").write_text("print('v1')\n")
    roomy = tmp_path / "roomy"
    roomy.mkdir()
    seen: list[object] = []
    real_mkdtemp = sync_transport.tempfile.mkdtemp

    def recording_mkdtemp(*args, **kwargs):
        seen.append(kwargs.get("dir"))
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(sync_transport, "_pick_snapshot_temp_base", lambda *a, **kw: roomy)
    monkeypatch.setattr(sync_transport.tempfile, "mkdtemp", recording_mkdtemp)

    upload_staging(
        cfg,
        owner_id="owner-1",
        staging_id="scratch-base",
        key_resolver=lambda ref: key_file,
        known_hosts_lines=[KNOWN_LINE_A],
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="", stderr=""),
    )
    assert roomy in seen, f"no scratch mkdtemp used the roomy base: {seen}"
