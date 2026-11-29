"""a14-git-copy: контур задачи — ветка job/<id>, branch+diff_stat, dirty_tree."""

import subprocess

import pytest

from swarmdeck.services import roy_files, roy_git_copy


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    (path / "a.txt").write_text("base\n")
    git(path, "add", "a.txt")
    git(path, "commit", "-m", "base")
    return path


def test_prepare_uses_job_branch(repo, tmp_path, monkeypatch):
    monkeypatch.delenv(roy_git_copy.BRANCH_PREFIX_ENV, raising=False)
    copy = roy_git_copy.prepare(repo, "job-a", copy_root=tmp_path / "copies")
    assert copy.branch == "job/job-a"
    assert git(repo, "rev-parse", "--verify", "refs/heads/job/job-a").stdout.strip()


def test_env_prefix_override(repo, tmp_path, monkeypatch):
    monkeypatch.setenv(roy_git_copy.BRANCH_PREFIX_ENV, "roy")
    copy = roy_git_copy.prepare(repo, "job-b", copy_root=tmp_path / "copies")
    assert copy.branch == "roy/job-b"


def test_repeat_does_not_break_copy(repo, tmp_path):
    first = roy_git_copy.prepare(repo, "job-c", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(first, "wip.txt", "in progress\n")

    second = roy_git_copy.prepare(repo, "job-c", copy_root=tmp_path / "copies")

    assert second.path == first.path and second.branch == first.branch == "job/job-c"
    assert (tmp_path / "copies" / "job-c" / "wip.txt").read_text() == "in progress\n"


def test_finish_returns_branch_and_diff_stat(repo, tmp_path):
    copy = roy_git_copy.prepare(repo, "job-d", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(copy, "a.txt", "base\nmore\n")
    roy_files.write_copy_file(copy, "new.txt", "one\n")
    roy_files.commit_job_copy(copy, "job-d: work")

    payload = roy_git_copy.finish(copy)

    assert payload["branch"] == "job/job-d"
    assert payload["diff_stat"]["files_changed"] == 2
    assert payload["diff_stat"]["insertions"] == 2
    assert set(payload["diff_stat"]["files"]) == {"a.txt", "new.txt"}
    assert roy_git_copy.can_merge(copy) is True


def test_finish_dirty_tree_is_failed(repo, tmp_path):
    copy = roy_git_copy.prepare(repo, "job-e", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(copy, "a.txt", "dirty\n")

    payload = roy_git_copy.finish(copy)

    assert payload["status"] == "failed"
    assert payload["outcome"] == "failed"
    assert payload["reason"] == "dirty_tree"
    assert payload["branch"] == "job/job-e"
    assert roy_git_copy.can_merge(copy) is False
    assert roy_git_copy.failure(copy)["reason"] == "dirty_tree"