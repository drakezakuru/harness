"""HTTP-интеграция волн: POST rollback возвращает SHA и откатывает локальную ветку."""

from __future__ import annotations

import subprocess
import sys
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services import roy_integrator, roy_master, roy_test_gate

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=909)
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


async def test_http_rollback_route_returns_saved_sha(sessionmaker, tmp_path, monkeypatch):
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

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(f"/api/roy/waves/{wave.wave_id}/rollback")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_version"] == "0.2"
    assert body["rollback_sha"] == before and body["head_sha"] == before
    assert head(repo) == before


async def test_http_rollback_route_rejects_unknown_wave(sessionmaker, tmp_path, monkeypatch):
    repo = make_repo(tmp_path)
    monkeypatch.setenv("SWARMDECK_ROY_CHAIN_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SWARMDECK_ROY_REPO", str(repo))
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/roy/waves/missing/rollback")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
