"""Verified upload orchestration (register -> pinned rsync -> server verify -> activate) with a scripted registry.

The registry here is a state machine that mimics the A2 contract (statuses, revisions, idempotent command ids);
real SQL/HTTP is covered by the backend PG test and the real transport by the loopback test.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import uuid
from pathlib import Path

import pytest

from sqwidix.config import Config, SessionConfig, WorkspaceConfig
from sqwidix.owner_client import (
    HttpSwarmdeckClient, OwnerClientError, UploadRegistration, UploadStatus, _upload_status,
)
from sqwidix.profile import ProfileError, ServerProfile
from sqwidix.sync_preview import EXCLUDES
from sqwidix.sync_transport import (
    SourceChanged, TransportError, build_rsync_upload_argv, download_verified_result, resolve_transport_descriptor,
    snapshot_source,
)
from sqwidix.upload_client import Journal, UploadError, run_upload
from sqwidix.workspace_manifest import ManifestEntry, manifest_digest

OWNER = "owner-1"
OWNER_UUID = "00000000-0000-4000-8000-00000000b001"
NODE = "00000000-0000-4000-8000-00000000b002"
FP = "SHA256:" + "A" * 43
OTHER_FP = "SHA256:" + "B" * 43


def make_cfg(tmp_path: Path, **override):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    values = dict(owner_id=OWNER, server_id="srv-1", host="203.0.113.7", user="worker", workspace="/srv/ws",
                  fingerprint=FP, key_ref="k1", port=2222)
    node_id = override.pop("node_id", NODE)
    values.update(override)
    profile = ServerProfile(**values)
    cfg = Config(server=profile if node_id is None else profile.with_node_id(node_id), workspace=WorkspaceConfig(str(work)),
                 session=SessionConfig(str(tmp_path / "sessions")))
    return cfg, work


def write(work: Path, rel: str, data: bytes, mode: int = 0o644):
    path = work / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.chmod(path, mode)


def known_key(tmp_path: Path):
    """known_hosts line + key file whose fingerprint equals FP is impossible; pin the real one in profile."""
    import base64
    blob = b"synthetic-host-key-blob-for-pinning"
    line = "203.0.113.7 ssh-ed25519 " + base64.b64encode(blob).decode()
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    os.chmod(key, 0o600)
    return line, fp, key


class Registry:
    """In-memory A2 registry: one row per (command_id), revision bumps on every real transition."""

    def __init__(self, cfg: Config, *, descriptor_override=None, server_ok=True):
        self.cfg = cfg
        self.rows: dict[str, dict] = {}
        self.receipts: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.descriptor_override = descriptor_override or {}
        self.server_ok = server_ok  # whether staged bytes pass server verify
        self.drop: dict[str, int] = {}  # step -> number of responses to drop AFTER executing the effect
        self.reject: dict[str, str] = {}
        self.transferred = 0

    def _status(self, row) -> UploadStatus:
        return UploadStatus(
            upload_id=row["upload_id"], revision=str(row["revision"]), server_id=row["server_id"], state=row["state"],
            staging_id=row["staging_id"], manifest_sha256=row["manifest"], verified_manifest_sha256=row["verified"],
            files_count=row["files"], total_bytes=row["bytes"], workspace_revision=row["ref"],
            error_code=row["error"])

    def _drop(self, step):
        if self.drop.get(step, 0) > 0:
            self.drop[step] -= 1
            raise OwnerClientError(status=None, code="network_error", outcome_unknown=True)

    def register_upload(self, command_id, payload):
        self.calls.append(("register", command_id))
        replayed = command_id in self.receipts
        if not replayed:
            upload = str(uuid.uuid4())
            row = dict(upload_id=upload, revision=1, server_id=payload["server_id"], state="registered",
                       staging_id="stg-" + uuid.uuid4().hex, manifest=payload["manifest_sha256"], verified=None,
                       files=payload["files_count"], bytes=payload["total_bytes"], ref=None, error=None)
            self.rows[upload] = row
            self.receipts[command_id] = row
        row = self.receipts[command_id]
        self._drop("register")
        profile = self.cfg.server
        desc = {"version": 1, "node_id": NODE, "host": profile.host, "user": profile.user, "port": profile.port,
                "fingerprint": profile.fingerprint,
                "staging_locator": f"{OWNER_UUID}/{NODE}/{row['staging_id']}", "staging_id": row["staging_id"],
                "credential_resolver": "roy-node-ssh-v1", **self.descriptor_override}
        return UploadRegistration(self._status(row), desc, replayed)

    def upload_status(self, upload_id):
        self.calls.append(("status", upload_id))
        return self._status(self.rows[upload_id])

    def _step(self, name, upload_id, command_id, expected):
        self.calls.append((name, command_id))
        if name in self.reject:
            raise OwnerClientError(status=409, code=self.reject[name])
        row = self.rows[upload_id]
        key = (name, command_id)
        if key in self.receipts:
            return self._status(self.receipts[key])
        if str(row["revision"]) != expected:
            raise OwnerClientError(status=409, code="stale_revision")
        if name == "verify":
            assert row["state"] in ("registered", "staging")
            if self.server_ok and self.transferred:
                row.update(state="verified", verified=row["manifest"], error=None)
            else:
                row.update(state="staging", error="verify_missing_file")
        else:
            assert row["state"] == "verified"
            row.update(state="active", ref=f"rev-{uuid.UUID(upload_id).hex}-g1")
        row["revision"] += 1
        self.receipts[key] = dict(row)
        self._drop(name)
        return self._status(row)

    def verify_upload(self, upload_id, command_id, expected):
        return self._step("verify", upload_id, command_id, expected)

    def activate_upload(self, upload_id, command_id, expected):
        return self._step("activate", upload_id, command_id, expected)


def runner_for(registry: Registry, log: list):
    def run(argv, **kw):
        log.append(list(argv))
        assert "--ignore-existing" not in argv
        assert any(a.startswith("--rsh=") and "StrictHostKeyChecking=yes" in a for a in argv)
        registry.transferred += 1
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    return run


def go(tmp_path, registry=None, **kw):
    line, fp, key = known_key(tmp_path)
    cfg, work = make_cfg(tmp_path, fingerprint=fp, host="203.0.113.7")
    return cfg, work, line, key


def start(tmp_path, *, files=None, **registry_kw):
    cfg, work, line, key = go(tmp_path)
    for rel, data in (files or {"a.py": b"print(1)\n", "d/b.txt": b"hello"}).items():
        write(work, rel, data)
    registry = Registry(cfg, **registry_kw)
    log: list = []
    args = dict(owner_id=OWNER, staging_label="lbl", key_resolver=lambda ref: key, known_hosts_lines=[line],
                runner=runner_for(registry, log), sleep=lambda s: None)
    return cfg, work, registry, log, args


def test_happy_path_reports_active_only_from_registry_status(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    out = run_upload(cfg, registry, **args)
    assert out.active and out.state == "active" and not out.unknown_effect and not out.source_changed
    assert out.workspace_revision.startswith("rev-") and out.verified_manifest_sha256 == out.manifest_sha256
    assert [c[0] for c in registry.calls if c[0] in ("register", "verify", "activate")] == ["register", "verify", "activate"]
    assert len(log) == 1 and log[0][-1].endswith(f"/staging/{OWNER_UUID}/{NODE}/{out.staging_id}/")
    assert "--delete" in log[0] and "--files-from=-" not in log[0]


def test_rsync_exit_zero_without_server_verification_is_never_success(tmp_path):
    cfg, work, registry, log, args = start(tmp_path, server_ok=False)
    out = run_upload(cfg, registry, **args)
    assert not out.active and out.state == "staging" and out.error_code == "verify_missing_file"
    assert out.workspace_revision is None
    assert len(log) == 3  # bounded retry rounds, each verified by the server, then reported as it is
    assert not any(c[0] == "activate" for c in registry.calls)


def test_lost_register_response_replays_the_same_command_and_gets_one_upload(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    registry.drop["register"] = 1
    out = run_upload(cfg, registry, **args)
    ids = [c[1] for c in registry.calls if c[0] == "register"]
    assert len(ids) == 2 and ids[0] == ids[1]
    assert len(registry.rows) == 1 and out.active


def test_persistently_lost_register_is_unknown_and_next_run_reuses_the_command(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    registry.drop["register"] = 99
    out = run_upload(cfg, registry, **args)
    assert out.state == "unknown" and out.unknown_effect == "register" and not out.active and log == []
    first = {c[1] for c in registry.calls if c[0] == "register"}
    assert len(first) == 1
    registry.drop["register"] = 0
    again = run_upload(cfg, registry, **args)
    assert again.active and {c[1] for c in registry.calls if c[0] == "register"} == first
    assert len(registry.rows) == 1


def test_lost_verify_and_activate_responses_are_read_from_status_not_guessed(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    registry.drop["verify"] = 1
    registry.drop["activate"] = 1
    out = run_upload(cfg, registry, **args)
    assert out.active
    assert sum(1 for c in registry.calls if c[0] == "verify") == 1  # effect proven by status, no blind replay
    assert sum(1 for c in registry.calls if c[0] == "activate") == 1
    assert len(log) == 1


def test_unreachable_verify_stays_unknown_until_reconciled(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    original = registry.verify_upload

    def never(upload_id, command_id, expected):
        registry.calls.append(("verify", command_id))
        raise OwnerClientError(status=None, code="network_error", outcome_unknown=True)

    registry.verify_upload = never
    out = run_upload(cfg, registry, **args)
    assert out.state == "unknown" and out.unknown_effect == "verify" and not out.active
    assert out.upload_id and out.workspace_revision is None
    registry.verify_upload = original
    final = run_upload(cfg, registry, **args)
    assert final.active and len(registry.rows) == 1


def test_changed_manifest_registers_a_new_upload_with_a_new_staging(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    first = run_upload(cfg, registry, **args)
    write(work, "a.py", b"print(2)\n")
    second = run_upload(cfg, registry, **args)
    assert first.active and second.active
    assert first.manifest_sha256 != second.manifest_sha256
    assert first.upload_id != second.upload_id and first.staging_id != second.staging_id
    assert log[0][-1] != log[1][-1]


def test_same_manifest_rerun_returns_existing_operation_without_new_staging(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    first = run_upload(cfg, registry, **args)
    again = run_upload(cfg, registry, **args)
    assert again.upload_id == first.upload_id and again.active and len(log) == 1 and len(registry.rows) == 1


def test_expected_digest_mismatch_is_an_explicit_source_changed_without_effects(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    out = run_upload(cfg, registry, expected_manifest_sha256="0" * 64, **args)
    assert out.state == "source_changed" and out.source_changed and not out.active
    assert registry.calls == [] and log == []


def test_source_edit_during_upload_is_reported_even_though_snapshot_bytes_were_sent(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    inner = args["runner"]

    def edit_then_run(argv, **kw):
        write(work, "a.py", b"changed while uploading\n")
        return inner(argv, **kw)

    args["runner"] = edit_then_run
    out = run_upload(cfg, registry, **args)
    assert out.active and out.source_changed  # server holds the previewed bytes; the live source has moved on


def test_descriptor_for_another_host_or_key_is_refused_before_any_transfer(tmp_path):
    for override in (dict(host="198.51.100.9"), dict(fingerprint=OTHER_FP), dict(port=22), dict(user="root")):
        sub = tmp_path / sorted(override)[0]
        sub.mkdir()
        cfg, work, registry, log, args = start(sub, descriptor_override=override)
        with pytest.raises(UploadError):
            run_upload(cfg, registry, **args)
        assert log == []


def test_profile_without_node_mapping_cannot_register(tmp_path):
    line, fp, key = known_key(tmp_path)
    cfg, work = make_cfg(tmp_path, fingerprint=fp, node_id=None)
    write(work, "a.txt", b"a")
    with pytest.raises(UploadError, match="node_id"):
        run_upload(cfg, Registry(cfg), owner_id=OWNER, staging_label="lbl", key_resolver=lambda r: key,
                   known_hosts_lines=[line])


def test_registry_describing_another_manifest_is_rejected(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    original = registry.register_upload

    def lying(command_id, payload):
        return original(command_id, {**payload, "manifest_sha256": "f" * 64})

    registry.register_upload = lying
    with pytest.raises(UploadError, match="does not describe"):
        run_upload(cfg, registry, **args)
    assert log == []


def test_terminal_failed_operation_is_never_reused(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    original = registry.register_upload

    def failed(command_id, payload):
        reg = original(command_id, payload)
        registry.rows[reg.status.upload_id]["state"] = "expired"
        return reg

    registry.register_upload = failed
    out = run_upload(cfg, registry, **args)
    assert out.state == "expired" and not out.active and log == []
    registry.register_upload = original
    ids_before = {c[1] for c in registry.calls if c[0] == "register"}
    fresh = run_upload(cfg, registry, **args)
    assert fresh.active and {c[1] for c in registry.calls if c[0] == "register"} - ids_before


def test_concurrent_run_of_the_same_snapshot_is_refused_by_journal_lock(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    snap = snapshot_source(cfg, owner_id=OWNER, staging_id="lbl")
    from sqwidix.upload_client import journal_path
    path = journal_path(cfg, NODE, snap.manifest_sha256)
    try:
        with Journal(path):
            with pytest.raises(UploadError, match="running"):
                run_upload(cfg, registry, snapshot=snap, **args)
    finally:
        snap.cleanup()


# --- result download: new staging, hash verification before diff ------------------------------------

def _download(cfg, line, key, files, expected, staging="res-1", source=None, runner=None):
    def default_runner(argv, **kw):
        target = Path(argv[-1].rstrip("/"))
        for rel, data in files.items():
            write(target, rel, data)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return download_verified_result(
        cfg, owner_id=OWNER, staging_id=staging, remote_source=source or "worker@203.0.113.7:/srv/ws/results/r1/",
        expected=expected, key_resolver=lambda r: key, known_hosts_lines=[line], runner=runner or default_runner)


def entries_of(files):
    return [ManifestEntry(p, len(d), hashlib.sha256(d).hexdigest(), 0o644) for p, d in files.items()]


def test_download_publishes_for_diff_only_after_manifest_match(tmp_path):
    from sqwidix.sync_transport import compute_local_diff
    cfg, work, line, key = go(tmp_path)
    write(work, "a.py", b"local\n")
    files = {"a.py": b"remote\n", "new/b.txt": b"b"}
    result = _download(cfg, line, key, files, entries_of(files))
    assert set(result.files) == set(files) and Path(result.local_staging_dir).name == "res-1"
    diff = compute_local_diff(cfg, owner_id=OWNER, staging_id="res-1")
    assert diff.added == ("new/b.txt",)
    assert not list((work / ".harness-staging" / "incoming").iterdir())


@pytest.mark.parametrize("mutation", ["extra", "missing", "content", "symlink", "mode", "excluded"])
def test_download_rejects_unverified_results_and_leaves_no_diffable_staging(tmp_path, mutation):
    cfg, work, line, key = go(tmp_path)
    expected = {"a.py": b"one", "b.py": b"two"}
    served = dict(expected)
    if mutation == "extra":
        served["c.py"] = b"surprise"
    elif mutation == "missing":
        served.pop("b.py")
    elif mutation == "content":
        served["b.py"] = b"TWO"
    elif mutation == "excluded":
        served["nested/notes.ENV"] = b"synthetic excluded file"

    def runner(argv, **kw):
        target = Path(argv[-1].rstrip("/"))
        for rel, data in served.items():
            write(target, rel, data)
        if mutation == "symlink":
            (target / "link").symlink_to("/etc/hostname")
        elif mutation == "mode":
            (target / "b.py").chmod(0o755)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(TransportError):
        _download(cfg, line, key, served, entries_of(expected), runner=runner)
    assert not (work / ".harness-staging" / "downloads" / "res-1").exists()
    assert not list((work / ".harness-staging" / "incoming").iterdir())


def test_download_race_creating_staging_mid_transfer_never_overwrites_it(tmp_path):
    cfg, work, line, key = go(tmp_path)
    final = work / ".harness-staging" / "downloads" / "res-race"

    def runner(argv, **kw):
        target = Path(argv[-1].rstrip("/"))
        write(target, "a.py", b"x")
        final.mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(TransportError, match="already exists"):
        _download(cfg, line, key, {"a.py": b"x"}, entries_of({"a.py": b"x"}),
                  staging="res-race", runner=runner)
    assert final.is_dir() and not list(final.iterdir())
    assert not list((work / ".harness-staging" / "incoming").iterdir())


def test_download_never_overwrites_an_existing_staging_and_stays_in_the_server_workspace(tmp_path):
    cfg, work, line, key = go(tmp_path)
    files = {"a.py": b"x"}
    _download(cfg, line, key, files, entries_of(files))
    with pytest.raises(TransportError, match="already exists"):
        _download(cfg, line, key, files, entries_of(files))
    with pytest.raises(TransportError, match="outside"):
        _download(cfg, line, key, files, entries_of(files), staging="res-2", source="worker@203.0.113.7:/etc/")
    with pytest.raises(TransportError, match="outside"):
        _download(cfg, line, key, files, entries_of(files), staging="res-3", source="evil@203.0.113.7:/srv/ws/x/")


def test_verified_download_does_not_replace_concurrently_published_empty_staging(tmp_path):
    cfg, work, line, key = go(tmp_path)
    files = {"a.py": b"second result"}
    published = work / ".harness-staging" / "downloads" / "res-1"

    def runner(argv, **kw):
        first = _download(cfg, line, key, {}, [])
        assert Path(first.local_staging_dir) == published
        assert first.files == ()
        write(Path(argv[-1]), "a.py", files["a.py"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    with pytest.raises(TransportError, match="already exists"):
        _download(cfg, line, key, files, entries_of(files), runner=runner)
    assert list(published.iterdir()) == []
    assert list((work / ".harness-staging" / "incoming").iterdir()) == []


def test_snapshot_temp_base_falls_back_when_default_has_no_space(tmp_path, monkeypatch):
    from sqwidix import sync_transport

    default, alternate = tmp_path / "primary", tmp_path / "alternate"
    default.mkdir()
    alternate.mkdir()
    probe = sync_transport.shutil.disk_usage
    monkeypatch.setattr(sync_transport.shutil, "disk_usage", lambda path: probe(path)._replace(free=int(path == alternate)))

    assert sync_transport._pick_snapshot_temp_base((default, alternate), min_free=1) == alternate
    assert list(alternate.iterdir()) == []


@pytest.mark.parametrize("path", ["/srv/ws/../../etc/", "/srv/ws/results/../../x/", "/srv/ws//results/", "/srv/ws/./r/",
                                  "/srv/wsX/r/", "/srv/ws/", "/srv/ws", "/srv/", "srv/ws/r/", "/srv/ws/r\\x/"])
def test_download_source_is_checked_by_path_components(tmp_path, path):
    cfg, work, line, key = go(tmp_path)
    files = {"a.py": b"x"}
    ran = []
    def runner(argv, **kw):
        ran.append(argv)
        raise AssertionError("rsync must not run")
    with pytest.raises(TransportError, match="outside"):
        _download(cfg, line, key, files, entries_of(files), staging="res-9", source="worker@203.0.113.7:" + path,
                  runner=runner)
    assert not ran


# --- owner client: typed registry methods keep the existing auth/error policy -------------------------

def test_owner_client_command_ids_must_be_uuids_and_revisions_decimal():
    client = HttpSwarmdeckClient("https://owner.invalid")
    up = str(uuid.uuid4())
    with pytest.raises(ValueError):
        client.verify_upload(up, "not-a-uuid", "1")
    with pytest.raises(ValueError):
        client.activate_upload(up, str(uuid.uuid4()), "one")
    with pytest.raises(ValueError):
        client.upload_status("label")
    with pytest.raises(ValueError):
        client.register_upload("x", {})


def test_owner_client_post_is_not_retried_and_non_completed_receipt_is_unknown():
    from test_owner_http_client import make_client, auth_responder  # reuse the real urllib stack
    calls = []

    def responder(request):
        if request.selector.startswith("/api/auth"):
            return auth_responder(request)
        calls.append(request.selector)
        return 200, {"schema_version": "0.2", "status": "accepted", "result": {}}, []

    client, _ = make_client(responder)
    client.login("synthetic-password-value")
    with pytest.raises(OwnerClientError) as caught:
        client.verify_upload(str(uuid.uuid4()), str(uuid.uuid4()), "1")
    assert caught.value.outcome_unknown and len(calls) == 1


def test_profile_node_mapping_does_not_change_the_config_shape():
    from dataclasses import asdict
    plain = ServerProfile(owner_id=OWNER, server_id="s", host="203.0.113.7", user="w", workspace="/srv/ws",
                          fingerprint=FP, key_ref="k")
    mapped = plain.with_node_id(NODE)
    assert asdict(plain).keys() <= asdict(mapped).keys() and mapped.require_node_id() == NODE
    with pytest.raises(ProfileError):
        plain.require_node_id()
    with pytest.raises(ProfileError):
        plain.with_node_id("srv-1")


def test_ipv6_profile_descriptor_passes_the_transfer_policy_and_builds_a_confined_argv(tmp_path):
    from sqwidix.sync_preview import OfflinePreview
    from sqwidix.sync_transport import _check_transfer_policy

    cfg, _ = make_cfg(tmp_path, host="::1")
    locator = f"{OWNER_UUID}/{NODE}/stg-{uuid.uuid4().hex}"
    desc = {"version": 1, "node_id": NODE, "host": "::1", "user": "worker", "port": 2222, "fingerprint": FP,
            "staging_locator": locator, "staging_id": locator.rsplit("/", 1)[1],
            "credential_resolver": "roy-node-ssh-v1"}
    target = resolve_transport_descriptor(cfg.server, desc)
    assert target.destination == f"worker@[::1]:/srv/ws/staging/{locator}/"
    ssh = ("ssh", "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null")
    preview = OfflinePreview(source=str(tmp_path), destination=target.destination, files=(), excluded_count=0,
                             rsync_argv_template=(), ssh_argv_template=())
    argv = build_rsync_upload_argv(preview, ssh, dry_run=False, mirror=True)
    assert argv[-1] == target.destination
    _check_transfer_policy(argv, target)
    other = target.__class__(f"worker@[::1]:/srv/ws/staging/{OWNER_UUID}/{NODE}/", target.staging_id,
                             target.staging_locator, target.credential_resolver, target.node_id)
    with pytest.raises(TransportError):
        _check_transfer_policy(build_rsync_upload_argv(
            preview.__class__(**{**preview.__dict__, "destination": other.destination}), ssh, dry_run=False, mirror=True), other)


def _ipv6_download(tmp_path, source):
    import base64
    blob = b"synthetic-host-key-blob-for-pinning"
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    line = "::1 ssh-ed25519 " + base64.b64encode(blob).decode()
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    os.chmod(key, 0o600)
    cfg, work = make_cfg(tmp_path, host="::1", fingerprint=fp)
    files = {"a.py": b"remote\n"}
    ran = []

    def runner(argv, **kw):
        ran.append(argv)
        write(Path(argv[-1].rstrip("/")), "a.py", files["a.py"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    result = _download(cfg, line, key, files, entries_of(files), source=source, runner=runner)
    return result, ran, cfg


def test_ipv6_download_source_is_accepted_for_the_selected_node(tmp_path):
    cfg, _ = make_cfg(tmp_path, host="::1")
    source = f"{cfg.server.rsync_address}:/srv/ws/results/r1/"
    assert source.startswith("worker@[::1]:/")
    result, ran, _ = _ipv6_download(tmp_path, source)
    assert result is not None and set(result.files) == {"a.py"} and len(ran) == 1
    assert ran[0][-2] == source


@pytest.mark.parametrize("source", [
    "worker@[::2]:/srv/ws/results/r1/",       # different address
    "worker@[::1:/srv/ws/results/r1/",        # malformed bracket
    "worker@::1:/srv/ws/results/r1/",         # unbracketed literal
    "worker@[::1]:/srv/ws/../etc/",           # traversal after a correct address
    "other@[::1]:/srv/ws/results/r1/",        # different user
])
def test_ipv6_download_source_rejects_other_addresses(tmp_path, source):
    with pytest.raises(TransportError, match="outside"):
        _ipv6_download_strict(tmp_path, source)


def _ipv6_download_strict(tmp_path, source):
    import base64
    blob = b"synthetic-host-key-blob-for-pinning"
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    line = "::1 ssh-ed25519 " + base64.b64encode(blob).decode()
    key = tmp_path / "id_synthetic"
    key.write_text("synthetic\n")
    os.chmod(key, 0o600)
    cfg, _ = make_cfg(tmp_path, host="::1", fingerprint=fp)

    def runner(argv, **kw):
        raise AssertionError("rsync must not run")

    files = {"a.py": b"x"}
    return _download(cfg, line, key, files, entries_of(files), source=source, runner=runner)


def test_mkpath_directory_race_is_retried_but_other_rsync_failures_are_not(tmp_path):
    cfg, work, registry, log, args = start(tmp_path)
    base = args["runner"]
    state = {"n": 0}

    def racy(argv, **kw):
        state["n"] += 1
        if state["n"] == 1:
            return subprocess.CompletedProcess(argv, 11, stdout="", stderr='rsync: mkdir "/x/" failed: File exists (17)')
        return base(argv, **kw)

    out = run_upload(cfg, registry, **{**args, "runner": racy})
    assert out.active and state["n"] == 2

    other = tmp_path / "other"
    other.mkdir()
    cfg, work, registry, log, args = start(other)
    calls = []

    def broken(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 11, stdout="", stderr="rsync: write failed: No space left (28)")

    with pytest.raises(TransportError, match="code 11"):
        run_upload(cfg, registry, **{**args, "runner": broken})
    assert len(calls) == 1
