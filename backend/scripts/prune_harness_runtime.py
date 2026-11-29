#!/usr/bin/env python3
"""Safe dry-run/apply pruning for harness-autopilot runtime and integration worktrees (P0-4)."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


def dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for name in files:
            fp = Path(root) / name
            try:
                if not fp.is_symlink():
                    total += fp.stat().st_size
            except OSError:
                pass
    return total


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def has_active_process(path: Path) -> bool:
    for tool in ("fuser", "lsof"):
        exe = shutil.which(tool)
        if not exe:
            continue
        cmd = [exe, str(path)] if tool == "fuser" else [exe, "+D", str(path)]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and (res.stdout.strip() or res.stderr.strip()):
            return True
    return False


def is_clean_worktree(path: Path) -> bool:
    if not (path / ".git").exists():
        return False
    res = subprocess.run(
        ["git", "-c", "safe.directory=*", "status", "--porcelain"],
        cwd=path,
        capture_output=True,
        text=True,
    )
    return res.returncode == 0 and not res.stdout.strip()


def has_terminal_outcome(attempt_dir: Path) -> bool:
    outcome = attempt_dir / "outcome.json"
    if not outcome.is_file():
        return False
    try:
        data = json.loads(outcome.read_text(encoding="utf-8"))
        return isinstance(data.get("exit_code"), int)
    except (OSError, ValueError):
        return False


def verify_preserved_artifacts(attempt_dir: Path, worktree: Path | None, archive_dir: Path | None) -> bool:
    """Ensure opencode.jsonl / REPORT.md have verified copies before pruning."""
    required_sources: list[tuple[str, Path]] = []
    jsonl = attempt_dir / "opencode.jsonl"
    if jsonl.is_file():
        required_sources.append(("opencode.jsonl", jsonl))
    for candidate_report in (
        attempt_dir / "final" / "REPORT.md",
        attempt_dir / "terminal" / "REPORT.md",
        (worktree / "REPORT.md") if worktree else None,
    ):
        if candidate_report is not None and candidate_report.is_file():
            required_sources.append(("REPORT.md", candidate_report))
            break

    if not required_sources:
        return True
    if archive_dir is None:
        return True

    dest = archive_dir / attempt_dir.name
    dest.mkdir(parents=True, exist_ok=True)
    for name, src in required_sources:
        target = dest / name
        src_hash = sha256_file(src)
        if not target.is_file():
            shutil.copy2(src, target)
        if sha256_file(target) != src_hash:
            return False
    return True


def collect_candidates(
    base: Path,
    *,
    min_age_hours: float,
    now_ts: float | None = None,
) -> dict:
    now_val = time.time() if now_ts is None else now_ts
    min_age_sec = min_age_hours * 3600.0
    base_resolved = base.resolve()
    candidates = []

    for kind in ("runtime", "integration"):
        root = (base_resolved / kind).resolve()
        if not root.is_dir() or not root.is_relative_to(base_resolved):
            continue
        for entry in sorted(root.iterdir()):
            resolved = entry.resolve()
            if not resolved.is_relative_to(root) or not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            age_hours = (now_val - mtime) / 3600.0
            if (now_val - mtime) < min_age_sec:
                continue
            size = dir_size_bytes(resolved)
            candidates.append(
                {
                    "kind": kind,
                    "name": entry.name,
                    "path": str(resolved),
                    "size_bytes": size,
                    "age_hours": round(age_hours, 2),
                }
            )

    return {
        "root": str(base_resolved),
        "min_age_hours": min_age_hours,
        "candidate_count": len(candidates),
        "total_bytes": sum(c["size_bytes"] for c in candidates),
        "candidates": candidates,
    }


def apply_prune(
    base: Path,
    live: Path,
    *,
    min_age_hours: float,
    archive_dir: Path | None = None,
) -> dict:
    base_resolved = base.resolve()
    removed = []
    skipped = []
    lock_path = base_resolved / ".lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f, fcntl.LOCK_EX)
        plan = collect_candidates(base_resolved, min_age_hours=min_age_hours)
        for item in plan["candidates"]:
            target = Path(item["path"]).resolve()
            kind_root = (base_resolved / item["kind"]).resolve()
            if not target.is_relative_to(kind_root) or not target.exists():
                skipped.append({**item, "reason": "outside_root_or_missing"})
                continue
            if has_active_process(target):
                skipped.append({**item, "reason": "active_process"})
                continue
            if item["kind"] == "integration":
                attempt_dir = base_resolved / "attempts" / item["name"]
                if not has_terminal_outcome(attempt_dir):
                    skipped.append({**item, "reason": "non_terminal_outcome"})
                    continue
                if not is_clean_worktree(target):
                    skipped.append({**item, "reason": "dirty_worktree"})
                    continue
                if not verify_preserved_artifacts(attempt_dir, target, archive_dir):
                    skipped.append({**item, "reason": "artifact_copy_failed"})
                    continue
                res = subprocess.run(
                    ["git", "-c", "safe.directory=*", "worktree", "remove", str(target)],
                    cwd=live,
                    capture_output=True,
                    text=True,
                )
                if res.returncode != 0:
                    skipped.append({**item, "reason": f"git_worktree_remove_failed: {res.stderr.strip()}"})
                    continue
            else:
                shutil.rmtree(target)
            removed.append(item)

    return {
        "root": str(base_resolved),
        "removed_count": len(removed),
        "removed_bytes": sum(r["size_bytes"] for r in removed),
        "skipped_count": len(skipped),
        "removed": removed,
        "skipped": skipped,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prune harness runtime and integration worktrees")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="List candidates without deleting")
    mode.add_argument("--apply", action="store_true", help="Apply pruning under activity lock")
    parser.add_argument("--base", type=Path, default=Path("/srv/harness-autopilot"))
    parser.add_argument("--live", type=Path, default=Path("/srv/harness-work/harness-base"))
    parser.add_argument("--min-age-hours", type=float, default=24.0)
    parser.add_argument("--archive-dir", type=Path, default=None)
    parser.add_argument("--manifest-out", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.apply:
        result = apply_prune(
            args.base, args.live, min_age_hours=args.min_age_hours, archive_dir=args.archive_dir
        )
    else:
        result = collect_candidates(args.base, min_age_hours=args.min_age_hours)

    if args.manifest_out:
        args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
        args.manifest_out.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
