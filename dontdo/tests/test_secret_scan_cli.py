"""Exercise the release scanner against an isolated checkout with synthetic data."""

import base64
import hashlib
import json
import subprocess
import sys

import pytest

from dontdo.tests.test_secrets_guard import REPO


@pytest.fixture
def checkout(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    path = tmp_path / "dontdo/tests/fixtures/repository-secret-fixtures.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"version": 1, "files": {}}', encoding="utf-8")
    return tmp_path, path


def scan(root):
    return subprocess.run(
        [sys.executable, "-I", str(REPO / "scripts/secret_scan.py"), "--root", str(root)],
        capture_output=True, text=True, check=False,
    )


def test_integrity_is_not_a_key_and_report_is_deterministic(checkout):
    root, _ = checkout
    checksum = base64.b64encode(hashlib.sha512(b"test package").digest()).decode()
    (root / "pnpm-lock.yaml").write_text(f"resolution: {{integrity: sha512-{checksum}}}\n")
    first, second = scan(root), scan(root)
    assert first.returncode == second.returncode == 0, first.stderr
    assert first.stdout == second.stdout
    assert json.loads(first.stdout)["unapproved_findings"] == 0


def test_new_untracked_candidate_fails_without_printing_its_value(checkout):
    root, _ = checkout
    (root / "z.py").write_text("print('ok')\n")
    candidate = "sk-" + "AbC42d" * 8
    (root / "a.txt").write_text("line one\n" + candidate + "\n")

    result = scan(root)

    assert result.returncode == 1
    assert "a.txt:2" in result.stderr
    assert candidate not in result.stdout + result.stderr
    assert json.loads(result.stdout)["unapproved_findings"] == 1


def test_allowlist_does_not_cover_further_edits_to_a_fixture(checkout):
    root, manifest = checkout
    candidate = "gsk_" + "Ag46Mz" * 7
    line = f"fixture: {candidate}"
    data = (line + "\n").encode()
    fixture = root / "historical.md"
    fixture.write_bytes(data)
    manifest.write_text(json.dumps({"version": 1, "files": {fixture.name: {
        "sha256": hashlib.sha256(data).hexdigest(),
        "reason": "reviewed synthetic fixture",
        "provenance": "constructed in regression test",
        "findings": [{"line": 1, "kind": "groq_key", "sha256": hashlib.sha256(line.encode()).hexdigest()}],
    }}}), encoding="utf-8")
    reviewed = scan(root)
    assert reviewed.returncode == 0, reviewed.stderr
    assert json.loads(reviewed.stdout)["attested_findings"] == 1

    fixture.write_bytes(data + ("hf_" + "Vb38Xd" * 6 + "\n").encode())
    changed = scan(root)
    assert changed.returncode == 1
    assert "historical.md:2" in changed.stderr


def test_lockfile_is_still_scanned_for_secrets_outside_integrity(checkout):
    root, _ = checkout
    (root / "pnpm-lock.yaml").write_text("registryToken: " + "ghp_" + "Xp9M" * 9 + "\n")
    result = scan(root)
    assert result.returncode == 1
    assert "pnpm-lock.yaml:1" in result.stderr
