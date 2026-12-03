#!/usr/bin/env python3
"""Reject growth of legacy Sqwidix names beyond the reviewed per-file inventory."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE = Path("scripts/rename-baseline.json")
PATTERNS = {
    "brand": re.compile(r"\b(?:Harness Desktop|Harness-Desktop|harness-desktop)\b"),
    "package": re.compile(r"\b(?:com\.drakuru\.harness-desktop|harness_desktop_lib)\b"),
    "env": re.compile(r"\bHARNESS_[A-Z][A-Z0-9_]*\b"),
    "import": re.compile(r"\b(?:from|import)\s+harness(?=\b|\.)"),
    "ipc": re.compile(r"harness:(?:rpc|event)\b|\bwindow\.harnessDesktop\b|\bharness_rpc\b"),
}


def inventory(root: Path, baseline: Path) -> tuple[dict, dict]:
    raw = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root,
    )
    counts: dict[str, Counter[str]] = {}
    locations: dict[tuple[str, str], list[int]] = {}
    for name in sorted({os.fsdecode(path) for path in raw.split(b"\0") if path}):
        path = root / name
        if path == baseline or path.is_symlink() or not path.is_file():
            continue
        if any(parent.is_symlink() for parent in path.parents if parent != root):
            raise OSError(f"symlink parent in scan scope: {name}")
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        for kind, pattern in PATTERNS.items():
            for match in pattern.finditer(text):
                token = f"{kind}:{match[0]}"
                counts.setdefault(name, Counter())[token] += 1
                locations.setdefault((name, token), []).append(text.count("\n", 0, match.start()) + 1)
    return counts, locations


def load_baseline(path: Path) -> dict[str, dict[str, int]]:
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("files"), dict):
        raise ValueError("expected version 1 and a files object")
    for items in data["files"].values():
        if not isinstance(items, dict) or any(type(count) is not int or count < 1 for count in items.values()):
            raise ValueError("expected positive integer counts per identifier")
    return data["files"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--inventory", action="store_true", help="print current inventory for manual review")
    args = parser.parse_args()
    root = args.root.resolve()
    baseline = (root / args.baseline).resolve()
    try:
        counts, locations = inventory(root, baseline)
        if args.inventory:
            print(json.dumps({"version": 1, "files": counts}, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        reviewed = load_baseline(baseline)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Rename guard could not check the inventory: {exc}", file=sys.stderr)
        return 1

    failed = False
    for name, tokens in counts.items():
        existing = reviewed.get(name, {})
        for token, count in sorted(tokens.items()):
            allowed = existing.get(token, 0)
            if count > allowed:
                failed = True
                for line in locations[name, token][allowed:]:
                    print(f"{name}:{line}: unreviewed legacy identifier ({token})", file=sys.stderr)
    if failed:
        return 1
    print(f"Legacy identity inventory: {len(counts)} files, no unreviewed identifiers.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
