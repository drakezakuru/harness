import os

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.paths import open_regular_file, safe_relative_name


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "safe/../escape",
        "/etc/passwd",
        "C:/outside",
        "safe\\outside",
        "safe\x00name",
        "safe\nname",
        "safe//name",
        "./name",
        "name/",
        "a" * 256,
        "ｅ.txt",
        "e\u0301.txt",
    ],
)
def test_relative_name_rejects_traversal_and_ambiguous_names(name):
    with pytest.raises(GuardViolation):
        safe_relative_name(name)


def test_relative_name_accepts_normalized_nested_name():
    assert safe_relative_name("notes/отчёт.txt") == "notes/отчёт.txt"


def test_open_regular_file_reads_inside_root_without_following_symlinks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "inside.txt").write_text("safe", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("private", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = open_regular_file(root_fd, "inside.txt")
        try:
            assert os.read(fd, 20) == b"safe"
        finally:
            os.close(fd)
        with pytest.raises(GuardViolation):
            open_regular_file(root_fd, "link.txt")
    finally:
        os.close(root_fd)


def test_parent_symlink_swap_before_open_is_rejected(tmp_path, monkeypatch):
    import dontdo.guards.paths as paths

    root = tmp_path / "root"
    (root / "parent").mkdir(parents=True)
    (root / "parent" / "data.txt").write_text("inside", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("outside", encoding="utf-8")
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    real_open = paths.os.open
    swapped = False

    def swap_then_open(path, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if path == "parent" and dir_fd is not None and not swapped:
            os.rename(root / "parent", root / "detached")
            os.symlink(outside, root / "parent")
            swapped = True
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(paths.os, "open", swap_then_open)
    try:
        with pytest.raises(GuardViolation):
            open_regular_file(root_fd, "parent/data.txt")
    finally:
        os.close(root_fd)
