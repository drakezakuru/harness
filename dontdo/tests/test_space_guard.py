import pytest

from dontdo.guards.base import GuardViolation
from dontdo.guards.space import FsStat, require_free_space


def stat(free_bytes: int, free_inodes: int = 1000):
    return lambda _path: FsStat(free_bytes, free_inodes)


def test_enough_space_passes_and_missing_path_uses_nearest_parent(tmp_path):
    require_free_space(tmp_path / "not" / "yet", need_bytes=100, need_inodes=10, stat=stat(1000))


@pytest.mark.parametrize(
    "free_bytes, free_inodes, reserve",
    [(99, 1000, 0), (1000, 9, 0), (150, 1000, 100), (0, 0, 0)],
)
def test_shortage_of_bytes_inodes_or_reserve_refuses_before_writing(tmp_path, free_bytes, free_inodes, reserve):
    with pytest.raises(GuardViolation) as caught:
        require_free_space(tmp_path, need_bytes=100, need_inodes=10, reserve_bytes=reserve, stat=stat(free_bytes, free_inodes))
    assert caught.value.rule == "B28" and caught.value.code == "resource_wait"


def test_filesystem_without_inode_accounting_skips_only_the_inode_check(tmp_path):
    untracked = lambda _p: FsStat(free_bytes=1000, free_inodes=0, inodes_tracked=False)  # noqa: E731
    require_free_space(tmp_path, need_bytes=100, need_inodes=10, stat=untracked)
    with pytest.raises(GuardViolation):
        require_free_space(tmp_path, need_bytes=5000, need_inodes=10, stat=untracked)


def test_real_statvfs_works_on_an_existing_directory(tmp_path):
    require_free_space(tmp_path, need_bytes=1, need_inodes=1)
