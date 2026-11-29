"""Focused checks for strict repository-secret fixture attestation."""

import hashlib
import json
from pathlib import Path

import pytest

from dontdo.guards.secrets import scan_lines
from dontdo.tests.repository_secret_fixtures import (
    FixtureAttestationError,
    validate_fixture_attestations,
)

_SYNTHETIC_LINE = "password = " + "p" * 20


def _case(tmp_path: Path):
    root = tmp_path / "repo"
    fixture = root / "fixtures" / "known.txt"
    fixture.parent.mkdir(parents=True)
    fixture.write_text(f"header\n{_SYNTHETIC_LINE}\ntail\n", encoding="utf-8")
    relative = "fixtures/known.txt"
    content = fixture.read_bytes()
    lines = content.decode("utf-8").splitlines()
    hits = scan_lines(lines)
    assert hits
    manifest_path = root / "manifest.json"
    record = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "reason": "synthetic test fixture",
        "provenance": "created in this test",
        "findings": [
            {
                "line": line,
                "kind": kind,
                "sha256": hashlib.sha256(lines[line - 1].encode("utf-8")).hexdigest(),
            }
            for line, kind in hits
        ],
    }
    _write_manifest(manifest_path, {relative: record})
    return root, manifest_path, relative, fixture, {relative: hits}, {relative}


def _write_manifest(path: Path, files: dict[str, object]) -> None:
    path.write_text(json.dumps({"version": 1, "files": files}), encoding="utf-8")


def _validate(case):
    root, manifest_path, _, _, findings, scanned_paths = case
    validate_fixture_attestations(root, manifest_path, findings, scanned_paths)


def _assert_rejected(case):
    with pytest.raises(FixtureAttestationError) as caught:
        _validate(case)
    assert _SYNTHETIC_LINE not in str(caught.value)


def test_valid_known_fixture_is_attested(tmp_path):
    _validate(_case(tmp_path))


@pytest.mark.parametrize(
    ("provenance", "present"),
    [(None, False), ("", True), ([], True)],
    ids=["missing", "empty", "wrong-type"],
)
def test_provenance_must_be_nonempty_string(tmp_path, provenance, present):
    case = _case(tmp_path)
    document = json.loads(case[1].read_text(encoding="utf-8"))
    record = document["files"][case[2]]
    if present:
        record["provenance"] = provenance
    else:
        record.pop("provenance")
    _write_manifest(case[1], document["files"])
    _assert_rejected(case)


def test_tampered_file_fails_whole_file_hash(tmp_path):
    case = _case(tmp_path)
    case[3].write_text(f"header\n{_SYNTHETIC_LINE}\ntail\nchanged\n", encoding="utf-8")
    _assert_rejected(case)


def test_tampered_logical_line_fails_line_hash(tmp_path):
    case = _case(tmp_path)
    changed = f"header\n{'password = ' + 'q' * 20}\ntail\n"
    case[3].write_text(changed, encoding="utf-8")
    document = json.loads(case[1].read_text(encoding="utf-8"))
    document["files"][case[2]]["sha256"] = hashlib.sha256(case[3].read_bytes()).hexdigest()
    _write_manifest(case[1], document["files"])
    _assert_rejected(case)


def test_wrong_manifest_hash_fails_closed(tmp_path):
    case = _case(tmp_path)
    document = json.loads(case[1].read_text(encoding="utf-8"))
    digest = document["files"][case[2]]["sha256"]
    document["files"][case[2]]["sha256"] = ("0" if digest[0] != "0" else "1") + digest[1:]
    _write_manifest(case[1], document["files"])
    _assert_rejected(case)


def test_added_canary_is_not_accepted_by_existing_attestation(tmp_path):
    case = _case(tmp_path)
    canary = case[0] / "fixtures" / "new-canary.txt"
    canary.write_text("password = " + "z" * 20 + "\n", encoding="utf-8")
    findings = dict(case[4])
    findings["fixtures/new-canary.txt"] = scan_lines(canary.read_text(encoding="utf-8").splitlines())
    expanded_case = (*case[:4], findings, case[5] | {"fixtures/new-canary.txt"})
    _assert_rejected(expanded_case)


def test_unapproved_manifest_file_fails_exact_file_set(tmp_path):
    case = _case(tmp_path)
    clean = case[0] / "fixtures" / "unapproved.txt"
    clean.write_text("ordinary fixture text\n", encoding="utf-8")
    document = json.loads(case[1].read_text(encoding="utf-8"))
    content = clean.read_bytes()
    document["files"]["fixtures/unapproved.txt"] = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "reason": "synthetic stale record",
        "findings": [
            {
                "line": 1,
                "kind": "assigned_secret",
                "sha256": hashlib.sha256(b"ordinary fixture text").hexdigest(),
            }
        ],
    }
    _write_manifest(case[1], document["files"])
    expanded_case = (*case[:5], case[5] | {"fixtures/unapproved.txt"})
    _assert_rejected(expanded_case)


def test_stale_record_for_clean_file_fails(tmp_path):
    case = _case(tmp_path)
    case[3].write_text("ordinary fixture text\n", encoding="utf-8")
    document = json.loads(case[1].read_text(encoding="utf-8"))
    document["files"][case[2]]["sha256"] = hashlib.sha256(case[3].read_bytes()).hexdigest()
    _write_manifest(case[1], document["files"])
    clean_case = (*case[:4], {}, case[5])
    _assert_rejected(clean_case)


def test_deleted_fixture_record_fails(tmp_path):
    case = _case(tmp_path)
    case[3].unlink()
    deleted_case = (*case[:4], {}, set())
    _assert_rejected(deleted_case)


def test_path_escape_is_rejected(tmp_path):
    case = _case(tmp_path)
    document = json.loads(case[1].read_text(encoding="utf-8"))
    document["files"]["../outside.txt"] = document["files"].pop(case[2])
    _write_manifest(case[1], document["files"])
    _assert_rejected(case)


def test_symlink_fixture_path_is_rejected(tmp_path):
    case = _case(tmp_path)
    link = case[0] / "fixtures" / "linked.txt"
    link.symlink_to(case[3])
    document = json.loads(case[1].read_text(encoding="utf-8"))
    document["files"]["fixtures/linked.txt"] = document["files"].pop(case[2])
    _write_manifest(case[1], document["files"])
    linked_case = (
        case[0],
        case[1],
        "fixtures/linked.txt",
        link,
        {"fixtures/linked.txt": case[4][case[2]]},
        {"fixtures/linked.txt"},
    )
    _assert_rejected(linked_case)
