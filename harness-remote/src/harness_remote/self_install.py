"""Server self-install over a pinned SSH transport (v1: existing server, no cloud API).

One binary, two deployment modes: ``local`` (``harness.local_mode``) and ``server
self-install`` (this module). Cloud auto-provisioning is deliberately out of scope:
the only inputs are a local SSH key, a host address and a pinned host-key fingerprint.
No cloud API key is ever accepted, generated or logged here.

The installer is fail-closed: array-only SSH argv, pinned known_hosts, 0600 key,
timeouts on every remote interaction, bounded retries on read-only commands, atomic
remote writes (base64 stream into a temporary file + ``mv``) and a receipt that makes
both ``apply`` and ``rollback`` idempotent.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import os
import posixpath
import re
import shlex
import subprocess
import tempfile
import time
import tokenize
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqwidix.local_mode import MODE_SELF_INSTALL, contains_cloud_key
from sqwidix.profile import (
    ServerProfile,
    host_address,
    host_fingerprint,
    remote_workspace,
)
from sqwidix.safety import redact
from .sync_transport import (
    Runner,
    build_ssh_argv,
    select_pinned_known_hosts,
    verify_ssh_key_file,
)

_UNIT_NAME = "harness-worker.service"
_UNIT_RELPATH = "etc/harness-worker.service"
_INSTALL_DIR = ".harness-install"
_REQUIRED_BINARIES = ("sha256sum", "mkdir", "base64", "python3", "systemctl")
_RECEIPT_SCHEMA_V1 = "harness.self-install.v1"
_RECEIPT_SCHEMA_V2 = "harness.self-install.v2"
_RECEIPT_STATUSES = frozenset({"pending", "active", "rolled_back"})
_RECEIPT_V2_REQUIRED = frozenset({
    "schema", "install_id", "status", "mode", "target",
    "created_at", "files", "previous", "daemon",
})
_RECEIPT_V1_REQUIRED = frozenset({
    "schema", "install_id", "status", "mode", "target", "files", "previous",
})
_RECEIPT_READ_ABSENT = "harness-receipt:absent\n"
_RECEIPT_READ_PRESENT = "harness-receipt:present\n"
_RECEIPT_READ_SCRIPT = (
    "import os, stat, sys\n"
    "def fail(code, message):\n"
    "    sys.stderr.write(message + \"\\n\")\n"
    "    sys.exit(code)\n"
    "path = sys.argv[1]\n"
    "try:\n"
    "    info = os.lstat(path)\n"
    "except FileNotFoundError:\n"
    "    parent = os.path.dirname(path)\n"
    "    try:\n"
    "        parent_info = os.lstat(parent)\n"
    "    except FileNotFoundError:\n"
    "        pass\n"
    "    except OSError:\n"
    "        fail(4, \"install receipt is unreadable\")\n"
    "    else:\n"
    "        if stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode):\n"
    "            fail(4, \"install receipt is unreadable\")\n"
    "    sys.stdout.buffer.write(b\"harness-receipt:absent\\n\")\n"
    "    sys.exit(0)\n"
    "except OSError:\n"
    "    fail(4, \"install receipt is unreadable\")\n"
    "if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):\n"
    "    fail(3, \"install receipt is not a regular file\")\n"
    "try:\n"
    "    with open(path, \"rb\") as handle:\n"
    "        raw = handle.read()\n"
    "except OSError:\n"
    "    fail(4, \"install receipt is unreadable\")\n"
    "try:\n"
    "    raw.decode(\"utf-8\")\n"
    "except UnicodeDecodeError:\n"
    "    fail(5, \"install receipt is not valid JSON\")\n"
    "sys.stdout.buffer.write(b\"harness-receipt:present\\n\" + raw)\n"
)


def _receipt_digest_ok(value: object) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _receipt_timestamp_ok(value: object) -> bool:
    if type(value) is int:
        return value >= 0
    if type(value) is float:
        return math.isfinite(value) and value >= 0
    return False


class SelfInstallError(RuntimeError):
    """Fail-closed installer error; details are redacted before display."""


def _has_credentials(path: str, text: str) -> bool:
    if path in {"runtime/harness/secret_paths.json", "runtime/harness/redaction-rules.json"}:
        return False
    if path.startswith(("runtime/harness/", "runtime/harness_remote/", "runtime/sqwidix/")) and path.endswith(".py"):
        # Scan literals rather than treating Python expressions such as
        # `token=self.session.token` as secrets in a config assignment.
        return any(contains_cloud_key(token.string.strip("\"'"))
                   for token in tokenize.generate_tokens(io.StringIO(text).readline)
                   if token.type == tokenize.STRING)
    return contains_cloud_key(text)


def _q(value: str) -> str:
    return shlex.quote(value)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _toml_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


@dataclass(frozen=True)
class InstallTarget:
    """User-supplied destination. Values are validated before any SSH call."""

    host: str
    user: str
    workspace: str
    fingerprint: str
    port: int = 22

    def __post_init__(self) -> None:
        try:
            host_fingerprint(self.fingerprint)
            remote_workspace(self.workspace)
        except ValueError as exc:
            raise SelfInstallError(f"invalid install target: {exc}") from None
        try:
            host_address(self.host)
        except ValueError:
            raise SelfInstallError("invalid install target: host") from None
        if not isinstance(self.user, str) or not self.user or len(self.user) > 32:
            raise SelfInstallError("invalid install target: user")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise SelfInstallError("invalid install target: port")

    def profile(self) -> ServerProfile:
        return ServerProfile(
            owner_id="self-install",
            server_id="self-install",
            host=self.host,
            user=self.user,
            workspace=self.workspace,
            fingerprint=self.fingerprint,
            key_ref="self-install-key",
            port=self.port,
        )

    def to_dict(self) -> dict[str, Any]:
        return {"host": self.host, "user": self.user, "workspace": self.workspace,
                "fingerprint": self.fingerprint, "port": self.port}


@dataclass(frozen=True)
class ManagedFile:
    relpath: str
    content: str
    mode: int = 0o644

    def __post_init__(self) -> None:
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in {".", ".."}
                   for part in self.relpath.split("/")) or self.relpath.split("/")[0] == _INSTALL_DIR:
            raise SelfInstallError("managed file path must be a safe relative POSIX path")
        if _has_credentials(self.relpath, self.content):
            raise SelfInstallError(f"managed file {self.relpath} carries a cloud credential; refusing")
        if type(self.mode) is not int or not 0o400 <= self.mode <= 0o777:
            raise SelfInstallError("invalid managed file mode")

    @property
    def sha256(self) -> str:
        return _digest(self.content)


def default_manifest(
    target: InstallTarget,
    *,
    skills: Mapping[str, str] | None = None,
    model: str = "local",
    model_url: str = "http://127.0.0.1:12040/v1",
    jev_url: str = "http://127.0.0.1:12043",
) -> tuple[ManagedFile, ...]:
    """Worker daemon + standalone runtime + skills. Model endpoints are loopback only."""
    ws = target.workspace
    worker = (
        "#!/bin/sh\n"
        "set -eu\n"
        f"exec python3 -I -B {_q(posixpath.join(ws, 'runtime', 'launch.py'))} \"$@\"\n"
    )
    runtime = (
        "[workspace]\n"
        f"root = {_toml_string(posixpath.join(ws, 'work'))}\n"
        "[session]\n"
        f"dir = {_toml_string(posixpath.join(ws, 'sessions'))}\n"
        "[model]\n"
        f"base_url = {_toml_string(model_url)}\n"
        f"model = {_toml_string(model)}\n"
        "[jev]\n"
        f"url = {_toml_string(jev_url)}\n"
    )
    unit = (
        "[Unit]\n"
        "Description=SwarmDeck Harness Worker\n"
        "After=network.target\n"
        "[Service]\n"
        "Type=exec\n"
        "UMask=0077\n"
        f"ExecStart={posixpath.join(ws, 'bin', 'harness-worker')}\n"
        "Restart=on-failure\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    files = [
        ManagedFile("bin/harness-worker", worker, 0o755),
        ManagedFile("etc/worker.toml", runtime),
        ManagedFile(_UNIT_RELPATH, unit),
        ManagedFile("runtime/launch.py", "import sys\nfrom pathlib import Path\n"
                    "sys.path.insert(0, str(Path(__file__).parent))\n"
                    "from harness_remote.self_install_worker import main\n"
                    "raise SystemExit(main(Path(__file__).resolve().parents[1]))\n"),
        ManagedFile(
            "skills/swarmdeck/SKILL.md",
            "# SwarmDeck local worker\n\n"
            "Run the standalone harness in local mode. No cloud keys and no server enrollment are required.\n",
        ),
    ]
    import sqwidix

    package = Path(sqwidix.__file__).resolve().parent
    for path in sorted(package.rglob("*.py")):
        files.append(ManagedFile(f"runtime/harness/{path.relative_to(package).as_posix()}",
                                 path.read_text(encoding="utf-8")))
    for name in ("secret_paths.json", "redaction-rules.json"):
        data_path = package / name
        if data_path.is_file():
            files.append(ManagedFile(f"runtime/harness/{name}", data_path.read_text(encoding="utf-8")))
    sqwidix_pkg = package.parent / "sqwidix"
    if sqwidix_pkg.is_dir():
        for path in sorted(sqwidix_pkg.rglob("*.py")):
            files.append(ManagedFile(f"runtime/sqwidix/{path.relative_to(sqwidix_pkg).as_posix()}",
                                     path.read_text(encoding="utf-8")))
    remote_pkg = Path(__file__).resolve().parent
    for path in sorted(remote_pkg.rglob("*.py")):
        files.append(ManagedFile(f"runtime/harness_remote/{path.relative_to(remote_pkg).as_posix()}",
                                 path.read_text(encoding="utf-8")))
    for rel, content in sorted((skills or {}).items()):
        safe = rel
        if not safe.startswith("skills/") or not safe.endswith(".md"):
            raise SelfInstallError("custom skills must be markdown files under skills/")
        files.append(ManagedFile(safe, content))
    seen: set[str] = set()
    for item in files:
        if item.relpath in seen:
            raise SelfInstallError(f"duplicate managed file: {item.relpath}")
        seen.add(item.relpath)
    return tuple(files)


@dataclass(frozen=True)
class InstallPlan:
    install_id: str
    mode: str
    target: dict[str, Any]
    added: tuple[str, ...]
    updated: tuple[str, ...]
    unchanged: tuple[str, ...]
    files: tuple[ManagedFile, ...] = field(repr=False)

    @property
    def changed(self) -> tuple[str, ...]:
        return self.added + self.updated

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "install_id": self.install_id,
            "target": self.target,
            "added": list(self.added),
            "updated": list(self.updated),
            "unchanged": list(self.unchanged),
            "files": [{"path": f.relpath, "sha256": f.sha256, "mode": oct(f.mode)} for f in self.files],
        }


def build_plan(target: InstallTarget, manifest: Sequence[ManagedFile], remote: Mapping[str, str | None]) -> InstallPlan:
    """Pure diff. `remote` maps relpath -> sha256 or None when the file is absent."""
    added, updated, unchanged = [], [], []
    for item in manifest:
        current = remote.get(item.relpath)
        if current is None:
            added.append(item.relpath)
        elif current != item.sha256:
            updated.append(item.relpath)
        else:
            unchanged.append(item.relpath)
    payload = {
        "target": target.to_dict(),
        "files": {item.relpath: [item.sha256, item.mode] for item in manifest},
    }
    install_id = "inst-" + _digest(json.dumps(payload, sort_keys=True, ensure_ascii=False))[:12]
    return InstallPlan(install_id, MODE_SELF_INSTALL, target.to_dict(),
                       tuple(added), tuple(updated), tuple(unchanged), tuple(manifest))


class SelfInstaller:
    """Idempotent installer with rollback; every remote call goes through an injected Runner."""

    def __init__(
        self,
        target: InstallTarget,
        *,
        runner: Runner,
        key_file: str | os.PathLike[str],
        known_hosts_file: str | os.PathLike[str],
        timeout: float = 15.0,
        connect_timeout: int = 10,
        retries: int = 1,
    ) -> None:
        self.target = target
        self.runner = runner
        self.timeout = float(timeout)
        if self.timeout <= 0:
            raise SelfInstallError("timeout must be positive")
        self.retries = max(0, int(retries))
        self.key_file = verify_ssh_key_file(key_file)
        kh = Path(known_hosts_file)
        try:
            lines = kh.read_text(encoding="utf-8").splitlines()
        except OSError:
            raise SelfInstallError("known_hosts file is unavailable") from None
        self._pinned_hosts = "\n".join(select_pinned_known_hosts(lines, target.fingerprint)) + "\n"
        self.ssh_argv = build_ssh_argv(
            target.profile(), key_file=self.key_file, known_hosts_file=kh, connect_timeout=connect_timeout
        ) + (f"{target.user}@{target.host}",)
        self._calls: list[dict[str, Any]] = []

    @property
    def calls(self) -> tuple[dict[str, Any], ...]:
        """Observability: argv kind and whether a call carried stdin (never the secret itself)."""
        return tuple(self._calls)

    def _run(
        self,
        argv: Sequence[str],
        *,
        stdin: str | None = None,
        timeout: float | None = None,
        retries: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        attempt = 0
        while True:
            self._calls.append({"kind": argv[-1] if argv else "", "has_stdin": stdin is not None})
            try:
                with tempfile.TemporaryDirectory(prefix="harness-ssh-") as temp:
                    pinned = Path(temp, "known_hosts")
                    pinned.write_text(self._pinned_hosts, encoding="utf-8")
                    args = [f"UserKnownHostsFile={pinned}" if part.startswith("UserKnownHostsFile=")
                            else part for part in argv]
                    proc = self.runner(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, timeout=timeout or self.timeout, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                if attempt < retries:
                    attempt += 1
                    time.sleep(0.05 * attempt)
                    continue
                raise SelfInstallError(f"remote call failed after {attempt + 1} attempt(s): {type(exc).__name__}") from None
            if proc.returncode != 0:
                detail = redact((proc.stderr or "").strip().splitlines()[0] if (proc.stderr or "").strip() else "")
                raise SelfInstallError(f"remote call exited {proc.returncode}: {detail or 'no stderr'}")
            return proc

    def _remote(self, command: str, *, retries: int = 0) -> str:
        proc = self._run([*self.ssh_argv, command], retries=retries)
        return proc.stdout or ""

    def _script(self, script: str) -> str:
        return self._run([*self.ssh_argv, "sh", "-s"], stdin=script).stdout or ""

    def preflight(self) -> dict[str, Any]:
        command = (
            "for c in " + " ".join(_REQUIRED_BINARIES) + "; do "
            "if command -v $c >/dev/null 2>&1; then printf '%s=yes\\n' $c; "
            "else printf '%s=no\\n' $c; fi; done; "
            "if python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' && "
            "systemctl --user show-environment >/dev/null; then printf 'worker_ready=yes\\n'; fi"
        )
        out = self._remote(command, retries=self.retries)
        found = dict(
            line.split("=", 1) for line in out.splitlines() if "=" in line and line.split("=", 1)[0] in
            {*_REQUIRED_BINARIES, "worker_ready"}
        )
        missing = [name for name in _REQUIRED_BINARIES if found.get(name) != "yes"]
        if missing:
            raise SelfInstallError("remote is missing required binaries: " + ", ".join(missing))
        if found.get("worker_ready") != "yes":
            raise SelfInstallError("remote requires Python 3.11+ and a running systemd user manager")
        return {"ok": True, "binaries": found, "daemon_available": True}

    def remote_hashes(self, files: Sequence[ManagedFile]) -> dict[str, str | None]:
        paths = " ".join(_q(item.relpath) for item in files)
        command = f"cd {_q(self.target.workspace)} && sha256sum -- {paths} 2>/dev/null || true"
        out = self._remote(command, retries=self.retries)
        hashes: dict[str, str | None] = {item.relpath: None for item in files}
        for line in out.splitlines():
            parts = line.split()
            if (len(parts) >= 2 and len(parts[0]) == 64
                    and all(c in "0123456789abcdef" for c in parts[0]) and parts[1] in hashes):
                hashes[parts[1]] = parts[0]
        return hashes

    def _receipt_path(self, install_id: str) -> str:
        if not re.fullmatch(r"inst-[0-9a-f]{12}", install_id):
            raise SelfInstallError("invalid install ID")
        return posixpath.join(self.target.workspace, _INSTALL_DIR, f"{install_id}.json")

    def _backup_dir(self, install_id: str) -> str:
        return posixpath.join(self.target.workspace, _INSTALL_DIR, "backups", install_id)

    @staticmethod
    def _write_script(entries: Sequence[tuple[str, str, int]]) -> str:
        """One shell invocation writes every file atomically from base64 stdin."""
        lines = ["set -eu", "umask 077"]
        for index, (path, content, mode) in enumerate(entries):
            tmp = f"{path}.tmp.{index}"
            encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
            lines.append(f"mkdir -p {_q(posixpath.dirname(path))}")
            lines.append(f"printf '%s' {encoded} | base64 -d > {_q(tmp)}")
            lines.append(f"chmod {mode:o} {_q(tmp)}")
            lines.append(f"mv -f {_q(tmp)} {_q(path)}")
        return "\n".join(lines) + "\n"

    def _backup_script(self, install_id: str, files: Sequence[ManagedFile], hashes: Mapping[str, str | None]) -> str:
        base = self._backup_dir(install_id)
        lines = ["set -eu", f"mkdir -p {_q(base)}"]
        for item in files:
            if hashes.get(item.relpath) is None:
                continue
            source = posixpath.join(self.target.workspace, item.relpath)
            backup = posixpath.join(base, item.relpath)
            lines.append(f"mkdir -p {_q(posixpath.dirname(backup))}")
            lines.append(f"cp -p {_q(source)} {_q(backup)}")
        return "\n".join(lines) + "\n"

    def _daemon_script(self, *, disable: bool = False) -> str:
        unit_source = posixpath.join(self.target.workspace, _UNIT_RELPATH)
        unit_dest = f'"$HOME"/.config/systemd/user/{_UNIT_NAME}'
        if disable:
            return (
                "set -u\n"
                f"systemctl --user disable --now {_UNIT_NAME} >/dev/null 2>&1 || true\n"
                f"rm -f {unit_dest}\n"
            )
        return (
            "set -eu\n"
            f"systemctl --user enable --now {_q(unit_source)}\n"
            f"systemctl --user is-active --quiet {_UNIT_NAME}\n"
        )

    def _validate_receipt(self, install_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        """Fail closed on malformed or untrusted remote receipts before use."""
        schema = receipt.get("schema")
        if type(schema) is not str or schema not in {_RECEIPT_SCHEMA_V1, _RECEIPT_SCHEMA_V2}:
            raise SelfInstallError("install receipt has an invalid schema")
        if schema == _RECEIPT_SCHEMA_V2:
            required = _RECEIPT_V2_REQUIRED
            allowed = required | {"rolled_back_at"}
        else:
            required = _RECEIPT_V1_REQUIRED
            allowed = required | {"unit_added", "created_at", "rolled_back_at"}
        if not required <= set(receipt) or not set(receipt) <= allowed:
            raise SelfInstallError("install receipt has missing or unknown fields")
        if type(receipt.get("install_id")) is not str or receipt["install_id"] != install_id:
            raise SelfInstallError("install receipt does not match the target")
        target = receipt.get("target")
        expected = self.target.to_dict()
        if (type(target) is not dict or set(target) != set(expected)
                or any(type(target[key]) is not type(value) or target[key] != value
                       for key, value in expected.items())):
            raise SelfInstallError("install receipt does not match the target")
        status = receipt.get("status")
        if type(status) is not str or status not in _RECEIPT_STATUSES:
            raise SelfInstallError("install receipt has an invalid status")
        if type(receipt.get("mode")) is not str or receipt["mode"] != MODE_SELF_INSTALL:
            raise SelfInstallError("install receipt has an invalid mode")
        if schema == _RECEIPT_SCHEMA_V2:
            if not _receipt_timestamp_ok(receipt.get("created_at")):
                raise SelfInstallError("install receipt has an invalid timestamp")
        elif "created_at" in receipt and not _receipt_timestamp_ok(receipt["created_at"]):
            raise SelfInstallError("install receipt has an invalid timestamp")
        if "rolled_back_at" in receipt:
            if status != "rolled_back" or not _receipt_timestamp_ok(receipt["rolled_back_at"]):
                raise SelfInstallError("install receipt has an invalid timestamp")
        files = receipt.get("files")
        if type(files) is not dict or not files:
            raise SelfInstallError("install receipt has an invalid files section")
        for rel, digest in files.items():
            if type(rel) is not str or not _receipt_digest_ok(digest) or contains_cloud_key(rel):
                raise SelfInstallError("install receipt has an invalid files section")
            try:
                ManagedFile(rel, "")
            except SelfInstallError:
                raise SelfInstallError("install receipt has an invalid files section") from None
        previous = receipt.get("previous")
        if type(previous) is not dict:
            raise SelfInstallError("install receipt has an invalid previous section")
        for rel, entry in previous.items():
            if type(rel) is not str or rel not in files:
                raise SelfInstallError("invalid rollback receipt")
            if entry is None:
                continue
            if (type(entry) is not dict or set(entry) != {"sha256", "mode"}
                    or not _receipt_digest_ok(entry.get("sha256")) or entry.get("mode") is not None):
                raise SelfInstallError("install receipt has an invalid previous section")
        if schema == _RECEIPT_SCHEMA_V2:
            daemon = receipt.get("daemon")
            if (type(daemon) is not dict or set(daemon) != {"enabled", "unit"}
                    or type(daemon.get("enabled")) is not bool
                    or type(daemon.get("unit")) is not str or daemon.get("unit") != _UNIT_NAME):
                raise SelfInstallError("install receipt has an invalid daemon section")
        elif "unit_added" in receipt and type(receipt["unit_added"]) is not bool:
            raise SelfInstallError("install receipt has an invalid unit_added flag")
        return receipt

    def _read_receipt(self, install_id: str) -> dict[str, Any] | None:
        command = f"python3 -c {_q(_RECEIPT_READ_SCRIPT)} {_q(self._receipt_path(install_id))}"
        out = self._remote(command, retries=self.retries)
        if out == _RECEIPT_READ_ABSENT:
            return None
        if not out.startswith(_RECEIPT_READ_PRESENT):
            raise SelfInstallError("install receipt read returned an unexpected response")
        content = out[len(_RECEIPT_READ_PRESENT):]
        if not content.strip():
            raise SelfInstallError("install receipt is empty")
        try:
            value = json.loads(content)
        except (json.JSONDecodeError, ValueError, RecursionError):
            raise SelfInstallError("install receipt is not valid JSON") from None
        if not isinstance(value, dict):
            raise SelfInstallError("install receipt has an unexpected shape")
        return self._validate_receipt(install_id, value)

    def apply(
        self,
        manifest: Sequence[ManagedFile] | None = None,
        *,
        execute: bool = False,
    ) -> dict[str, Any]:
        """Preview (execute=False) or install. Re-applying an in-sync install is a no-op."""
        files = tuple(manifest or default_manifest(self.target))
        preflight = self.preflight()
        hashes = self.remote_hashes(files)
        plan = build_plan(self.target, files, hashes)
        existing = self._read_receipt(plan.install_id)
        if existing and existing.get("status") != "rolled_back":
            if not plan.changed and existing.get("status") == "active":
                if execute:
                    self._remote(f"systemctl --user is-active --quiet {_UNIT_NAME}")
                return {**plan.to_dict(), "status": "unchanged", "preflight": preflight, "daemon": existing.get("daemon")}
            if execute:
                raise SelfInstallError(f"existing installation {plan.install_id} is incomplete or changed; inspect before rollback")
        if not execute:
            return {**plan.to_dict(), "status": "preview", "preflight": preflight}
        self._remote(f'test ! -e "$HOME/.config/systemd/user/{_UNIT_NAME}" && '
                     f'test ! -L "$HOME/.config/systemd/user/{_UNIT_NAME}" || '
                     "{ printf '%s\\n' 'existing worker unit; refusing to replace it' >&2; exit 1; }")
        previous: dict[str, dict[str, str | None] | None] = {}
        for item in files:
            if item.relpath in plan.changed:
                previous[item.relpath] = (
                    {"sha256": hashes.get(item.relpath), "mode": None} if hashes.get(item.relpath) is not None else None
                )
        self._script(self._backup_script(plan.install_id, [f for f in files if f.relpath in plan.updated], hashes))
        uploads = [(posixpath.join(self.target.workspace, item.relpath), item.content, item.mode)
                   for item in files if item.relpath in plan.changed]
        daemon = {"enabled": True, "unit": _UNIT_NAME}
        receipt = {
            "schema": "harness.self-install.v2",
            "install_id": plan.install_id,
            "status": "pending",
            "mode": MODE_SELF_INSTALL,
            "target": plan.target,
            "created_at": time.time(),
            "files": {item.relpath: item.sha256 for item in files},
            "previous": previous,
            "daemon": daemon,
        }
        self._save_receipt(plan.install_id, receipt)
        try:
            if uploads:
                self._script(self._write_script(uploads))
            self._script(self._daemon_script())
            receipt["status"] = "active"
            self._save_receipt(plan.install_id, receipt)
        except SelfInstallError as exc:
            raise SelfInstallError(f"installation incomplete; recovery ID {plan.install_id}: {exc}") from None
        return {**plan.to_dict(), "status": "installed", "preflight": preflight, "daemon": daemon,
                 "receipt": self._receipt_path(plan.install_id)}

    def _save_receipt(self, install_id: str, receipt: Mapping[str, Any]) -> None:
        self._script(self._write_script([(self._receipt_path(install_id),
                                           json.dumps(receipt, sort_keys=True, ensure_ascii=False), 0o600)]))

    def verify(self, install_id: str) -> dict[str, Any]:
        receipt = self._read_receipt(install_id)
        if receipt is None:
            raise SelfInstallError(f"install receipt not found: {install_id}")
        if receipt.get("status") != "active":
            return {"mode": MODE_SELF_INSTALL, "install_id": install_id, "status": receipt.get("status"),
                    "in_sync": False, "drift": []}
        wanted = receipt.get("files", {})
        files = [ManagedFile(rel, "") for rel in wanted]
        hashes = self.remote_hashes(files)
        drift = sorted(rel for rel, sha in wanted.items() if hashes.get(rel) != sha)
        active = self._remote(f"systemctl --user is-active --quiet {_UNIT_NAME} && printf yes || printf no") == "yes"
        return {"mode": MODE_SELF_INSTALL, "install_id": install_id, "status": receipt.get("status"),
                 "in_sync": not drift and active, "drift": drift, "daemon_active": active}

    def rollback(self, install_id: str, *, execute: bool = True) -> dict[str, Any]:
        receipt = self._read_receipt(install_id)
        if receipt is None:
            raise SelfInstallError(f"install receipt not found: {install_id}")
        if receipt.get("status") == "rolled_back":
            return {"mode": MODE_SELF_INSTALL, "install_id": install_id, "status": "already_rolled_back",
                    "restored": [], "removed": []}
        previous = receipt.get("previous", {})
        if receipt.get("target") != self.target.to_dict() or receipt.get("install_id") != install_id:
            raise SelfInstallError("install receipt does not match the target")
        wanted = receipt.get("files", {})
        hashes = self.remote_hashes([ManagedFile(rel, "") for rel in previous]) if previous else {}
        restored: list[str] = []
        removed: list[str] = []
        for rel, entry in previous.items():
            if rel not in wanted:
                raise SelfInstallError("invalid rollback receipt")
            before = entry["sha256"] if entry else None
            if hashes[rel] == before:
                continue
            if hashes[rel] != wanted[rel]:
                raise SelfInstallError(f"rollback refused: file changed after install: {rel}")
            (restored if entry else removed).append(rel)
        summary = {"mode": MODE_SELF_INSTALL, "install_id": install_id, "status": "preview" if not execute else "rolled_back",
                   "restored": sorted(restored), "removed": sorted(removed)}
        if not execute:
            return summary

        legacy = receipt.get("schema") == "harness.self-install.v1"
        lines = ["set -eu"]
        backups = {}
        for rel in sorted(restored):
            backup = posixpath.join(self._backup_dir(install_id), rel.replace("/", "__") if legacy else rel)
            backups[rel] = backup
            lines.append(f"test -f {_q(backup)}")
        if legacy and receipt.get("unit_added"):
            lines.append(self._daemon_script(disable=True))
        elif not legacy:
            unit_dest = f'"$HOME/.config/systemd/user/{_UNIT_NAME}"'
            unit = _q(posixpath.join(self.target.workspace, _UNIT_RELPATH))
            lines.extend([f'if [ "$(readlink {unit_dest})" = {unit} ]; then',
                          f"systemctl --user disable --now {_UNIT_NAME}", f"rm -f {unit_dest}",
                          "systemctl --user daemon-reload", "fi"])
        for rel, backup in backups.items():
            full = posixpath.join(self.target.workspace, rel)
            lines.append(f"cp -p {_q(backup)} {_q(full)}")
        for rel in sorted(removed):
            lines.append(f"rm -f {_q(posixpath.join(self.target.workspace, rel))}")
        self._script("\n".join(lines) + "\n")

        rolled = dict(receipt)
        rolled.update(status="rolled_back", rolled_back_at=time.time())
        self._save_receipt(install_id, rolled)
        return summary
