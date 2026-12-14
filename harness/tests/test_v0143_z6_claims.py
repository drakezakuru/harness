import os
import stat

import pytest

from sqwidix.file_claims import FileClaimStore
from sqwidix.git_guard import check_git_command, is_mutating, parse_git_argv


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    return FileClaimStore(tmp_path / "state", clock=clock), clock, tmp_path


def test_soft_conflict_and_force(env):
    store, _, tp = env
    f = tp / "a.py"
    assert store.claim(f, "w1", "tab1").granted
    r = store.claim(f, "w2", "tab2")
    assert not r.granted and r.conflict.worker_id == "w1" and "claimed by" in r.warning
    assert store.check(f, "w2", "tab2").worker_id == "w1"
    assert store.claim(f, "w1", "tab1").granted  # own re-claim
    assert store.claim(f, "w3", "tab3", force=True).granted
    assert store.list_claims()[0].worker_id == "w3"


def test_same_tab_no_warning(env):
    store, _, tp = env
    store.claim(tp / "a", "w1", "tab1")
    assert store.claim(tp / "a", "w2", "tab1").granted


def test_timeout_and_release(env):
    store, clock, tp = env
    store.claim(tp / "a", "w1", "t1", timeout_s=10)
    clock.t += 11
    assert store.check(tp / "a", "w2", "t2") is None
    store.claim(tp / "b", "w1", "t1")
    store.claim(tp / "c", "w1", "t1")
    assert not store.release(tp / "b", "w2")
    assert store.release(tp / "b", "w1")
    assert store.release_worker("w1") == 1
    assert store.list_claims() == []


def test_dead_owner_pruned(tmp_path):
    clock = Clock()
    store = FileClaimStore(tmp_path / "s", clock=clock, pid_alive=lambda p, s: False)
    store.claim(tmp_path / "a", "w1", "t1")
    assert store.list_claims() == []


def test_files_private_and_owner(env):
    store, _, tp = env
    store.claim(tp / "a", "w1", "t1")
    root = tp / "state"
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700
    files = list((root / "claims").glob("*.json"))
    assert len(files) == 1 and stat.S_IMODE(os.stat(files[0]).st_mode) == 0o600
    c = store.list_claims()[0]
    assert c.pid == os.getpid()


def test_invalid_args(env):
    store, _, tp = env
    with pytest.raises(ValueError):
        store.claim(tp / "a", "../x", "t")
    with pytest.raises(ValueError):
        store.claim(tp / "a", "w", "t", timeout_s=0)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "commit", "-m", "x"], ["stash"], ["stash", "push"], ["stash", "pop"], ["restore", "f"],
        ["checkout", "-b", "n"], ["switch", "main"], ["reset", "--hard"], ["rebase", "main"],
        ["merge", "x"], ["cherry-pick", "abc"], ["clean", "-fd"], ["git", "-C", "/r", "--no-pager", "commit"],
        ["git", "-c", "a=b", "reset"],
    ],
)
def test_mutating(argv):
    assert is_mutating(argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["git", "status"], ["git", "log", "-3"], ["git", "diff"], ["git", "show", "HEAD"], ["git", "stash", "list"],
        ["git", "stash", "show"], ["git", "clean", "-n"], ["git", "clean", "--dry-run", "-d"], ["git", "branch"],
        ["git"], [],
    ],
)
def test_readonly(argv):
    assert not is_mutating(argv)


def test_parse_dash_c():
    assert parse_git_argv(["git", "-C", "sub", "commit"]).directory == "sub"


def test_guard_blocks_only_others_same_dir(env):
    store, clock, tp = env
    repo = tp / "repo"
    repo.mkdir()
    store.begin_step("w1", "t1", repo, timeout_s=60)
    d = check_git_command(store, ["git", "commit", "-m", "x"], repo, "w2")
    assert not d.allowed and d.blocked_by == "w1"
    assert check_git_command(store, ["git", "status"], repo, "w2").allowed
    assert check_git_command(store, ["git", "commit"], repo, "w1").allowed
    assert check_git_command(store, ["git", "commit"], tp, "w2").allowed
    assert not check_git_command(store, ["git", "-C", "repo", "reset"], tp, "w2").allowed
    clock.t += 61
    assert check_git_command(store, ["git", "commit"], repo, "w2").allowed


def test_end_step_releases(env):
    store, _, tp = env
    store.begin_step("w1", "t1", tp)
    store.claim(tp / "f", "w1", "t1")
    store.end_step("w1")
    assert store.active_steps() == [] and store.list_claims() == []
