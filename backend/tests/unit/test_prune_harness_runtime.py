"""Unit tests for P0-4 prune_harness_runtime.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import prune_harness_runtime as prune  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    ).stdout.strip()


def test_dry_run_and_apply_skips_dirty_and_non_terminal(tmp_path: Path):
    base = tmp_path / "autopilot"
    live = tmp_path / "live"
    archive = tmp_path / "archive"
    live.mkdir()
    _git(live, "init", "-b", "master")
    (live / "f.txt").write_text("hi\n", encoding="utf-8")
    _git(live, "add", "-A")
    _git(live, "commit", "-m", "init")

    # 1. Clean terminal integration worktree
    wt_clean = base / "integration" / "att-clean"
    wt_clean.parent.mkdir(parents=True)
    _git(live, "worktree", "add", "--detach", str(wt_clean), "HEAD")
    att_clean = base / "attempts" / "att-clean"
    att_clean.mkdir(parents=True)
    (att_clean / "outcome.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")
    (att_clean / "opencode.jsonl").write_text("{}\n", encoding="utf-8")

    # 2. Dirty integration worktree (must be skipped)
    wt_dirty = base / "integration" / "att-dirty"
    _git(live, "worktree", "add", "--detach", str(wt_dirty), "HEAD")
    (wt_dirty / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    att_dirty = base / "attempts" / "att-dirty"
    att_dirty.mkdir(parents=True)
    (att_dirty / "outcome.json").write_text(json.dumps({"exit_code": 0}), encoding="utf-8")

    # 3. Runtime dir
    rt = base / "runtime" / "abc123"
    rt.mkdir(parents=True)
    (rt / "cache.bin").write_bytes(b"12345")

    old_ts = time.time() - 48 * 3600
    for p in (wt_clean, wt_dirty, rt):
        os.utime(p, (old_ts, old_ts))

    plan = prune.collect_candidates(base, min_age_hours=24)
    assert plan["candidate_count"] == 3
    assert plan["root"] == str(base.resolve())

    res = prune.apply_prune(base, live, min_age_hours=24, archive_dir=archive)
    assert res["removed_count"] == 2
    assert res["skipped_count"] == 1
    assert res["skipped"][0]["reason"] == "dirty_worktree"
    assert not wt_clean.exists()
    assert not rt.exists()
    assert wt_dirty.exists()
    assert (archive / "att-clean" / "opencode.jsonl").is_file()
