"""Contract tests for the single canonical manifest-v1 implementation."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest
from harness.sync_transport import (
    TransportError,
    WorkspaceRevision,
    compute_manifest_digest,
    compute_manifest_entries,
)
from harness.workspace_manifest import (
    ManifestError,
    canonical_bytes,
    manifest_digest,
    parse_canonical_bytes,
    parse_entries,
    register_payload,
)

H_A = hashlib.sha256(b"a").hexdigest()
H_B = hashlib.sha256(b"b").hexdigest()

GOLDEN_ENTRIES = [
    {"path": "src/main.py", "size": 1, "sha256": H_A, "mode": 0o644},
    {"path": "README.md", "size": 1, "sha256": H_B, "mode": 0o644},
    {"path": "бин/запуск.sh", "size": 0, "sha256": hashlib.sha256(b"").hexdigest(), "mode": 0o755},
]
GOLDEN_BYTES = (
    '[{"mode":420,"path":"README.md","sha256":"%s","size":1},'
    '{"mode":420,"path":"src/main.py","sha256":"%s","size":1},'
    '{"mode":493,"path":"бин/запуск.sh","sha256":"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855","size":0}]'
) % (H_B, H_A)


def test_golden_canonical_bytes_and_digest():
    data = canonical_bytes(GOLDEN_ENTRIES)
    assert data == GOLDEN_BYTES.encode("utf-8")
    assert manifest_digest(GOLDEN_ENTRIES) == hashlib.sha256(GOLDEN_BYTES.encode("utf-8")).hexdigest()
    # Independent re-serialisation with the documented json parameters.
    ordered = sorted(GOLDEN_ENTRIES, key=lambda item: item["path"])
    again = json.dumps(ordered, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert again == data


def test_permutation_does_not_change_digest():
    base = manifest_digest(GOLDEN_ENTRIES)
    assert manifest_digest(list(reversed(GOLDEN_ENTRIES))) == base
    assert manifest_digest(GOLDEN_ENTRIES[1:] + GOLDEN_ENTRIES[:1]) == base


def test_content_size_mode_and_path_change_digest():
    base = manifest_digest(GOLDEN_ENTRIES)
    for key, value in (("sha256", H_B), ("size", 2), ("mode", 0o600), ("path", "src/other.py")):
        changed = [dict(item) for item in GOLDEN_ENTRIES]
        changed[0][key] = value
        assert manifest_digest(changed) != base, key


def test_canonical_roundtrip_and_non_canonical_rejected():
    data = canonical_bytes(GOLDEN_ENTRIES)
    assert [e.as_dict() for e in parse_canonical_bytes(data)] == sorted(GOLDEN_ENTRIES, key=lambda i: i["path"])
    with pytest.raises(ManifestError):
        parse_canonical_bytes(json.dumps(GOLDEN_ENTRIES).encode("utf-8"))
    with pytest.raises(ManifestError):
        parse_canonical_bytes(b"\xff")
    with pytest.raises(ManifestError):
        parse_canonical_bytes(b"{}")


def _entry(**override):
    item = {"path": "a.txt", "size": 1, "sha256": H_A, "mode": 0o644}
    item.update(override)
    return item


@pytest.mark.parametrize(
    "bad",
    [
        _entry(path=""),
        _entry(path="/abs"),
        _entry(path="a/../b"),
        _entry(path="a/./b"),
        _entry(path="a//b"),
        _entry(path="a/"),
        _entry(path="a\\b"),
        _entry(path="c:/x"),
        _entry(path="a\x00b"),
        _entry(path="a\nb"),
        _entry(path="a\u202eb"),
        _entry(path="e\u0301.txt"),  # NFD, not NFC
        _entry(path="\ufb01le"),  # NFKC changes it
        _entry(path="\ud800"),
        _entry(path="x" * 256),
        _entry(path="/".join(["y" * 200] * 6)),
        _entry(path=None),
        _entry(path=b"a"),
        _entry(size=-1),
        _entry(size=True),
        _entry(size=1.0),
        _entry(size="1"),
        _entry(size=2**53),
        _entry(sha256=H_A.upper()),
        _entry(sha256=H_A[:-1]),
        _entry(sha256=None),
        _entry(mode=-1),
        _entry(mode=0o1000),
        _entry(mode=True),
        _entry(mode="644"),
        _entry(mode=420.0),
        {"path": "a", "size": 1, "sha256": H_A},
        {**_entry(), "extra": 1},
        "a.txt",
        None,
    ],
)
def test_bad_entries_rejected(bad):
    with pytest.raises(ManifestError):
        parse_entries([bad])


def test_duplicates_and_file_directory_conflict_rejected():
    with pytest.raises(ManifestError):
        parse_entries([_entry(), _entry()])
    with pytest.raises(ManifestError):
        parse_entries([_entry(path="a"), _entry(path="a/b")])
    with pytest.raises(ManifestError):
        parse_entries([_entry(path="a/b"), _entry(path="a/b/c")])
    parse_entries([_entry(path="a/b"), _entry(path="a/c"), _entry(path="ab")])


def test_container_shapes_rejected():
    for bad in ("abc", b"abc", {"path": "a"}):
        with pytest.raises(ManifestError):
            parse_entries(bad)  # type: ignore[arg-type]


def test_register_payload_matches_manifest_digest():
    payload = register_payload("srv-1", GOLDEN_ENTRIES)
    assert payload["manifest_sha256"] == manifest_digest(GOLDEN_ENTRIES)
    assert payload["files_count"] == 3
    assert payload["total_bytes"] == 2
    assert [item["path"] for item in payload["manifest"]] == ["README.md", "src/main.py", "бин/запуск.sh"]


def _tree(root: Path, mode: int = 0o644, content: bytes = b"hello") -> list[str]:
    (root / "d").mkdir(exist_ok=True)
    target = root / "d" / "f.txt"
    target.write_bytes(content)
    os.chmod(target, mode)
    other = root / "z.txt"
    other.write_bytes(b"zz")
    os.chmod(other, 0o644)
    return ["z.txt", "d/f.txt"]


def test_client_digest_equals_manifest_digest(tmp_path):
    files = _tree(tmp_path)
    digest, per_file, total = compute_manifest_digest(tmp_path, files)
    entries = compute_manifest_entries(tmp_path, files)
    assert digest == manifest_digest([e.as_dict() for e in entries])
    assert total == 7
    assert per_file == {"d/f.txt": hashlib.sha256(b"hello").hexdigest(), "z.txt": hashlib.sha256(b"zz").hexdigest()}
    assert [e.path for e in entries] == ["d/f.txt", "z.txt"]
    assert entries[0].mode == 0o644
    # Same bytes, any input order.
    assert compute_manifest_digest(tmp_path, list(reversed(files)))[0] == digest


def test_client_digest_reacts_to_mode_and_content(tmp_path):
    base_dir = tmp_path / "base"
    mode_dir = tmp_path / "mode"
    data_dir = tmp_path / "data"
    for directory in (base_dir, mode_dir, data_dir):
        directory.mkdir()
    base = compute_manifest_digest(base_dir, _tree(base_dir))[0]
    assert compute_manifest_digest(mode_dir, _tree(mode_dir, mode=0o755))[0] != base
    assert compute_manifest_digest(data_dir, _tree(data_dir, content=b"hellO"))[0] != base


def test_client_digest_rejects_symlink_and_bad_name(tmp_path):
    (tmp_path / "real.txt").write_bytes(b"x")
    (tmp_path / "link.txt").symlink_to("real.txt")
    with pytest.raises(TransportError):
        compute_manifest_digest(tmp_path, ["link.txt"])
    (tmp_path / "a:b.txt").write_bytes(b"x")
    with pytest.raises(TransportError):
        compute_manifest_digest(tmp_path, ["a:b.txt"])


def test_local_revision_is_never_a_registry_ref():
    rev = WorkspaceRevision(
        revision="rev-x", server_id="s", owner_id="o", staging_id="stg-1", manifest_sha256=H_A,
        files_count=1, total_bytes=1, destination="d", created_at="2026-10-22T00:00:00Z",
    )
    assert rev.is_registry_ref is False
    assert rev.to_dict()["manifest_format"] == "manifest-v1"
