from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.rollback import (
    assert_allowed_paths,
    assert_free_space,
    assert_honest_receipt,
    assert_snapshot_path,
)


def test_allowlist_rejects_traversal_and_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "agent"
    root.mkdir()
    outside = tmp_path / "owner.txt"
    outside.write_text("owner", encoding="utf-8")
    (root / "escape").symlink_to(outside)

    with pytest.raises(GuardViolation):
        assert_allowed_paths(root, ("../owner.txt",), ("../owner.txt",))
    with pytest.raises(GuardViolation):
        assert_allowed_paths(root, ("escape",), ("escape",))


def test_snapshot_path_rejects_traversal_and_symlink_components(tmp_path: Path) -> None:
    actual = tmp_path / "actual"
    (actual / "nested").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)

    with pytest.raises(GuardViolation):
        assert_snapshot_path(alias / "nested", kind="directory")
    with pytest.raises(GuardViolation):
        assert_snapshot_path(actual / ".." / "outside", kind="directory")


def test_capacity_requires_bytes_and_inodes(tmp_path: Path) -> None:
    def enough(_path: Path) -> SimpleNamespace:
        return SimpleNamespace(f_bavail=2, f_frsize=4096, f_favail=2)

    assert_free_space(tmp_path, required_bytes=4096, required_inodes=2, statvfs=enough)

    def too_small(_path: Path) -> SimpleNamespace:
        return SimpleNamespace(f_bavail=1, f_frsize=4096, f_favail=1)

    with pytest.raises(GuardViolation) as exc:
        assert_free_space(tmp_path, required_bytes=4097, required_inodes=1, statvfs=too_small)
    assert exc.value.code == "resource_wait"
    with pytest.raises(GuardViolation):
        assert_free_space(tmp_path, required_bytes=0, required_inodes=2, statvfs=too_small)


def test_partial_or_unreverted_effect_cannot_be_called_reverted() -> None:
    assert_honest_receipt(state="partial", skipped_domains=("config",), unreverted_effect_ids=())
    with pytest.raises(GuardViolation):
        assert_honest_receipt(state="reverted", skipped_domains=("config",), unreverted_effect_ids=())
    with pytest.raises(GuardViolation):
        assert_honest_receipt(
            state="reverted", skipped_domains=(), unreverted_effect_ids=("effect",)
        )
