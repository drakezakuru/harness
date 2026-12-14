"""W044-13/14: real CLI persistence/sidecar continuation and dry-run cleanup."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from conftest import FakeBridge, FakeModel, act
from sqwidix.cli import main
from sqwidix.loop import Deps
from test_sidecar_http_subprocess import _launch, _mock_provider


def test_cli_durable_local_write_is_visible_through_jsonl_sidecar(tmp_path, capsys):
    workspace, home, state = (tmp_path / name for name in ("workspace", "home", "sessions"))
    workspace.mkdir()
    home.mkdir()
    cfg = tmp_path / "fixture.toml"
    with _mock_provider([("read", {"path": "once.txt"}), ("finish", {"summary": "Read local fixture"})],
                        final_observation="before resume") as (url, calls):
        cfg.write_text(
            f'[model]\nbase_url = "{url}"\nmodel = "sidecar-http-fixture"\ntimeout = 3\n'
            f'[workspace]\nroot = {json.dumps(str(workspace))}\n'
            f'[session]\ndir = {json.dumps(str(state))}\ncheckpoint_every = 1\n',
            encoding="utf-8",
        )
        model = FakeModel([act("write", path="once.txt", content="before resume\n"),
                           act("ask_user", text="Continue the fixture?")])
        assert main(["run", "--offline", "--json", "--config", str(cfg),
                     "--non-interactive", "--mode", "ultra", "Write once, then ask"],
                    deps=Deps(model, FakeBridge())) == 1
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
        sid = next(event["thread_id"] for event in events if event["type"] == "thread.started")
        saved = state / sid
        assert (workspace / "once.txt").read_text() == "before resume\n"
        assert not json.loads((saved / "checkpoint.json").read_text())["finished"]
        with _launch(cfg, workspace, home) as sidecar:
            sidecar.event("ready")
            kwargs = dict(cycle="wire-fixture", workspace=str(workspace),
                          goal="Read the fixture", role="lead", permission="ask",
                          deadline={"kind": "minutes", "minutes": 1}, network="denied",
                          plan_before_edit=False, limits={"steps": 10, "seconds": 60})
            # A terminal checkpoint has no desktop folder binding.
            with pytest.raises(AssertionError, match="checkpoint_unreadable"):
                sidecar.command("start", session=sid, resume=True, **kwargs)
            sidecar.command("start", session="wire-desktop", resume=False, **kwargs)
            assert sidecar.event("finished")["stop_reason"] == "finish"
            sidecar.command("shutdown")
            assert sidecar.process.wait(timeout=8) == 0
    assert calls == ["read", "finish"]
    assert json.loads((state / "wire-desktop" / "checkpoint.json").read_text())["finished"]
    assert not json.loads((saved / "checkpoint.json").read_text())["finished"]
    rows = [json.loads(line) for line in (saved / "session.jsonl").read_text().splitlines()]
    assert sum(row.get("tool") == "write" for row in rows) == 1


def test_cleanup_only_removes_clean_merged_scoped_worktree(tmp_path):
    script = Path(__file__).resolve().parents[2] / "scripts" / "cleanup-worktrees.sh"
    repo, root = tmp_path / "repo", tmp_path / "worktrees"
    repo.mkdir()
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

    def git(where, *cmd):
        return subprocess.run(["git", "-C", str(where), *cmd], env=env, check=True,
                              capture_output=True, text=True)

    git(repo, "init", "-b", "v0.1.4.0-work")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    env.update(GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
    git(repo, "commit", "--allow-empty", "-m", "base")
    git(repo, "branch", "impl/orphan")
    git(repo, "worktree", "add", "-b", "impl/elsewhere", str(tmp_path / "elsewhere"))
    git(repo, "worktree", "lock", str(tmp_path / "elsewhere"))
    for name in ("merged", "dirty", "ahead"):
        git(repo, "worktree", "add", "-b", f"impl/{name}", str(root / f"w-{name}"))
    (root / "w-dirty" / "keep.txt").write_text("retain")
    git(root / "w-ahead", "commit", "--allow-empty", "-m", "not merged")
    git(repo, "switch", "-c", "impl/unmerged")
    git(repo, "commit", "--allow-empty", "-m", "unmerged")
    git(repo, "switch", "v0.1.4.0-work")
    del env["GIT_AUTHOR_DATE"], env["GIT_COMMITTER_DATE"]
    git(repo, "commit", "--allow-empty", "-m", "recent")
    git(repo, "branch", "impl/recent")
    tool = ["bash", str(script), "--repo", str(repo), "--root", str(root)]
    preview = subprocess.run(tool, env=env, check=True, capture_output=True, text=True)
    assert "PREVIEW" in preview.stdout and (root / "w-merged").is_dir()
    subprocess.run([*tool, "--apply", "--yes"], env=env, check=True, capture_output=True)
    assert not (root / "w-merged").exists()
    assert (root / "w-dirty" / "keep.txt").read_text() == "retain"
    assert (root / "w-ahead").is_dir()
    assert git(repo, "branch", "--list", "impl/merged").stdout == ""
    assert git(repo, "branch", "--list", "impl/orphan").stdout.strip() == "impl/orphan"
    option = [*tool, "--prune-stale-branches"]
    preview = subprocess.run(option, env=env, check=True, capture_output=True, text=True)
    assert "PREVIEW stale branch 'refs/heads/impl/orphan'" in preview.stdout
    subprocess.run([*option, "--apply", "--yes"], env=env, check=True, capture_output=True)
    refs = git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/impl/").stdout.splitlines()
    assert refs == ["impl/ahead", "impl/dirty", "impl/elsewhere", "impl/recent", "impl/unmerged"]
