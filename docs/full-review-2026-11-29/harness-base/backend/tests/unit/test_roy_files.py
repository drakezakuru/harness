"""Волна 5: чтение хоста через fsview, запреты и git-копия задачи `roy/<job-id>`."""

import os
import subprocess

import pytest

from dontdo.guards import roy_files as guard
from dontdo.guards.base import GuardViolation
from swarmdeck.services import roy_files
from swarmdeck.wire.errors import SwarmError


def code(violation):
    return violation.value.code


@pytest.fixture
def host(tmp_path):
    base = tmp_path / "host"
    (base / "srv" / "work" / "app").mkdir(parents=True)
    (base / "srv" / "work" / "app" / "main.py").write_text("print('ok')\n")
    (base / "srv" / "work" / "app" / "token_stats.py").write_text("tokens = 1\n")
    (base / "srv" / "work" / "app" / ".env").write_text("SECRET=1\n")
    (base / "srv" / "work" / "app" / "id_rsa").write_text("k\n")
    (base / "srv" / "work" / "app" / ".git").mkdir()
    (base / "home" / "u" / ".config" / "google-chrome").mkdir(parents=True)
    (base / "home" / "u" / ".config" / "google-chrome" / "Cookies").write_text("cookie")
    return base


def test_host_reads_through_fsview(host):
    view = roy_files.HostView(str(host))
    listing = view.list(str(host / "srv" / "work" / "app"))
    assert [entry["name"] for entry in listing["entries"]] == ["main.py", "token_stats.py"]
    read = view.read(str(host / "srv" / "work" / "app" / "main.py"))
    assert read["text"] == "print('ok')\n"
    assert view.read(str(host / "srv" / "work" / "app" / "token_stats.py"))["text"] == "tokens = 1\n"


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "/root/.ssh/id_rsa",
        "/srv/swarmdeck/secrets/token",
        "/home/u/project/.env",
        "/home/u/project/.git/config",
        "/home/u/.config/google-chrome/Cookies",
        "/home/u/project/server.pem",
    ],
)
def test_forbidden_paths(path):
    assert guard.is_forbidden_path(path)
    with pytest.raises(GuardViolation):
        guard.assert_roy_readable(path)


def test_host_refuses_forbidden_even_inside_root(host):
    view = roy_files.HostView(str(host))
    for path in (
        str(host / "srv" / "work" / "app" / ".env"),
        str(host / "srv" / "work" / "app" / ".git" / "config"),
        str(host / "home" / "u" / ".config" / "google-chrome" / "Cookies"),
    ):
        with pytest.raises(GuardViolation):
            view.read(path)


def test_host_refuses_outside_root(host, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    view = roy_files.HostView(str(host))
    with pytest.raises(GuardViolation) as violation:
        view.read(str(other / "x"))
    assert code(violation) == "forbidden"


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base")
    return repo


def test_job_copy_branch_diff_commit_and_remove(tmp_path):
    repo = _repo(tmp_path)
    copy = roy_files.prepare_job_copy(repo, "job-1", copy_root=tmp_path / "copies")
    assert copy.branch == "roy/job-1" and os.path.isdir(copy.path)
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "main"

    roy_files.write_copy_file(copy, "sub/new.txt", "hello\n")
    diff = roy_files.job_copy_diff(copy)
    assert [item["path"] for item in diff["files"]] == ["sub/new.txt"]
    assert "+hello" in diff["diff"]

    sha = roy_files.commit_job_copy(copy, "job-1: add file")
    assert len(sha) == 40
    assert roy_files.job_copy_status(copy)["dirty"] is False

    roy_files.remove_job_copy(copy, copy_root=tmp_path / "copies")
    assert not os.path.exists(copy.path)
    branches = subprocess.run(
        ["git", "branch", "--list", "roy/job-1"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert branches.stdout.strip() == ""


@pytest.mark.parametrize("job_id", ["../x", "a/b", "", "x" * 65, ".hidden"])
def test_bad_job_id(job_id, tmp_path):
    with pytest.raises(SwarmError):
        roy_files.prepare_job_copy(_repo(tmp_path), job_id, copy_root=tmp_path / "copies")


def test_write_allows_code_names_but_refuses_secrets(tmp_path):
    repo = _repo(tmp_path)
    copy = roy_files.prepare_job_copy(repo, "job-2", copy_root=tmp_path / "copies")
    roy_files.write_copy_file(copy, "services/token_stats.py", "tokens = 1\n")
    assert (tmp_path / "copies" / "job-2" / "services" / "token_stats.py").read_text() == "tokens = 1\n"
    for name in ("../x", ".env", ".git/config", "/etc/passwd"):
        with pytest.raises((GuardViolation, Exception)):
            roy_files.write_copy_file(copy, name, "x")
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, os.path.join(copy.path, "link"))
    with pytest.raises(GuardViolation):
        roy_files.write_copy_file(copy, "link/x.txt", "x")


def test_bad_base_ref_refused(tmp_path):
    repo = _repo(tmp_path)
    with pytest.raises(SwarmError):
        roy_files.prepare_job_copy(repo, "job-bad", base_ref="--all", copy_root=tmp_path / "copies")


def test_diff_redacts_secret_like_text(tmp_path):
    repo = _repo(tmp_path)
    copy = roy_files.prepare_job_copy(repo, "job-3", copy_root=tmp_path / "copies")
    secret = "sk-" + "q" * 30
    roy_files.write_copy_file(copy, "a.txt", secret + "\n")
    diff = roy_files.job_copy_diff(copy)
    assert secret not in diff["diff"] and diff["redacted"] is True