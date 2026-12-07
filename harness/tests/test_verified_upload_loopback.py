"""Real loopback sshd + rsync (private, synthetic ephemeral keys) against the real server-side WorkspaceStore.

Nothing about the transport is replaced: ssh, rsync and sshd are the installed binaries, the pinned host key is
the sshd host key, and "server bytes" are read back by the production `WorkspaceStore.stage_copy`.
A missing sshd/rsync/ssh-keygen is a failure of this gate (blocked capability), never a skip.

The sshd also needs a tiny preloaded shim that neutralises `setgroups` and the locked account of sandboxed runners;
building it needs a C compiler and libc development headers. A host without them cannot exercise this gate at all,
so the whole module is skipped at collection with the probe's reason. `SWARMDECK_SHIM_REQUIRED=1` (set in CI, where
the headers are installed) turns that skip back into a failure, so the gate can never disappear silently.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pwd
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqwidix.cli import main

from sqwidix.config import Config, SessionConfig, WorkspaceConfig
from sqwidix.profile import ServerProfile
from sqwidix.server_runtime import compute_result
from sqwidix.sync_transport import (
    SourceChanged,
    TransportError,
    apply_local_diff,
    compute_local_diff,
    download_staging,
    download_verified_result,
    dry_run_preview,
    fingerprint_from_known_hosts_line,
    resolve_transport_descriptor,
    rollback_local_diff,
    snapshot_source,
    upload_snapshot,
    upload_staging,
)
from sqwidix.workspace_manifest import ManifestEntry
from swarmdeck.services.harness_workspace_store import WorkspaceStore

SSHD = "/usr/sbin/sshd"
OWNER_UUID = "00000000-0000-4000-8000-00000000a001"
NODE_UUID = "00000000-0000-4000-8000-00000000a002"
SHIM_C = r"""
#define _GNU_SOURCE
#include <pwd.h>
#include <shadow.h>
#include <dlfcn.h>
#include <grp.h>
int setgroups(size_t n, const gid_t *l){ return 0; }
static struct spwd sp;
struct spwd *getspnam(const char *n){ sp.sp_namp=(char*)n; sp.sp_pwdp="NP"; sp.sp_lstchg=-1; sp.sp_min=-1;
  sp.sp_max=-1; sp.sp_warn=-1; sp.sp_inact=-1; sp.sp_expire=-1; return &sp; }
static struct passwd *fix(struct passwd *p){ if(p){ p->pw_shell="/bin/sh"; p->pw_dir="/tmp"; } return p; }
struct passwd *getpwnam(const char *n){ struct passwd *(*f)(const char*)=dlsym(RTLD_NEXT,"getpwnam"); return fix(f(n)); }
struct passwd *getpwuid(uid_t u){ struct passwd *(*f)(uid_t)=dlsym(RTLD_NEXT,"getpwuid"); return fix(f(u)); }
"""

SHIM_REQUIRED_ENV = "SWARMDECK_SHIM_REQUIRED"
SHIM_INCLUDES = ("pwd.h", "shadow.h", "dlfcn.h", "grp.h")


def _shim_toolchain() -> tuple[str | None, str]:
    """Build a throwaway probe with the shim's includes: (compiler, "") or (None, why the shim cannot be built)."""
    compiler = shutil.which("gcc") or shutil.which("cc")
    if not compiler:
        return None, "no C compiler (gcc/cc) on PATH, so the sshd setgroups/getspnam shim cannot be built"
    with tempfile.TemporaryDirectory(prefix="swarmdeck-shim-probe-") as tmp:
        source, library = Path(tmp) / "probe.c", Path(tmp) / "probe.so"
        source.write_text("#define _GNU_SOURCE\n" + "".join(f"#include <{name}>\n" for name in SHIM_INCLUDES)
                          + "int main(void){ return 0; }\n")
        try:
            build = subprocess.run([compiler, "-shared", "-fPIC", "-o", str(library), str(source), "-ldl"],
                                   capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            return None, f"probe compile with {compiler} could not run: {exc}"
    if build.returncode == 0:
        return compiler, ""
    first = next((line.strip() for line in (build.stderr or build.stdout).splitlines() if line.strip()), "")
    headers = ", ".join(SHIM_INCLUDES)
    return None, (f"{compiler} cannot compile a probe including {headers} "
                  f"(libc development headers missing?): {first or 'unknown error'}")


GCC, SHIM_UNAVAILABLE = _shim_toolchain()
if GCC is None:
    if os.environ.get(SHIM_REQUIRED_ENV) == "1":
        pytest.fail(f"{SHIM_REQUIRED_ENV}=1 but the loopback sshd shim is unavailable: {SHIM_UNAVAILABLE}",
                    pytrace=False)
    pytest.skip(f"loopback sshd shim unavailable: {SHIM_UNAVAILABLE}", allow_module_level=True)


def _need(binary: str) -> str:
    path = shutil.which(binary) or (binary if os.path.exists(binary) else None)
    assert path, f"capability missing: {binary} (G2 blocked, not skipped)"
    return path


def _run(*argv: str) -> str:
    return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=60).stdout


@dataclass
class Loopback:
    root: Path
    server_root: Path
    store: WorkspaceStore
    key_file: Path
    known_hosts: list[str]
    fingerprint: str
    port: int
    user: str
    versions: dict[str, str]

    def profile(self, **override) -> ServerProfile:
        values = dict(owner_id="owner-1", server_id="srv-1", host="127.0.0.1", user=self.user,
                      workspace=str(self.server_root), fingerprint=self.fingerprint, key_ref="loopback-key",
                      port=self.port)
        node_id = override.pop("node_id", NODE_UUID)
        values.update(override)
        profile = ServerProfile(**values)
        return profile if node_id is None else profile.with_node_id(node_id)

    def config(self, work: Path, **override) -> Config:
        work.mkdir(exist_ok=True)
        return Config(server=self.profile(**override), workspace=WorkspaceConfig(str(work)),
                      session=SessionConfig(str(self.root / "sessions")))

    def locator(self, staging_id: str) -> str:
        return f"{OWNER_UUID}/{NODE_UUID}/{staging_id}"

    def descriptor(self, staging_id: str, **override) -> dict:
        value = {"version": 1, "node_id": NODE_UUID, "host": "127.0.0.1", "user": self.user, "port": self.port,
                 "fingerprint": self.fingerprint, "staging_locator": self.locator(staging_id),
                 "staging_id": staging_id, "credential_resolver": "roy-node-ssh-v1"}
        value.update(override)
        return value

    def staging_dir(self, staging_id: str) -> Path:
        return self.server_root / "staging" / self.locator(staging_id)


def new_staging_id() -> str:
    return "stg-" + uuid.uuid4().hex


@pytest.fixture(scope="module")
def loopback(tmp_path_factory):
    sshd, rsync = _need(SSHD), _need("rsync")
    ssh, keygen = _need("ssh"), _need("ssh-keygen")
    root = tmp_path_factory.mktemp("lb")
    keys = root / "keys"
    keys.mkdir(mode=0o700)
    _run(keygen, "-q", "-t", "ed25519", "-N", "", "-C", "synthetic-host", "-f", str(keys / "host"))
    _run(keygen, "-q", "-t", "ed25519", "-N", "", "-C", "synthetic-client", "-f", str(keys / "client"))
    (keys / "authorized_keys").write_text((keys / "client.pub").read_text())
    os.chmod(keys / "authorized_keys", 0o600)
    host_pub = (keys / "host.pub").read_text().split()
    user = pwd.getpwuid(os.getuid()).pw_name
    env = dict(os.environ)
    # The module-level probe proved this compiler can build the shim's headers; sandboxed runners forbid setgroups
    # and lock the account, and the shim neutralises exactly those two facts. A build failure here is still a failure.
    (keys / "shim.c").write_text(SHIM_C)
    build = subprocess.run([GCC, "-shared", "-fPIC", "-o", str(keys / "shim.so"), str(keys / "shim.c"), "-ldl"],
                           capture_output=True, text=True, timeout=60)
    assert build.returncode == 0, build.stderr
    env["LD_PRELOAD"] = str(keys / "shim.so")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    (keys / "sshd_config").write_text("\n".join([
        f"Port {port}", "ListenAddress 127.0.0.1", f"HostKey {keys / 'host'}", f"PidFile {keys / 'pid'}",
        f"AuthorizedKeysFile {keys / 'authorized_keys'}", "PasswordAuthentication no",
        "KbdInteractiveAuthentication no", "UsePAM no", "StrictModes no", f"AllowUsers {user}", ""]))
    log = open(keys / "sshd.log", "wb")
    server = subprocess.Popen([sshd, "-f", str(keys / "sshd_config"), "-D", "-e"], env=env, stdout=log, stderr=log)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert server.poll() is None, "sshd exited: " + (keys / "sshd.log").read_text(errors="replace")[-800:]
                time.sleep(0.1)
        else:
            raise AssertionError("sshd did not start listening")
        key_file = keys / "client"
        os.chmod(key_file, 0o600)
        line = f"[127.0.0.1]:{port} {host_pub[0]} {host_pub[1]}"
        server_root = root / "server"
        server_root.mkdir()
        store = WorkspaceStore(server_root)
        versions = {
            "sshd": subprocess.run([sshd, "-V"], capture_output=True, text=True).stderr.strip().splitlines()[0],
            "ssh": subprocess.run([ssh, "-V"], capture_output=True, text=True).stderr.strip(),
            "rsync": _run(rsync, "--version").splitlines()[0],
        }
        yield Loopback(root, server_root, store, key_file, [line], fingerprint_from_known_hosts_line(line),
                       port, user, versions)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        log.close()


def make_source(work: Path, files: dict[str, tuple[bytes, int]]) -> None:
    for rel, (data, mode) in files.items():
        path = work / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, mode)


FILES = {
    "src/main.py": (b"print('v1')\n", 0o644),
    "run.sh": (b"#!/bin/sh\necho hi\n", 0o755),
    "docs/readme.txt": (b"hello\n", 0o600),
    "data/blob.bin": (bytes(range(256)) * 40, 0o444),
}


def push(lb: Loopback, cfg: Config, snap, staging_id: str, **kw):
    target = resolve_transport_descriptor(cfg.server, lb.descriptor(staging_id))
    return upload_snapshot(cfg, snap, target, key_resolver=lambda ref: lb.key_file,
                           known_hosts_lines=lb.known_hosts, **kw)


def server_finding(lb: Loopback, snap, staging_id: str):
    """The production server read of the bytes that really sit in staging (fresh process-independent read)."""
    finding, tmp = lb.store.stage_copy(lb.locator(staging_id), staging_id, snap.entries)
    if tmp is not None:
        lb.store.discard_tmp(tmp)
    return finding


def tree(path: Path) -> dict[str, bytes]:
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in sorted(path.rglob("*")) if p.is_file()}


def test_versions_are_recorded(loopback):
    assert all(loopback.versions.values()), loopback.versions
    print("EVIDENCE binaries:", loopback.versions, "address: 127.0.0.1:%d" % loopback.port)


def test_cli_download_retry_diff_apply_and_rollback_over_ssh(loopback, tmp_path):
    work = tmp_path / "workspace"
    cfg = loopback.config(work)
    hosts = tmp_path / "known_hosts"
    hosts.write_text("\n".join(loopback.known_hosts) + "\n")
    config = tmp_path / "profile.toml"
    config.write_text(
        f'[workspace]\nroot = "{work}"\n[session]\ndir = "{cfg.session.dir}"\n'
        f'[server]\nowner_id = "owner-1"\nserver_id = "srv-1"\nhost = "127.0.0.1"\n'
        f'port = {loopback.port}\nuser = "{loopback.user}"\nworkspace = "{loopback.server_root}"\n'
        f'fingerprint = "{loopback.fingerprint}"\nkey_ref = "loopback-key"\n'
    )
    sid = new_staging_id()
    remote = loopback.server_root / "staging" / sid

    def sync(command, *options, expected=0):
        out, err = io.StringIO(), io.StringIO()
        ssh = ("--key-file", str(loopback.key_file), "--known-hosts", str(hosts))
        code = main(["sync", command, "--config", str(config), "--staging-id", sid, "--json", *options,
                     *(ssh if command in {"upload", "download"} else ())], stdout=out, stderr=err)
        assert code == expected, (command, out.getvalue(), err.getvalue())
        print(f"EVIDENCE sync {command}: exit={code}")
        return json.loads(out.getvalue()) if command not in {"upload", "download"} else out.getvalue()

    (work / "conflict.txt").write_bytes(b"base")
    (work / "gone.txt").write_bytes(b"original")
    sync("upload")
    assert tree(remote) == {"conflict.txt": b"base", "gone.txt": b"original"}
    (work / "conflict.txt").write_bytes(b"local edit")
    (remote / "conflict.txt").write_bytes(b"server edit")
    (remote / "gone.txt").unlink()
    (remote / "blob.bin").write_bytes(b"\x00\xff")
    sync("download")
    sync("download")  # actual atomic exchange of the already populated staging
    diff = sync("diff", "--fail-on-conflict", expected=3)
    assert diff["conflicts"] == ["conflict.txt"]
    assert diff["deleted"] == ["gone.txt"]
    assert diff["added"] == ["blob.bin"]
    args = ("--files", "conflict.txt", "gone.txt", "blob.bin")
    applied = sync("apply", *args)
    assert set(applied["applied"]) == {"blob.bin", "gone.txt"}
    assert (work / "blob.bin").read_bytes() == b"\x00\xff"
    assert (work / f"conflict.txt.conflict-{sid}").read_bytes() == b"server edit"
    assert not (work / "gone.txt").exists()
    assert sync("apply", *args)["rollback_id"] is None
    rollback_args = ("--rollback-id", applied["rollback_id"])
    assert sync("rollback", *rollback_args)["status"] == "rolled_back"
    assert sync("rollback", *rollback_args)["applied"] == []
    assert (work / "gone.txt").read_bytes() == b"original"
    assert (work / "conflict.txt").read_bytes() == b"local edit"
    assert not (work / "blob.bin").exists()
    assert not (work / f"conflict.txt.conflict-{sid}").exists()
def test_real_dry_run_preview_lists_new_files_and_does_not_create_staging(loopback, tmp_path):
    """Preview is a real pinned rsync --dry-run: it names the upload set without creating staging."""
    cfg = loopback.config(tmp_path / "w")
    make_source(Path(cfg.workspace.root), {"a.txt": (b"a\n", 0o644), "nested/b.bin": (b"b", 0o600)})
    sid = new_staging_id()
    result = dry_run_preview(
        cfg, owner_id="owner-1", staging_id=sid,
        key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
    )
    assert result.preview.files == ("a.txt", "nested/b.bin")
    assert set(result.added) == {"a.txt", "nested/b.bin"}
    assert result.updated == ()
    # A dry run must not leave a server-side staging directory behind.
    assert not (loopback.server_root / "staging" / sid).exists()


def test_pinned_fingerprint_success_and_server_bytes_match_manifest(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    make_source(Path(cfg.workspace.root), FILES)
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    sid = new_staging_id()
    try:
        result = push(loopback, cfg, snap, sid)
        assert result.manifest_sha256 == snap.manifest_sha256 and result.files_count == len(FILES)
        finding = server_finding(loopback, snap, sid)
        assert finding.ok, finding
        assert finding.digest == snap.manifest_sha256  # server-computed digest of bytes actually on disk
        assert tree(loopback.staging_dir(sid)) == {k: v[0] for k, v in FILES.items()}
        modes = {p.relative_to(loopback.staging_dir(sid)).as_posix(): p.stat().st_mode & 0o777
                 for p in loopback.staging_dir(sid).rglob("*") if p.is_file()}
        assert modes == {k: v[1] for k, v in FILES.items()}
    finally:
        snap.cleanup()


def test_verified_result_is_published_once_over_ssh(loopback, tmp_path):
    work = tmp_path / "verified-workspace"
    cfg = loopback.config(work)
    remote = loopback.server_root / "results" / "verification"
    payload = b"\x00\xffverified"
    make_source(remote, {"blob.bin": (payload, 0o644)})
    args = dict(
        owner_id="owner-1", staging_id=new_staging_id(),
        remote_source=f"{cfg.server.rsync_address}:{remote}/",
        key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
    )
    expected = [ManifestEntry("blob.bin", len(payload), hashlib.sha256(payload).hexdigest(), 0o644)]
    with pytest.raises(TransportError, match="does not match the server manifest"):
        download_verified_result(cfg, expected=[], **args)
    result = download_verified_result(cfg, expected=expected, **args)
    target = Path(result.local_staging_dir)
    assert tree(target) == {"blob.bin": payload}
    with pytest.raises(TransportError, match="already exists"):
        download_verified_result(cfg, expected=expected, **args)
    assert tree(target) == {"blob.bin": payload}
    print("EVIDENCE verified download: manifest mismatch refused; bytes published; duplicate refused")


def test_fingerprint_mismatch_and_impostor_host_key_are_refused(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    make_source(Path(cfg.workspace.root), {"a.txt": (b"a", 0o644)})
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    sid = new_staging_id()
    try:
        other = base64.b64encode(hashlib.sha256(b"someone else").digest()).decode().rstrip("=")
        bad_cfg = loopback.config(tmp_path / "w", fingerprint="SHA256:" + other)
        target = resolve_transport_descriptor(bad_cfg.server, loopback.descriptor(sid, fingerprint="SHA256:" + other))
        with pytest.raises(TransportError, match="mismatch"):
            upload_snapshot(bad_cfg, snap, target, key_resolver=lambda ref: loopback.key_file,
                            known_hosts_lines=loopback.known_hosts)
        # Pin a DIFFERENT host key (a real second key, correct line for this address): the fingerprint selection
        # passes, but the server presents another key, so ssh itself must refuse and nothing is transferred.
        impostor = loopback.root / "keys" / "impostor"
        if not impostor.exists():
            _run(shutil.which("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-f", str(impostor))
        kind, blob = (impostor.with_suffix(".pub")).read_text().split()[:2]
        forged = f"[127.0.0.1]:{loopback.port} {kind} {blob}"
        forged_fp = fingerprint_from_known_hosts_line(forged)
        mitm_cfg = loopback.config(tmp_path / "w", fingerprint=forged_fp)
        target = resolve_transport_descriptor(mitm_cfg.server, loopback.descriptor(sid, fingerprint=forged_fp))
        with pytest.raises(TransportError, match="exited with code"):
            upload_snapshot(mitm_cfg, snap, target, key_resolver=lambda ref: loopback.key_file,
                            known_hosts_lines=[forged])
        assert not loopback.staging_dir(sid).exists()
    finally:
        snap.cleanup()


def test_descriptor_must_match_the_selected_owner_profile(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    sid = new_staging_id()
    good = resolve_transport_descriptor(cfg.server, loopback.descriptor(sid))
    assert good.destination.endswith(f"/staging/{loopback.locator(sid)}/")
    for override in (dict(host="127.0.0.2"), dict(port=loopback.port + 1), dict(user="other"),
                     dict(node_id=OWNER_UUID), dict(fingerprint="SHA256:" + "B" * 43), dict(version=2),
                     dict(staging_locator=f"{OWNER_UUID}/{OWNER_UUID}/{sid}"),
                     dict(staging_locator=f"{OWNER_UUID}/{NODE_UUID}/{new_staging_id()}"),
                     dict(staging_locator=f"{OWNER_UUID}/{NODE_UUID}/../{sid}"), dict(extra="x")):
        with pytest.raises(TransportError):
            resolve_transport_descriptor(cfg.server, loopback.descriptor(sid, **override))
    unmapped = loopback.config(tmp_path / "w", node_id=None)
    with pytest.raises(TransportError):
        resolve_transport_descriptor(unmapped.server, loopback.descriptor(sid))


def test_changed_same_path_second_upload_goes_to_a_new_staging_with_new_bytes(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    make_source(work, {"same.txt": (b"version one", 0o644)})
    first, second = new_staging_id(), new_staging_id()
    snap1 = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    push(loopback, cfg, snap1, first)
    make_source(work, {"same.txt": (b"version TWO!", 0o644)})
    snap2 = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    try:
        assert snap1.manifest_sha256 != snap2.manifest_sha256
        push(loopback, cfg, snap2, second)
        assert tree(loopback.staging_dir(first)) == {"same.txt": b"version one"}
        assert tree(loopback.staging_dir(second)) == {"same.txt": b"version TWO!"}
        assert server_finding(loopback, snap2, second).digest == snap2.manifest_sha256
        # Same staging reused for the changed content must REPLACE stale bytes (no --ignore-existing).
        push(loopback, cfg, snap2, first)
        assert tree(loopback.staging_dir(first)) == {"same.txt": b"version TWO!"}
    finally:
        snap1.cleanup(); snap2.cleanup()


def test_repeat_after_interrupt_heals_partial_copy_extra_and_missing_files(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    big = os.urandom(6_000_000)
    make_source(work, {"big.bin": (big, 0o644), "small.txt": (b"small", 0o644), "z/deep.txt": (b"deep", 0o600)})
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    sid = new_staging_id()
    try:
        def interrupted(argv, **kw):
            """Real rsync, throttled and killed mid-transfer: what a dropped connection leaves on the server."""
            slow = [argv[0], "--bwlimit=1500", *argv[1:]]
            proc = subprocess.Popen(slow, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            time.sleep(1.2)
            proc.kill()
            proc.communicate()
            raise subprocess.TimeoutExpired(slow, 1.2)

        with pytest.raises(TransportError, match="timed out"):
            push(loopback, cfg, snap, sid, runner=interrupted)
        stage = loopback.staging_dir(sid)
        assert stage.exists()
        seen = tree(stage)
        assert seen.get("big.bin") != big  # the copy really is partial/absent, not a finished upload
        before = server_finding(loopback, snap, sid)
        assert not before.ok  # a half-copied staging is NOT a verified one
        # junk a crashed/hostile writer could leave: an extra file, a corrupted copy and a missing one
        (stage / "extra.txt").write_text("not in manifest")
        (stage / "small.txt").write_bytes(b"SMALL")
        (stage / "z").mkdir(exist_ok=True)
        (stage / "z" / "deep.txt").write_bytes(b"corrupt")
        assert not server_finding(loopback, snap, sid).ok
        push(loopback, cfg, snap, sid)
        after = server_finding(loopback, snap, sid)
        assert after.ok and after.digest == snap.manifest_sha256
        assert tree(stage) == {"big.bin": big, "small.txt": b"small", "z/deep.txt": b"deep"}
        assert not list(stage.rglob(".*"))  # no rsync temporaries are left behind
    finally:
        snap.cleanup()


def test_server_verify_sees_extra_and_missing_files_and_mutation_after_verify(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    make_source(Path(cfg.workspace.root), FILES)
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    sid = new_staging_id()
    try:
        push(loopback, cfg, snap, sid)
        stage = loopback.staging_dir(sid)
        assert server_finding(loopback, snap, sid).ok
        (stage / "surprise.txt").write_text("x")
        assert server_finding(loopback, snap, sid).code == "extra_file"
        (stage / "surprise.txt").unlink()
        os.chmod(stage / "run.sh", 0o755)
        (stage / "src" / "main.py").unlink()
        assert server_finding(loopback, snap, sid).code == "missing_file"
        # a repeat restores exactly the manifest, including the file that vanished
        push(loopback, cfg, snap, sid)
        assert server_finding(loopback, snap, sid).ok
        # mutation of the server staging AFTER a successful verify is visible to the next verify
        (stage / "src" / "main.py").write_bytes(b"print('tampered')\n")
        assert server_finding(loopback, snap, sid).code in {"content_mismatch", "size_mismatch"}
    finally:
        snap.cleanup()


def test_two_concurrent_uploads_use_distinct_stagings_without_mixing(loopback, tmp_path):
    cfg_a, cfg_b = loopback.config(tmp_path / "a"), loopback.config(tmp_path / "b")
    make_source(Path(cfg_a.workspace.root), {"f.txt": (b"A" * 5000, 0o644), "only_a.txt": (b"a", 0o644)})
    make_source(Path(cfg_b.workspace.root), {"f.txt": (b"B" * 7000, 0o644), "only_b.txt": (b"b", 0o644)})
    snaps = [snapshot_source(c, owner_id="owner-1", staging_id="lbl") for c in (cfg_a, cfg_b)]
    sids = [new_staging_id(), new_staging_id()]
    errors: list[BaseException] = []

    def go(cfg, snap, sid):
        try:
            push(loopback, cfg, snap, sid)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go, args=(c, s_, i)) for c, s_, i in zip((cfg_a, cfg_b), snaps, sids)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not errors, errors
        assert sids[0] != sids[1]
        assert tree(loopback.staging_dir(sids[0])) == {"f.txt": b"A" * 5000, "only_a.txt": b"a"}
        assert tree(loopback.staging_dir(sids[1])) == {"f.txt": b"B" * 7000, "only_b.txt": b"b"}
        for snap, sid in zip(snaps, sids):
            assert server_finding(loopback, snap, sid).digest == snap.manifest_sha256
    finally:
        for snap in snaps:
            snap.cleanup()


def test_source_edited_after_snapshot_is_an_explicit_outcome_and_snapshot_bytes_are_what_is_sent(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    make_source(work, {"a.txt": (b"before", 0o644), "b.txt": (b"stable", 0o644)})
    snap = snapshot_source(cfg, owner_id="owner-1", staging_id="lbl")
    sid = new_staging_id()
    try:
        snap.check_source_unchanged(cfg)
        make_source(work, {"a.txt": (b"AFTER!", 0o644)})
        with pytest.raises(SourceChanged):
            snap.check_source_unchanged(cfg)
        push(loopback, cfg, snap, sid)  # the transfer still sends the previewed bytes, never the edited file
        assert tree(loopback.staging_dir(sid)) == {"a.txt": b"before", "b.txt": b"stable"}
        (work / "new.txt").write_text("added")
        with pytest.raises(SourceChanged):
            snap.check_source_unchanged(cfg)
        # tampering with the private copy itself is detected before anything is sent
        (snap.directory / "a.txt").chmod(0o644)
        (snap.directory / "a.txt").write_bytes(b"corrupted")
        with pytest.raises(TransportError, match="no longer intact"):
            push(loopback, cfg, snap, new_staging_id())
    finally:
        snap.cleanup()


def test_real_download_staging_is_atomic_over_pinned_sshd_and_rsync(loopback, tmp_path):
    """`download_staging` over real sshd/rsync: bytes land via a private incoming tree, then publish.

    The published `.harness-staging/downloads/<id>` tree must equal the server bytes exactly, and a second
    download of the same staging must replace the published tree atomically (no stale leftover files).
    """
    cfg = loopback.config(tmp_path / "w")
    (Path(cfg.workspace.root) / "local.txt").write_text("local\n")
    sid = new_staging_id()
    remote = loopback.server_root / "staging" / sid
    (remote / "nested").mkdir(parents=True)
    (remote / "server_result.txt").write_bytes(b"agent output\n")
    (remote / "nested" / "x.bin").write_bytes(bytes(range(64)))

    first = download_staging(
        cfg, owner_id="owner-1", staging_id=sid,
        key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
    )
    assert tree(Path(first.local_staging_dir)) == {
        "server_result.txt": b"agent output\n", "nested/x.bin": bytes(range(64)),
    }
    assert first.files == ("nested/x.bin", "server_result.txt")

    # A re-download of the same staging id publishes the new server bytes without leaving stale ones.
    (remote / "server_result.txt").write_bytes(b"second version, longer\n")
    second = download_staging(
        cfg, owner_id="owner-1", staging_id=sid,
        key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
    )
    assert tree(Path(second.local_staging_dir)) == {
        "server_result.txt": b"second version, longer\n", "nested/x.bin": bytes(range(64)),
    }
    incoming = Path(cfg.workspace.root) / ".harness-staging" / "incoming"
    assert not incoming.exists() or not any(incoming.iterdir())


def test_real_preview_upload_download_diff_apply_and_rollback(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    sid = new_staging_id()
    remote = loopback.server_root / "staging" / sid
    ssh = dict(owner_id="owner-1", staging_id=sid, key_resolver=lambda ref: loopback.key_file,
               known_hosts_lines=loopback.known_hosts)
    scope = dict(owner_id="owner-1", staging_id=sid)
    make_source(work, {"shared.txt": (b"base\n", 0o644), "update.txt": (b"old\n", 0o644)})
    (work / ".env").write_text("SYNTHETIC=not-a-secret\n")
    (work / "link.txt").symlink_to("shared.txt")
    with pytest.raises(TransportError, match="symlinks"):
        dry_run_preview(cfg, **ssh)
    assert not remote.exists()
    (work / "link.txt").unlink()

    preview = dry_run_preview(cfg, **ssh)
    assert set(preview.added) == {"shared.txt", "update.txt"}
    assert not remote.exists()
    revision = upload_staging(cfg, **ssh)
    assert tree(remote) == {"shared.txt": b"base\n", "update.txt": b"old\n"}
    assert revision.file_hashes["shared.txt"] == hashlib.sha256(b"base\n").hexdigest()

    (work / "shared.txt").write_text("local edit\n")
    (remote / "shared.txt").write_text("server edit\n")
    (remote / "update.txt").write_text("new\n")
    download_staging(cfg, **ssh)
    assert (work / "update.txt").read_bytes() == b"old\n"
    diff = compute_local_diff(cfg, **scope)
    assert diff.conflicts == ("shared.txt",)
    assert diff.modified == ("update.txt",)
    assert "+new" in next(entry.unified_diff for entry in diff.entries if entry.path == "update.txt")

    applied = apply_local_diff(cfg, **scope)
    assert applied.applied == ("update.txt",)
    assert applied.conflict_copies == (f"shared.txt.conflict-{sid}",)
    assert (work / applied.conflict_copies[0]).read_bytes() == b"server edit\n"
    assert (work / "shared.txt").read_bytes() == b"local edit\n"
    assert (work / "update.txt").read_bytes() == b"new\n"
    assert applied.rollback_id is not None
    rolled = rollback_local_diff(cfg, **scope, rollback_id=applied.rollback_id)
    assert rolled.status == "rolled_back"
    assert (work / "update.txt").read_bytes() == b"old\n"
    assert (work / "shared.txt").read_bytes() == b"local edit\n"


def test_real_verified_download_matches_exported_file_modes(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    server_work = tmp_path / "server-work"
    make_source(server_work, {"nested/run.sh": (b"#!/bin/sh\n", 0o750)})
    remote = loopback.server_root / "results" / "r1" / "files"
    exported = compute_result((), server_work, remote)

    def download(staging_id):
        return download_verified_result(
            cfg, owner_id="owner-1", staging_id=staging_id,
            remote_source=f"{cfg.server.rsync_address}:{remote}/", expected=exported.files,
            key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
        )

    staged = download("mode-ok")
    assert (Path(staged.local_staging_dir) / "nested/run.sh").stat().st_mode & 0o777 == 0o750
    assert not (work / "nested/run.sh").exists()
    applied = apply_local_diff(cfg, owner_id="owner-1", staging_id="mode-ok")
    assert applied.applied == ("nested/run.sh",)
    assert (work / "nested/run.sh").stat().st_mode & 0o777 == 0o750

    (remote / "nested/run.sh").chmod(0o640)
    with pytest.raises(TransportError, match="does not match the server manifest"):
        download("mode-bad")
    assert not (work / ".harness-staging/downloads/mode-bad").exists()
    assert not list((work / ".harness-staging/incoming").iterdir())


def test_real_verified_download_rejects_excluded_entry_before_publication(loopback, tmp_path):
    cfg = loopback.config(tmp_path / "w")
    work = Path(cfg.workspace.root)
    server_work = tmp_path / "server-work"
    make_source(server_work, {"a.py": (b"print(1)\n", 0o644)})
    remote = loopback.server_root / "results" / "excluded-check" / "files"
    exported = compute_result((), server_work, remote)
    # The rsync excludes are case-sensitive, whereas sync policy is not.
    (remote / "notes.ENV").write_bytes(b"synthetic excluded file")

    with pytest.raises(TransportError, match="excluded entry"):
        download_verified_result(
            cfg, owner_id="owner-1", staging_id="excluded",
            remote_source=f"{cfg.server.rsync_address}:{remote}/", expected=exported.files,
            key_resolver=lambda ref: loopback.key_file, known_hosts_lines=loopback.known_hosts,
        )
    assert not (work / ".harness-staging/downloads/excluded").exists()
    assert not list((work / ".harness-staging/incoming").iterdir())
