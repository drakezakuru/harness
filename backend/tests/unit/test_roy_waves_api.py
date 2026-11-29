"""Волны: HTTP-откат возвращает сохранённый SHA и не трогает чужой сдвиг."""

import subprocess
import sys
import uuid

import pytest
from test_qa_scratch import (
    local_scratch,  # noqa: F401 — explicit fixture shared by direct Git tests
)

from swarmdeck.api.auth import AuthContext
from swarmdeck.api.routes.roy_waves import rollback_wave_endpoint
from swarmdeck.services import roy_integrator, roy_master, roy_test_gate
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.usefixtures("local_scratch")

GREEN = [sys.executable, "-c", "print('ok')"]


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "base.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    return repo


def make_branch(repo, name, files):
    git(repo, "checkout", "-b", name, "main")
    for path, content in files.items():
        (repo / path).write_text(content)
    git(repo, "add", ".")
    git(repo, "commit", "-m", name)
    git(repo, "checkout", "main")


def head(repo):
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def owner_auth():
    owner = uuid.uuid4()
    return AuthContext(principal_id=owner, principal_kind=PrincipalKind.owner, owner_id=owner)


async def test_http_rollback_returns_saved_sha(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    make_branch(repo, "roy/a", {"a.txt": "a\n"})
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    before = head(repo)
    roy_test_gate.integrate_with_gate(
        state,
        wave.wave_id,
        str(repo),
        "main",
        [roy_integrator.BranchCandidate(job_id="a", branch="roy/a")],
        commands=[GREEN],
    )
    monkeypatch.setenv("SWARMDECK_ROY_CHAIN_DIR", str(state))
    monkeypatch.setenv("SWARMDECK_ROY_REPO", str(repo))

    body = await rollback_wave_endpoint(None, wave.wave_id, auth=owner_auth())
    assert body["schema_version"] == "0.2"
    assert body["rollback_sha"] == before and body["head_sha"] == before
    assert head(repo) == before


async def test_http_rollback_without_point_is_refused(tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    state = tmp_path / "state"
    wave = roy_master.register_wave(state, name="волна", agents=["roy-a"])
    monkeypatch.setenv("SWARMDECK_ROY_CHAIN_DIR", str(state))
    monkeypatch.setenv("SWARMDECK_ROY_REPO", str(repo))
    with pytest.raises(SwarmError):
        await rollback_wave_endpoint(None, wave.wave_id, auth=owner_auth())
