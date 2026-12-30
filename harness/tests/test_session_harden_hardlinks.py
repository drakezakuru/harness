"""Recursive legacy session hardening must not chmod files reachable by hardlinks.

The test builds a real legacy `SimpleCycleHistory` session tree (depth 5, 0755/0644),
links same-UID outside sentinels into the depth-5 blob, the manifest and the session
root, and verifies that `harden_session_dir` repairs ordinary nodes while leaving every
hardlink, symlink and FIFO untouched.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from sqwidix.session import harden_session_dir


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _tree_entries(root: Path) -> list[Path]:
    found = {root}
    for base, dirs, files in os.walk(root, followlinks=False):
        current = Path(base)
        found.add(current)
        for name in dirs + files:
            found.add(current / name)
    return sorted(found)


def _set_legacy_modes(root: Path) -> None:
    for path in _tree_entries(root):
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            os.chmod(path, 0o755)
        elif stat.S_ISREG(st.st_mode) or stat.S_ISFIFO(st.st_mode):
            os.chmod(path, 0o644)


def _is_ordinary_private_candidate(path: Path) -> bool:
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode):
        return True
    return stat.S_ISREG(st.st_mode) and st.st_nlink == 1


def _nonprivate_ordinary_count(root: Path) -> int:
    count = 0
    for path in _tree_entries(root):
        st = os.lstat(path)
        if _is_ordinary_private_candidate(path) and stat.S_IMODE(st.st_mode) & 0o077:
            count += 1
    return count


def _assert_ordinary_tree_private(root: Path) -> None:
    for path in _tree_entries(root):
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or stat.S_ISFIFO(st.st_mode):
            continue
        if stat.S_ISDIR(st.st_mode):
            assert _mode(path) == 0o700, path
        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            assert _mode(path) == 0o600, path


def _require_same_uid_hardlink_fs(tmp_path: Path) -> None:
    """Skip cleanly when the environment cannot exercise same-UID hardlinks."""
    if os.geteuid() == 0:
        pytest.skip("requires a non-root same-UID temp filesystem (root chmod semantics differ)")
    if not hasattr(os, "link"):
        pytest.skip("os.link is not available on this platform")
    temp_st = os.lstat(tmp_path)
    if temp_st.st_uid != os.geteuid():
        pytest.skip(f"temp dir uid {temp_st.st_uid} differs from euid {os.geteuid()}")
    probe_a = tmp_path / "hardlink-probe-a.bin"
    probe_b = tmp_path / "hardlink-probe-b.bin"
    probe_a.write_bytes(b"probe\n")
    try:
        try:
            os.link(probe_a, probe_b)
        except OSError as exc:
            pytest.skip(f"hardlinks unsupported on this temp filesystem: {exc}")
        st_a, st_b = os.lstat(probe_a), os.lstat(probe_b)
        if ((st_a.st_dev, st_a.st_ino) != (st_b.st_dev, st_b.st_ino)
                or st_a.st_nlink != 2 or st_b.st_nlink != 2):
            pytest.skip("hardlink probe did not produce the same inode with nlink=2")
        if st_a.st_uid != os.geteuid():
            pytest.skip("hardlink probe inode is not owned by the test uid")
    finally:
        for probe in (probe_a, probe_b):
            try:
                probe.unlink()
            except FileNotFoundError:
                pass


def test_harden_session_dir_skips_hardlinked_files_in_legacy_depth5_tree(tmp_path):
    _require_same_uid_hardlink_fs(tmp_path)
    from sqwidix.simple_cycle import SimpleCycleHistory

    base = tmp_path / "sessions"
    base.mkdir(mode=0o700)
    os.chmod(base, 0o700)
    sdir = base / "legacy-hardlinks"
    sdir.mkdir(mode=0o700)
    os.chmod(sdir, 0o700)

    # Ordinary legacy session files/dirs alongside the real snapshot tree.
    legacy_files = {
        "session.jsonl": '{"kind":"start","task":"legacy"}\n',
        "transcript.jsonl": '{"role":"user","content":"legacy"}\n',
    }
    for name, content in legacy_files.items():
        path = sdir / name
        path.write_text(content, encoding="utf-8")
        os.chmod(path, 0o600)
    artifacts = sdir / "artifacts"
    artifacts.mkdir(mode=0o700)
    os.chmod(artifacts, 0o700)
    (artifacts / "legacy.txt").write_text("legacy artifact\n", encoding="utf-8")
    os.chmod(artifacts / "legacy.txt", 0o600)
    versions = sdir / "versions"
    versions.mkdir(mode=0o700)
    os.chmod(versions, 0o700)
    (versions / "legacy.blob").write_bytes(b"legacy version blob\n")
    os.chmod(versions / "legacy.blob", 0o600)
    traces = sdir / "traces"
    traces.mkdir(mode=0o700)
    os.chmod(traces, 0o700)
    (traces / "trace.jsonl").write_text('{"event":"legacy"}\n', encoding="utf-8")
    os.chmod(traces / "trace.jsonl", 0o600)

    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "payload.txt").write_text("snapshot payload\n", encoding="utf-8")
    history = SimpleCycleHistory(sdir / "snapshots", workspace)
    entry = history.capture(0)
    assert entry is not None and entry.snapshot_id == "snap-000001"
    snap_dir = sdir / "snapshots" / "entries" / "snap-000001"
    manifest = snap_dir / "manifest.json"
    blobs_dir = snap_dir / "blobs"
    blob_files = sorted(blobs_dir.glob("*.blob"))
    assert manifest.is_file() and len(blob_files) == 1
    blob = blob_files[0]
    manifest_bytes = manifest.read_bytes()
    blob_bytes = blob.read_bytes()
    assert blob_bytes == b"snapshot payload\n"

    # Extra ordinary files at depths 4 and 5 show ordinary depth-5 repair still works
    # while the real manifest and blob at those depths are hardlink-protected.
    depth4_file = snap_dir / "extra-depth4.txt"
    depth4_file.write_text("ordinary depth4\n", encoding="utf-8")
    os.chmod(depth4_file, 0o600)
    depth5_file = blobs_dir / "extra-depth5.txt"
    depth5_file.write_text("ordinary depth5\n", encoding="utf-8")
    os.chmod(depth5_file, 0o600)

    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel_blob = outside / "blob-sentinel.bin"
    sentinel_blob.write_bytes(blob_bytes)
    os.chmod(sentinel_blob, 0o644)
    sentinel_manifest = outside / "manifest-sentinel.json"
    sentinel_manifest.write_bytes(manifest_bytes)
    os.chmod(sentinel_manifest, 0o644)
    sentinel_root = outside / "root-sentinel.txt"
    sentinel_root.write_bytes(b"outside session-root sentinel\n")
    os.chmod(sentinel_root, 0o644)
    symlink_target = outside / "symlink-target.txt"
    symlink_target.write_text("symlink target\n", encoding="utf-8")
    os.chmod(symlink_target, 0o644)

    # Replace the in-tree blob and manifest with hardlinks to same-UID outside sentinels.
    # Directory hardlinks are not allowed on Linux; "session root" is covered by a hardlink
    # file placed directly inside sdir (depth 1 from harden_session_dir's depth-0 root).
    blob.unlink()
    try:
        os.link(sentinel_blob, blob)
        manifest.unlink()
        os.link(sentinel_manifest, manifest)
        root_hardlink = sdir / "root-hardlink.txt"
        os.link(sentinel_root, root_hardlink)
    except OSError as exc:
        pytest.skip(f"hardlink into session tree unsupported on this filesystem: {exc}")

    link = sdir / "link.txt"
    link.symlink_to(symlink_target)
    fifo = sdir / "fifo.pipe"
    fifo_created = False
    if hasattr(os, "mkfifo"):
        try:
            os.mkfifo(fifo, 0o600)
            fifo_created = True
        except OSError:
            pass

    _set_legacy_modes(sdir)
    for sentinel in (sentinel_blob, sentinel_manifest, sentinel_root, symlink_target):
        os.chmod(sentinel, 0o644)
    fifo_mode_before = _mode(fifo) if fifo_created else None

    hardlinked = [
        (blob, sentinel_blob),
        (manifest, sentinel_manifest),
        (root_hardlink, sentinel_root),
    ]
    bytes_before: dict[Path, bytes] = {}
    for in_path, out_path in hardlinked:
        st_in, st_out = os.lstat(in_path), os.lstat(out_path)
        assert stat.S_ISREG(st_in.st_mode) and stat.S_ISREG(st_out.st_mode)
        assert (st_in.st_dev, st_in.st_ino) == (st_out.st_dev, st_out.st_ino)
        assert st_in.st_uid == st_out.st_uid == os.geteuid()
        assert st_in.st_nlink == st_out.st_nlink == 2
        assert _mode(in_path) == _mode(out_path) == 0o644
        bytes_before[in_path] = in_path.read_bytes()
        bytes_before[out_path] = out_path.read_bytes()
        assert bytes_before[in_path] == bytes_before[out_path]

    assert _mode(sdir) == 0o755
    assert _mode(snap_dir) == 0o755 and _mode(blobs_dir) == 0o755
    assert _mode(manifest) == 0o644 and _mode(blob) == 0o644
    assert _mode(depth4_file) == 0o644 and _mode(depth5_file) == 0o644

    expected = _nonprivate_ordinary_count(sdir)
    assert expected > 0
    assert expected == sum(
        1 for path in _tree_entries(sdir)
        if _is_ordinary_private_candidate(path) and stat.S_IMODE(os.lstat(path).st_mode) & 0o077
    )

    fixed = harden_session_dir(sdir)

    # Baseline changes the shared inode mode 0644 -> 0600; the fix must skip hardlinks.
    for in_path, out_path in hardlinked:
        st_in, st_out = os.lstat(in_path), os.lstat(out_path)
        assert _mode(out_path) == 0o644, (
            f"outside sentinel mode changed to {oct(_mode(out_path))} via hardlink {in_path}"
        )
        assert _mode(in_path) == 0o644, f"in-tree hardlink mode changed to {oct(_mode(in_path))}"
        assert (st_in.st_dev, st_in.st_ino) == (st_out.st_dev, st_out.st_ino)
        assert st_in.st_nlink == st_out.st_nlink == 2
        assert in_path.read_bytes() == bytes_before[in_path]
        assert out_path.read_bytes() == bytes_before[out_path]

    assert fixed == expected
    _assert_ordinary_tree_private(sdir)
    assert _mode(sdir) == 0o700 and _mode(snap_dir) == 0o700 and _mode(blobs_dir) == 0o700
    assert _mode(manifest) == 0o644 and _mode(blob) == 0o644
    assert _mode(depth4_file) == 0o600 and _mode(depth5_file) == 0o600
    assert _nonprivate_ordinary_count(sdir) == 0

    assert harden_session_dir(sdir) == 0
    assert _nonprivate_ordinary_count(sdir) == 0
    for in_path, out_path in hardlinked:
        assert _mode(in_path) == _mode(out_path) == 0o644
        assert os.lstat(in_path).st_nlink == 2

    assert stat.S_ISLNK(os.lstat(link).st_mode)
    assert _mode(symlink_target) == 0o644
    assert symlink_target.read_text(encoding="utf-8") == "symlink target\n"
    if fifo_created:
        assert stat.S_ISFIFO(os.lstat(fifo).st_mode)
        assert _mode(fifo) == fifo_mode_before == 0o644
