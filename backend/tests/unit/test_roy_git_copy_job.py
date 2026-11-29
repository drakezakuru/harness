"""a14-git-copy: идемпотентная копия задачи, branch/diff_stat и dirty_tree перед мержем."""

import os
import subprocess

import pytest

from swarmdeck.services import roy_files
from swarmdeck.services.roy_files import DirtyTreeError


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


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


def test_repeat_prepare_reuses_copy_and_keeps_changes(tmp_path):
    base = repo(tmp_path)
    first = roy_files.prepare_job_copy(base, "job-repeat", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(first, "work.txt", "in progress\n")

    second = roy_files.prepare_job_copy(base, "job-repeat", copy_root=tmp_path / "copies")

    assert second.path == first.path and second.branch == first.branch
    assert (tmp_path / "copies" / "job-repeat" / "work.txt").read_text() == "in progress\n"
    assert os.path.isdir(second.path)


def test_repeat_after_manual_copy_removal_restores_branch(tmp_path):
    base = repo(tmp_path)
    first = roy_files.prepare_job_copy(base, "job-return", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(first, "f.txt", "x\n")
    roy_files.commit_job_copy(first, "job-return: work")
    git(base, "worktree", "remove", "--force", first.path)

    second = roy_files.prepare_job_copy(base, "job-return", copy_root=tmp_path / "copies")

    assert second.branch == first.branch
    assert (second.copy_path / "f.txt").read_text() == "x\n"


def test_job_prefix_branch_supported(tmp_path):
    base = repo(tmp_path)
    copy = roy_files.prepare_job_copy(base, "job-prefix", copy_root=tmp_path / "copies", branch_prefix="job")
    assert copy.branch == "job/job-prefix"
    assert git(base, "rev-parse", "--verify", "refs/heads/job/job-prefix").stdout.strip()


def test_result_has_branch_and_diff_stat(tmp_path):
    base = repo(tmp_path)
    copy = roy_files.prepare_job_copy(base, "job-stat", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(copy, "a.txt", "base\nmore\n")
    roy_files.write_copy_file(copy, "new.txt", "one\ntwo\n")

    result = roy_files.job_copy_result(copy)

    assert result["branch"] == "roy/job-stat"
    stat = result["diff_stat"]
    assert stat["files_changed"] == 2
    assert stat["insertions"] == 3 and stat["deletions"] == 0
    assert set(stat["files"]) == {"a.txt", "new.txt"}
    assert "2 files changed" in stat["stat"]
    assert roy_files.job_copy_diff(copy)["diff_stat"] == stat


def test_dirty_tree_refused_for_merge(tmp_path):
    base = repo(tmp_path)
    copy = roy_files.prepare_job_copy(base, "job-dirty", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(copy, "a.txt", "dirty\n")

    precheck = roy_files.merge_precheck(copy)
    assert precheck["status"] == "failed" and precheck["reason"] == "dirty_tree"
    assert precheck["branch"] == "roy/job-dirty"

    with pytest.raises(DirtyTreeError) as caught:
        roy_files.require_clean_for_merge(copy)
    assert caught.value.status == "failed" and caught.value.reason == "dirty_tree"

    roy_files.commit_job_copy(copy, "job-dirty: work")
    assert roy_files.merge_precheck(copy)["status"] == "ok"


def test_dirty_repository_refused_for_merge(tmp_path):
    base = repo(tmp_path)
    (base / "a.txt").write_text("owner work\n")
    assert roy_files.merge_precheck(base)["reason"] == "dirty_tree"
