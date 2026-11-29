"""Revision-bound baselines for reliable, repeatable sync (stage 2 of plan 05).

A local revision receipt is evidence about one owner/server/staging/destination. Using a
receipt left by another context as the three-way baseline would hide a conflict and make
``apply`` look clean; these tests pin the refusal and the conflict/rollback/repeat cycle.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from harness.config import Config, SessionConfig, WorkspaceConfig
from harness.profile import ServerProfile
from harness.sync_transport import (
    TransportError,
    apply_local_diff,
    compute_local_diff,
    download_staging,
    load_local_revision,
    load_revision_baseline,
    rollback_local_diff,
    upload_staging,
)


def _known_hosts(host: str, raw_key: bytes) -> tuple[str, str]:
    blob = base64.b64encode(raw_key).decode("ascii")
    fingerprint = base64.b64encode(hashlib.sha256(raw_key).digest()).decode("ascii").rstrip("=")
    return f"{host} ssh-ed25519 {blob}", f"SHA256:{fingerprint}"


KNOWN_LINE, FINGERPRINT = _known_hosts("example.invalid", b"revision-baseline-key-blob-0001")


@pytest.fixture
def env(tmp_path: Path):
    work = tmp_path / "workspace"
    work.mkdir()
    key = tmp_path / "id_ed25519_test"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic\n-----END OPENSSH PRIVATE KEY-----\n")
    key.chmod(0o600)
    profile = ServerProfile(
        owner_id="owner-1", server_id="srv-1", host="example.invalid", user="worker",
        workspace="/srv/project", fingerprint=FINGERPRINT, key_ref="local-key-1", port=2222,
    )
    cfg = Config(server=profile, workspace=WorkspaceConfig(str(work)),
                 session=SessionConfig(str(tmp_path / "sessions")))
    return cfg, work, key


def _ok(argv, **_kwargs):
    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")


def _upload(cfg, key, staging_id="base-1"):
    return upload_staging(cfg, owner_id=cfg.server.owner_id, staging_id=staging_id,
                          key_resolver=lambda _ref: key, known_hosts_lines=[KNOWN_LINE], runner=_ok)


def _download(cfg, key, files: dict[str, bytes], staging_id="base-1"):
    def runner(argv, **_kwargs):
        target = Path(str(argv[-1]).rstrip("/"))
        for rel, data in files.items():
            path = target / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return download_staging(cfg, owner_id=cfg.server.owner_id, staging_id=staging_id,
                            key_resolver=lambda _ref: key, known_hosts_lines=[KNOWN_LINE], runner=runner)


def _receipt(work: Path, staging_id="base-1") -> Path:
    return work / ".harness-staging" / "revisions" / f"{staging_id}.json"


def _rewrite_receipt(work: Path, **changes):
    path = _receipt(work)
    data = json.loads(path.read_text())
    data.update(changes)
    path.write_text(json.dumps(data))


def test_no_receipt_means_no_baseline(env):
    cfg, work, _key = env
    assert load_revision_baseline(cfg, work, "base-1", owner_id="owner-1") is None
    (work / "a.txt").write_text("local")
    _download(cfg, _key, {"a.txt": b"remote"})
    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert report.entries[0].status == "conflict"


@pytest.mark.parametrize("field,value,message", [
    ("owner_id", "owner-2", "another owner"),
    ("server_id", "srv-2", "another server"),
    ("staging_id", "stg-9", "another owner or staging"),
    ("manifest_sha256", "not-a-sha256", "corrupted local revision metadata"),
])
def test_stale_or_corrupt_receipt_is_refused_before_diff(env, field, value, message):
    cfg, work, key = env
    (work / "a.txt").write_text("base")
    _upload(cfg, key)
    _rewrite_receipt(work, **{field: value})
    _download(cfg, key, {"a.txt": b"remote"})

    with pytest.raises(TransportError, match=message):
        compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    # No diff, no write: the local image is exactly what it was before the refused call.
    assert (work / "a.txt").read_text() == "base"
    assert not (work / "a.txt.conflict-base-1").exists()


def test_invalid_stored_hash_is_refused(env):
    cfg, work, key = env
    (work / "a.txt").write_text("base")
    _upload(cfg, key)
    data = json.loads(_receipt(work).read_text())
    data["file_hashes"]["a.txt"] = "not-a-sha256"
    _receipt(work).write_text(json.dumps(data))
    with pytest.raises(TransportError, match="corrupted local revision metadata"):
        load_revision_baseline(cfg, work, "base-1", owner_id="owner-1")


def test_conflict_rollback_and_repeated_sync_are_bound_to_one_revision(env):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    (work / "b.txt").write_bytes(b"base")
    revision = _upload(cfg, key)
    baseline = load_revision_baseline(cfg, work, "base-1", owner_id="owner-1")
    assert baseline == revision.file_hashes

    # Owner edits after upload; the server changes both files.
    (work / "a.txt").write_bytes(b"local edit")
    _download(cfg, key, {"a.txt": b"remote edit", "b.txt": b"remote change"})

    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert report.conflicts == ("a.txt",)
    assert report.modified == ("b.txt",)

    first = apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1", report=report)
    assert first.applied == ("b.txt",)
    assert first.conflicts == ("a.txt",)
    assert first.rollback_id
    assert (work / "a.txt").read_bytes() == b"local edit"
    assert (work / "a.txt.conflict-base-1").read_bytes() == b"remote edit"
    assert (work / "b.txt").read_bytes() == b"remote change"

    # Re-applying after a fresh re-diff is a no-op and keeps the first rollback receipt.
    repeated = apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert repeated.applied == ()
    assert repeated.rollback_id is None
    assert (work / "b.txt").read_bytes() == b"remote change"

    # Reusing the already-applied report is refused: its images no longer describe the files.
    with pytest.raises(TransportError, match="changed since diff"):
        apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1", report=report)

    restored = rollback_local_diff(cfg, owner_id="owner-1", staging_id="base-1",
                                   rollback_id=first.rollback_id)
    assert restored.status == "rolled_back"
    assert "b.txt" in restored.applied
    assert (work / "b.txt").read_bytes() == b"base"
    assert not (work / "a.txt.conflict-base-1").exists()
    assert (work / "a.txt").read_bytes() == b"local edit"

    # A second full cycle uses the same immutable baseline and produces a distinct receipt.
    assert load_revision_baseline(cfg, work, "base-1", owner_id="owner-1") == baseline
    again = apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert again.conflicts == ("a.txt",)
    assert again.applied == ("b.txt",)
    assert again.rollback_id != first.rollback_id
    assert rollback_local_diff(cfg, owner_id="owner-1", staging_id="base-1",
                               rollback_id=again.rollback_id).status == "rolled_back"
    assert (work / "b.txt").read_bytes() == b"base"
    assert load_local_revision(work, "base-1").manifest_sha256 == revision.manifest_sha256


def test_repeated_rollback_is_a_verified_noop(env):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    _upload(cfg, key)
    (work / "a.txt").write_bytes(b"local edit")
    _download(cfg, key, {"a.txt": b"remote edit"})

    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert report.conflicts == ("a.txt",)
    first = apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1",
                             selected_files=["a.txt"], report=report)
    assert first.conflict_copies == ("a.txt.conflict-base-1",)
    assert (work / "a.txt").read_bytes() == b"local edit"
    rollback_id = first.rollback_id

    restored = rollback_local_diff(cfg, owner_id="owner-1", staging_id="base-1",
                                   rollback_id=rollback_id)
    assert restored.status == "rolled_back"
    assert restored.applied == ("a.txt.conflict-base-1",)
    assert not (work / "a.txt.conflict-base-1").exists()

    repeated = rollback_local_diff(cfg, owner_id="owner-1", staging_id="base-1",
                                   rollback_id=rollback_id)
    assert repeated.status == "rolled_back"
    assert repeated.applied == ()
    assert repeated.skipped == ("a.txt.conflict-base-1",)
    assert not repeated.conflicts
    assert (work / "a.txt").read_bytes() == b"local edit"


def test_foreign_receipt_is_refused_by_apply_before_any_write(env):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    _upload(cfg, key)
    _download(cfg, key, {"a.txt": b"remote edit"})
    _rewrite_receipt(work, server_id="srv-2")

    with pytest.raises(TransportError, match="another server"):
        apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert (work / "a.txt").read_bytes() == b"base"
    assert not (work / "a.txt.conflict-base-1").exists()
    assert not list((work / ".harness-staging" / "rollbacks").glob("*"))


def test_explicit_report_is_still_bound_to_the_receipt(env):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    _upload(cfg, key)
    (work / "a.txt").write_bytes(b"local edit")
    _download(cfg, key, {"a.txt": b"remote edit"})
    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert report.conflicts == ("a.txt",)

    _rewrite_receipt(work, owner_id="owner-2")
    with pytest.raises(TransportError, match="another owner or staging"):
        apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1", report=report)
    assert (work / "a.txt").read_bytes() == b"local edit"
    assert not (work / "a.txt.conflict-base-1").exists()
    assert not list((work / ".harness-staging" / "rollbacks").glob("*"))


@pytest.mark.parametrize("change", ["hashes", "revision", "removed"])
def test_apply_rejects_replaced_baseline_in_same_staging(env, change):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    _upload(cfg, key)
    _download(cfg, key, {"a.txt": b"remote edit"})
    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    assert report.modified == ("a.txt",)

    if change == "hashes":
        _rewrite_receipt(work, file_hashes={"a.txt": hashlib.sha256(b"older base").hexdigest()})
        assert compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1").conflicts == ("a.txt",)
    elif change == "revision":
        _rewrite_receipt(work, revision="different-revision")
    else:
        _receipt(work).unlink()

    with pytest.raises(TransportError, match="revision changed since diff"):
        apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1", report=report)
    assert (work / "a.txt").read_bytes() == b"base"
    assert not (work / ".harness-staging" / "rollbacks").exists()


def test_diff_remains_valid_after_identical_upload_retry(env):
    cfg, work, key = env
    (work / "a.txt").write_bytes(b"base")
    _upload(cfg, key)
    _download(cfg, key, {"a.txt": b"remote edit"})
    report = compute_local_diff(cfg, owner_id="owner-1", staging_id="base-1")
    _rewrite_receipt(work, created_at=0)
    _upload(cfg, key)
    assert load_local_revision(work, "base-1").created_at > 0

    result = apply_local_diff(cfg, owner_id="owner-1", staging_id="base-1", report=report)
    assert result.applied == ("a.txt",)
    assert (work / "a.txt").read_bytes() == b"remote edit"


@pytest.mark.parametrize("existing", [False, True])
def test_failed_download_never_replaces_published_staging(env, existing):
    cfg, work, key = env
    final = work / ".harness-staging" / "downloads" / "base-1"
    if existing:
        _download(cfg, key, {"original.txt": b"original"})

    def interrupted(argv, **_kwargs):
        (Path(argv[-1]) / "partial.txt").write_bytes(b"partial")
        return subprocess.CompletedProcess(argv, 23, stdout="", stderr="interrupted")

    with pytest.raises(TransportError, match="exited with code 23"):
        download_staging(cfg, owner_id="owner-1", staging_id="base-1",
                         key_resolver=lambda _: key, known_hosts_lines=[KNOWN_LINE], runner=interrupted)
    if existing:
        assert {p.name: p.read_bytes() for p in final.iterdir()} == {"original.txt": b"original"}
    else:
        assert not final.exists()
    assert not list(final.parent.glob(".dl-*"))

    _download(cfg, key, {"complete.txt": b"complete"})
    assert {p.name: p.read_bytes() for p in final.iterdir()} == {"complete.txt": b"complete"}
