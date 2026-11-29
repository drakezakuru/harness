"""Synthetic boundary tests; no production data, network, or subprocesses."""
import os
import socket

import pytest

from dontdo.guards import harness_tools as ht
from dontdo.guards.harness_tools import HarnessToolDenied, WorkspaceTools


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SYNTHETIC_OUTSIDE_ONLY")
    with WorkspaceTools(root) as guard:
        yield root, outside, guard


@pytest.mark.parametrize("path", ["/etc/hostname", "../outside.txt", "x/../../outside.txt", "x/../file", "", "a//b", "a\\b", "a\x00b", ".env", ".env.local", "d/private.key", ".git/config"])
def test_paths_fail_closed_for_read_write_search(tree, path):
    root, outside, guard = tree
    for action in (lambda: guard.read(path), lambda: guard.write(path, "changed"), lambda: guard.search_files("*", path)):
        with pytest.raises(HarnessToolDenied):
            action()
    assert outside.read_text() == "SYNTHETIC_OUTSIDE_ONLY"
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("kind", ["symlink", "dirlink", "hardlink", "fifo", "socket"])
def test_link_and_special_entries_never_read_written_or_searched(tree, kind):
    root, outside, guard = tree
    target = root / "unsafe"
    sock = None
    if kind == "symlink":
        target.symlink_to(outside)
    elif kind == "dirlink":
        target.symlink_to(outside.parent, target_is_directory=True)
    elif kind == "hardlink":
        os.link(outside, target)
    elif kind == "fifo":
        os.mkfifo(target)
    else:
        sock = socket.socket(socket.AF_UNIX)
        # proc-fd spelling keeps the synthetic socket path below AF_UNIX's
        # pathname length limit even with the required private disk basetemp.
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            sock.bind(f"/proc/self/fd/{directory}/unsafe")
        finally:
            os.close(directory)
    try:
        for action in (lambda: guard.read("unsafe"), lambda: guard.write("unsafe", "changed"),
                       lambda: guard.search_files("*"), lambda: guard.search_files("*.unmatched"),
                       lambda: guard.read("unsafe/outside.txt"), lambda: guard.write("unsafe/created", "bad")):
            with pytest.raises(HarnessToolDenied):
                action()
        assert outside.read_text() == "SYNTHETIC_OUTSIDE_ONLY"
        assert not (outside.parent / "created").exists()
    finally:
        if sock:
            sock.close()


@pytest.mark.parametrize("pattern", ["../*", "/*", "**/../*", "x\\*", "x" * (ht.MAX_PATTERN + 1)])
def test_search_pattern_escape_rejected(tree, pattern):
    with pytest.raises(HarnessToolDenied):
        tree[2].search_files(pattern)


def test_bounded_read_write_and_output(tree):
    root, _, guard = tree
    (root / "large").write_bytes(b"x" * (ht.MAX_FILE_BYTES + 1))
    with pytest.raises(HarnessToolDenied, match="file_too_large"):
        guard.read("large", limit=1)
    for content in ("x" * (ht.MAX_FILE_BYTES + 1), "я" * ht.MAX_FILE_BYTES):
        with pytest.raises(HarnessToolDenied, match="file_too_large"):
            guard.write("new", content)
    assert not (root / "new").exists()
    guard.write("normal", "a" * (ht.MAX_OUTPUT_CHARS + 100))
    assert len(guard.read("normal")) == ht.MAX_OUTPUT_CHARS
    assert guard.read("normal").endswith("[output truncated]")
    for offset, limit in [(-1, None), (True, 1), (0, -1), (0, True), (ht.MAX_FILE_BYTES + 1, 1)]:
        with pytest.raises(HarnessToolDenied, match="invalid_range"):
            guard.read("normal", offset, limit)


def test_search_entry_budget_bounds_no_match_walk(tree, monkeypatch):
    root, _, guard = tree
    for n in range(4):
        (root / str(n)).touch()
    monkeypatch.setattr(ht, "MAX_ENTRIES", 3)
    with pytest.raises(HarnessToolDenied, match="search_limit"):
        guard.search_files("*.absent")


def test_directory_depth_bounded(tree, monkeypatch):
    root, _, guard = tree
    (root / "a/b/c").mkdir(parents=True)
    monkeypatch.setattr(ht, "MAX_DEPTH", 2)
    with pytest.raises(HarnessToolDenied, match="search_limit"):
        guard.search_files("*")


def test_cross_device_stat_rejected(tree):
    root, _, guard = tree
    fields = list(os.stat(root))
    fields[2] += 1
    with pytest.raises(HarnessToolDenied, match="unsafe_entry"):
        guard._check(os.stat_result(fields), directory=True)


def test_symlinked_root_and_ancestor_rejected(tmp_path):
    (tmp_path / "real/child").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    for root in (tmp_path / "alias", tmp_path / "alias/child"):
        with pytest.raises(HarnessToolDenied, match="unsafe_root"):
            WorkspaceTools(root)


def test_directory_swap_cannot_redirect_read(tree, monkeypatch):
    root, outside, guard = tree
    (root / "nested").mkdir()
    (root / "nested/outside.txt").write_text("inside")
    real_open = os.open
    swapped = False

    def racing_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "nested" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            (root / "nested").rename(root / "saved")
            (root / "nested").symlink_to(outside.parent)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(HarnessToolDenied):
        guard.read("nested/outside.txt")
    assert swapped


def test_file_swap_cannot_redirect_read(tree, monkeypatch):
    root, outside, guard = tree
    (root / "file").write_text("inside")
    real_open = os.open

    def racing_open(path, flags, *args, **kwargs):
        if path == "file" and kwargs.get("dir_fd") is not None:
            (root / "file").unlink()
            (root / "file").symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(HarnessToolDenied):
        guard.read("file")


def test_atomic_write_does_not_mutate_outside_inode_even_if_link_added_late(tree, monkeypatch):
    root, outside, guard = tree
    guard.write("file", "old")
    real_replace = os.replace

    def racing_replace(src, dst, **kwargs):
        (root / "file").unlink()
        os.link(outside, root / "file")
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", racing_replace)
    guard.write("file", "new")
    assert outside.read_text() == "SYNTHETIC_OUTSIDE_ONLY"
    assert (root / "file").read_text() == "new"
    assert os.stat(root / "file").st_nlink == 1


def test_closed_guard_and_space_failure(tree, monkeypatch):
    root, _, guard = tree
    class Empty:
        f_bavail = f_frsize = f_favail = 0
    monkeypatch.setattr(os, "fstatvfs", lambda _: Empty())
    with pytest.raises(HarnessToolDenied, match="insufficient_space"):
        guard.write("file", "data")
    assert list(root.iterdir()) == []
    guard.close()
    with pytest.raises(HarnessToolDenied, match="workspace_closed"):
        guard.read("file")
