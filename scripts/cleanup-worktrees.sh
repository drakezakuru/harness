#!/usr/bin/env bash
# Review merged Sqwidix worktrees before removing them. No forced removals.
set -euo pipefail
exec python3 -I - "$@" <<'PY'
import argparse
import os
from pathlib import Path
import subprocess

parser = argparse.ArgumentParser(description="Preview or remove clean, merged Sqwidix implementation worktrees.")
parser.add_argument("--repo", type=Path, default=Path.cwd())
parser.add_argument("--root", type=Path, default=Path.home()/".cache/sqwidix-v0140")
parser.add_argument("--base", default="v0.1.4.0-work", help="Local integration branch")
parser.add_argument("--apply", action="store_true")
parser.add_argument("--yes", action="store_true", help="Confirm removal after reviewing the dry run")
args = parser.parse_args()
if args.apply != args.yes:
    parser.error("removal requires both --apply and --yes")
repo = args.repo.absolute()
root = args.root.absolute()
if root != root.resolve() or repo != repo.resolve() or root == repo or root in repo.parents:
    parser.error("repository and cleanup root must be separate canonical paths")

env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

def git(where, *cmd, check=True):
    return subprocess.run(("git", "-C", str(where), *cmd), env=env, capture_output=True, check=check)

def out(where, *cmd):
    return os.fsdecode(git(where, *cmd).stdout).strip()

base = "refs/heads/" + args.base
tip = out(repo, "show-ref", "--hash", "--verify", base)
common = Path(out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()

def entries():
    rows = git(repo, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0\0")
    for row in rows:
        d = {}
        for item in row.split(b"\0"):
            k, _, v = item.partition(b" ")
            if k:
                d[os.fsdecode(k)] = os.fsdecode(v)
        if "worktree" in d:
            yield d

def merged(sha):
    return git(repo, "merge-base", "--is-ancestor", sha, tip, check=False).returncode == 0

for entry in list(entries()):
    path = Path(entry["worktree"])
    ref = entry.get("branch", "")
    sha = entry.get("HEAD", "")
    if (path.parent != root or not path.name.startswith("w-") or path != path.resolve() or
        not ref.startswith("refs/heads/impl/") or not sha or "locked" in entry or "prunable" in entry or
        not path.is_dir() or not merged(sha)):
        continue
    if Path(out(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != common:
        continue
    if git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored=matching").stdout:
        print(f"SKIP dirty (including ignored): {str(path)!r}")
        continue
    if out(path, "rev-parse", "HEAD") != sha or out(path, "symbolic-ref", "HEAD") != ref:
        continue
    print(f"{'REMOVE' if args.apply else 'PREVIEW'} worktree {str(path)!r} and branch {ref!r}")
    if args.apply:
        # Git itself rechecks locks, checkout use, and worktree cleanliness.
        git(repo, "worktree", "remove", "--", str(path))
        if out(repo, "show-ref", "--hash", "--verify", ref) == sha:
            # -d never forces deletion; the explicit ancestry gate above is separate.
            git(repo, "branch", "-d", "--", ref.removeprefix("refs/heads/"))
PY
