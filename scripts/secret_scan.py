#!/usr/bin/env python3
"""Offline release gate: report unapproved credential patterns, never their values."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

# Use the scanner's own reviewed checkout, not modules from --root or cwd.
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from dontdo.guards.secrets import scan_lines
from dontdo.tests.repository_secret_fixtures import (
    FixtureAttestationError,
    validate_fixture_attestations,
)

MANIFEST = Path("dontdo/tests/fixtures/repository-secret-fixtures.json")


def scan_repository(root: Path) -> tuple[set[str], dict[str, list[tuple[int, str]]]]:
    listed = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=root,
    )
    paths = sorted({os.fsdecode(path) for path in listed.split(b"\0") if path})
    scanned: set[str] = set()
    findings: dict[str, list[tuple[int, str]]] = {}
    for name in paths:
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        if any(parent.is_symlink() for parent in path.parents if parent != root):
            raise OSError(f"symlink parent in scan scope: {name}")
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # This is a text scanner, not inspection of binary artifacts.
        scanned.add(name)
        hits = scan_lines(text.splitlines())
        if hits:
            findings[name] = hits
    return scanned, findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=REPO, help="source checkout to scan")
    root = parser.parse_args().root.resolve()
    try:
        scanned, findings = scan_repository(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Cannot scan checkout: {exc}", file=sys.stderr)
        return 1

    total = sum(map(len, findings.values()))
    try:
        validate_fixture_attestations(root, MANIFEST, findings, scanned, allow_absent_paths=True)
    except FixtureAttestationError as exc:
        print(f"Credential scan did not clear: {exc}", file=sys.stderr)
        for name, hits in findings.items():
            for line, kind in sorted(hits):
                print(f"{name}:{line} ({kind})", file=sys.stderr)
        print(json.dumps({"scanned_files": len(scanned), "unapproved_findings": total,
                          "attested_findings": 0, "status": "failed"}, sort_keys=True))
        return 1

    print(json.dumps({"scanned_files": len(scanned), "unapproved_findings": 0,
                      "attested_findings": total, "status": "passed"}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
