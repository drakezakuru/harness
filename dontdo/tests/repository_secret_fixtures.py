"""Strict validation for reviewed repository-secret fixture attestations."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from dontdo.guards.secrets import scan_lines

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_TOP_LEVEL_KEYS = {"version", "files"}
_FILE_KEYS = {"sha256", "reason", "findings"}
_FINDING_KEYS = {"line", "kind", "sha256"}


class FixtureAttestationError(AssertionError):
    """A fixture manifest is missing, unsafe, stale, or does not match its file."""


def _fail(message: str) -> None:
    raise FixtureAttestationError(message)


def _relative_posix_path(value: object, label: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        _fail(f"{label} must be a safe relative POSIX path")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(
        part in {"", ".", ".."} for part in value.split("/")
    ):
        _fail(f"{label} must be a safe relative POSIX path")
    return path


def _manifest_relative_path(root: Path, manifest_path: Path) -> PurePosixPath:
    candidate = Path(manifest_path)
    if candidate.is_absolute():
        try:
            value = candidate.relative_to(root).as_posix()
        except ValueError:
            _fail("fixture manifest must be inside the repository")
    else:
        value = candidate.as_posix()
    return _relative_posix_path(value, "fixture manifest path")


def _safe_regular_file(root: Path, relative_path: PurePosixPath, label: str) -> Path:
    candidate = root
    for index, component in enumerate(relative_path.parts):
        candidate = candidate / component
        try:
            mode = candidate.lstat().st_mode
        except OSError:
            _fail(f"{label} path is missing or inaccessible: {relative_path.as_posix()}")
        if stat.S_ISLNK(mode):
            _fail(f"{label} path contains a symlink: {relative_path.as_posix()}")
        if index < len(relative_path.parts) - 1 and not stat.S_ISDIR(mode):
            _fail(f"{label} path has a non-directory parent: {relative_path.as_posix()}")
    if not stat.S_ISREG(mode):
        _fail(f"{label} path is not a regular file: {relative_path.as_posix()}")
    try:
        candidate.resolve(strict=True).relative_to(root)
    except (OSError, ValueError):
        _fail(f"{label} path escapes the repository: {relative_path.as_posix()}")
    return candidate


def _read_json_object(data: bytes) -> dict[str, Any]:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate object key")
            result[key] = value
        return result

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeDecodeError, ValueError):
        _fail("fixture manifest is not valid UTF-8 JSON")
    if not isinstance(document, dict):
        _fail("fixture manifest must be a JSON object")
    return document


def _validate_digest(value: object, label: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        _fail(f"{label} must be a lowercase SHA-256 hex digest")
    return value


def _normalize_hits(value: object, label: str) -> set[tuple[int, str]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        _fail(f"{label} findings must be a sequence")
    hits: set[tuple[int, str]] = set()
    for item in value:
        if (
            not isinstance(item, (tuple, list))
            or len(item) != 2
            or type(item[0]) is not int
            or item[0] < 1
            or not isinstance(item[1], str)
            or not item[1]
        ):
            _fail(f"{label} contains an invalid scanner finding")
        hits.add((item[0], item[1]))
    return hits


def _manifest_findings(record: object, relative_path: PurePosixPath) -> set[tuple[int, str]]:
    label = relative_path.as_posix()
    if not isinstance(record, dict) or not _FILE_KEYS.issubset(record):
        _fail(f"manifest record is incomplete: {label}")
    if set(record) - (_FILE_KEYS | {"provenance"}):
        _fail(f"manifest record has unknown fields: {label}")
    _validate_digest(record["sha256"], f"manifest file hash for {label}")
    if not isinstance(record["reason"], str) or not record["reason"].strip():
        _fail(f"manifest record needs a nonempty review reason: {label}")
    if not isinstance(record.get("provenance"), str) or not record["provenance"].strip():
        _fail(f"manifest record needs nonempty string provenance: {label}")
    findings = record["findings"]
    if not isinstance(findings, list) or not findings:
        _fail(f"manifest record needs at least one finding: {label}")

    result: set[tuple[int, str]] = set()
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != _FINDING_KEYS:
            _fail(f"manifest finding has an invalid schema: {label}")
        line = finding["line"]
        kind = finding["kind"]
        if type(line) is not int or line < 1 or not isinstance(kind, str) or not kind:
            _fail(f"manifest finding has an invalid line or kind: {label}")
        if (line, kind) in result:
            _fail(f"manifest contains a duplicate finding: {label}")
        result.add((line, kind))
        _validate_digest(finding["sha256"], f"manifest line hash for {label}")
    return result


def validate_fixture_attestations(
    repo_root: Path,
    manifest_path: Path,
    findings_by_path: Mapping[str, Sequence[tuple[int, str]]],
    scanned_paths: set[str],
    *,
    allow_absent_paths: bool = False,
) -> None:
    """Require exact, hash-bound coverage; release snapshots may omit other branches' files."""
    try:
        root = Path(repo_root).resolve(strict=True)
    except OSError:
        _fail("repository root is missing or inaccessible")
    if not root.is_dir():
        _fail("repository root is not a directory")

    relative_manifest = _manifest_relative_path(root, Path(manifest_path))
    manifest_file = _safe_regular_file(root, relative_manifest, "fixture manifest")
    try:
        manifest_bytes = manifest_file.read_bytes()
    except OSError:
        _fail("fixture manifest is missing or inaccessible")
    document = _read_json_object(manifest_bytes)
    if set(document) != _TOP_LEVEL_KEYS or type(document.get("version")) is not int:
        _fail("fixture manifest must contain only version and files")
    if document["version"] != 1 or not isinstance(document["files"], dict):
        _fail("fixture manifest must use version 1 and a files object")

    normalized_scanned = set(scanned_paths)
    current: dict[str, set[tuple[int, str]]] = {}
    for path, hits in findings_by_path.items():
        relative_path = _relative_posix_path(path, "scanner result path")
        relative = relative_path.as_posix()
        if relative not in normalized_scanned:
            _fail(f"scanner result is outside the repository scan scope: {relative}")
        current[relative] = _normalize_hits(hits, relative)
        if not current[relative]:
            _fail(f"scanner result has no findings: {relative}")

    manifest_findings: dict[str, set[tuple[int, str]]] = {}
    records: dict[str, dict[str, Any]] = {}
    for path, record in document["files"].items():
        relative_path = _relative_posix_path(path, "manifest file path")
        relative = relative_path.as_posix()
        expected = _manifest_findings(record, relative_path)
        if relative not in normalized_scanned:
            if allow_absent_paths and not (root / relative_path).exists() and not (root / relative_path).is_symlink():
                continue
            _fail(f"manifest file is outside the repository scan scope: {relative}")
        records[relative] = record
        manifest_findings[relative] = expected

    for relative in sorted(current.keys() | records.keys()):
        relative_path = _relative_posix_path(relative, "attested file path")
        file_path = _safe_regular_file(root, relative_path, "attested file")
        try:
            content = file_path.read_bytes()
            text = content.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            _fail(f"attested file is missing, inaccessible, or not UTF-8: {relative}")
        observed = set(scan_lines(text.splitlines()))
        supplied = current.get(relative, set())
        if observed != supplied:
            _fail(f"repository scan results changed during fixture attestation: {relative}")

        if relative in records:
            record = records[relative]
            digest = hashlib.sha256(content).hexdigest()
            if digest != record["sha256"]:
                _fail(f"fixture whole-file hash mismatch: {relative}")
            lines = text.splitlines()
            for finding in record["findings"]:
                line_number = finding["line"]
                if line_number > len(lines):
                    _fail(f"fixture finding line is missing: {relative}:{line_number}")
                line_digest = hashlib.sha256(lines[line_number - 1].encode("utf-8")).hexdigest()
                if line_digest != finding["sha256"]:
                    _fail(f"fixture logical-line hash mismatch: {relative}:{line_number}")

    if set(records) != set(current):
        _fail("fixture manifest file set does not exactly match current repository findings")
    for relative, expected in manifest_findings.items():
        if expected != current[relative]:
            _fail(f"fixture manifest findings do not exactly match scan results: {relative}")
