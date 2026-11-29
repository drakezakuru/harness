"""Verified upload orchestration: snapshot -> register -> pinned rsync -> server verify -> server activate.

Nothing here is confirmed by an rsync exit code or by a local file. `active` is reported only when the
registry's own status says so, with the server-computed verified digest equal to the snapshot manifest and a
registry revision reference that belongs to this upload. Every C0 command id is written to a durable journal
before it is first sent, so a repeat after a lost response replays the same command instead of creating a
second effect. When an effect cannot be established the outcome is `unknown` until a later run reconciles it.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.config import Config
from harness.owner_client import OwnerClientError, UploadStatus
from harness.profile import ProfileError
from harness.sync_preview import PreviewError, _root
from harness.sync_transport import (
    KeyResolver,
    Runner,
    SourceChanged,
    SourceSnapshot,
    TransportError,
    resolve_transport_descriptor,
    snapshot_source,
    upload_snapshot,
)

_REGISTRY_REF = re.compile(r"rev-([0-9a-f]{32})-g([1-9][0-9]{0,17})")
_UNKNOWN_RETRIES = 2


class UploadError(RuntimeError):
    """A definite, explainable failure (the effect is known not to have happened or is reported as failed)."""


@dataclass(frozen=True)
class UploadOutcome:
    """`state` is the registry state, or `unknown` when an effect could not be established."""

    state: str  # registry state | unknown (unreconciled effect) | source_changed (nothing was sent)
    upload_id: str | None
    staging_id: str | None
    workspace_revision: str | None
    manifest_sha256: str
    verified_manifest_sha256: str | None
    error_code: str | None = None
    source_changed: bool = False
    unknown_effect: str | None = None  # which step is unreconciled: register|verify|activate

    @property
    def active(self) -> bool:
        return self.state == "active" and self.workspace_revision is not None


class Journal:
    """Durable command ids per (node, manifest digest). Written and fsynced before any send."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock_fd = -1
        self.data: dict[str, Any] = {}

    def __enter__(self) -> Journal:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock_fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self._lock_fd)
            raise UploadError("another upload of this snapshot is running") from None
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        except (OSError, ValueError):
            os.close(self._lock_fd)
            raise UploadError("upload journal is unreadable; reconcile it before a new upload") from None
        return self

    def __exit__(self, *exc: object) -> None:
        os.close(self._lock_fd)

    def save(self) -> None:
        fd, temp = tempfile.mkstemp(prefix="journal-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def command(self, key: str, *, fresh: bool = False) -> str:
        """The persisted command id for `key`, creating and fsyncing it before the caller may send it."""
        commands = self.data.setdefault("commands", {})
        if fresh or key not in commands:
            commands[key] = str(uuid.uuid4())
            self.save()
        return commands[key]


def journal_path(cfg: Config, node_id: str, manifest_sha256: str) -> Path:
    try:
        root = _root(cfg.workspace.root)
    except PreviewError as exc:
        raise UploadError(str(exc)) from exc
    return root / ".harness-staging" / "uploads" / f"{node_id}-{manifest_sha256[:32]}.json"


def _ref_belongs(ref: str | None, upload_id: str) -> bool:
    match = _REGISTRY_REF.fullmatch(ref or "")
    return match is not None and match.group(1) == uuid.UUID(upload_id).hex


def run_upload(
    cfg: Config,
    client: Any,
    *,
    owner_id: str,
    staging_label: str,
    key_resolver: KeyResolver,
    known_hosts_lines: Sequence[str],
    runner: Runner = subprocess.run,
    rsync_timeout: float = 180.0,
    max_transfer_rounds: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    snapshot: SourceSnapshot | None = None,
    expected_manifest_sha256: str | None = None,
) -> UploadOutcome:
    """Run (or resume) one upload of the current local source. Returns an outcome; raises on definite refusal.

    `staging_label` only names the local preview; the server issues the real staging id with every upload.
    A changed manifest is a different journal and therefore a new upload with a new staging; the same
    manifest resumes the existing unfrozen operation or its recorded terminal state.
    """
    profile = cfg.server
    if profile is None:
        raise UploadError("server: a validated profile is required")
    try:
        node_id = profile.require_node_id()
    except ProfileError as exc:
        raise UploadError(str(exc)) from exc
    own_snapshot = snapshot is None
    if snapshot is None:
        snapshot = snapshot_source(cfg, owner_id=owner_id, staging_id=staging_label)
    try:
        if expected_manifest_sha256 is not None and snapshot.manifest_sha256 != expected_manifest_sha256:
            # The transfer set the caller previewed is not what the source holds now: explicit outcome, no effect.
            return _outcome(snapshot, None, state="source_changed", changed=True)
        with Journal(journal_path(cfg, node_id, snapshot.manifest_sha256)) as journal:
            return _run(cfg, client, journal, snapshot, node_id, key_resolver, known_hosts_lines, runner,
                        rsync_timeout, max_transfer_rounds, sleep)
    finally:
        if own_snapshot:
            snapshot.cleanup()


def _outcome(snapshot: SourceSnapshot, status: UploadStatus | None, *, state: str | None = None,
             unknown: str | None = None, changed: bool = False) -> UploadOutcome:
    return UploadOutcome(
        state=state or (status.state if status else "unknown"), upload_id=status.upload_id if status else None,
        staging_id=status.staging_id if status else None,
        workspace_revision=status.workspace_revision if status else None,
        manifest_sha256=snapshot.manifest_sha256,
        verified_manifest_sha256=status.verified_manifest_sha256 if status else None,
        error_code=status.error_code if status else None, source_changed=changed, unknown_effect=unknown,
    )


def _source_changed(cfg: Config, snapshot: SourceSnapshot) -> bool:
    try:
        snapshot.check_source_unchanged(cfg)
    except SourceChanged:
        return True
    return False


class UploadUnknown(Exception):
    def __init__(self, step: str) -> None:
        super().__init__(f"{step} effect unknown")
        self.step = step


def _read_status(client: Any, upload_id: str) -> UploadStatus | None:
    try:
        return client.upload_status(upload_id)
    except OwnerClientError:
        return None


def _register(client: Any, journal: Journal, snapshot: SourceSnapshot, node_id: str):
    """Register with the persisted command id; a lost response repeats the SAME command, never a new one."""
    payload = snapshot.register_payload(node_id)
    command_id = journal.command(f"register:{int(journal.data.get('attempt', 0))}")
    last: OwnerClientError | None = None
    for _ in range(_UNKNOWN_RETRIES + 1):
        try:
            return client.register_upload(command_id, payload)
        except OwnerClientError as exc:
            if not exc.outcome_unknown:
                raise UploadError(f"register refused: {exc.code}") from exc
            last = exc
    raise UploadUnknown("register") from last


def _command_step(client: Any, journal: Journal, status: UploadStatus, step: str) -> UploadStatus:
    """verify/activate with one durable command id per (step, upload, expected revision).

    After a response is lost the registry status is read: a moved revision is the evidence that the command
    took effect; an unchanged status means the same command may be replayed (it is idempotent by id).
    """
    send = client.verify_upload if step == "verify" else client.activate_upload
    command_id = journal.command(f"{step}:{status.upload_id}:{status.revision}")
    for _ in range(_UNKNOWN_RETRIES + 1):
        try:
            return send(status.upload_id, command_id, status.revision)
        except OwnerClientError as exc:
            if not exc.outcome_unknown:
                if exc.code == "stale_revision":
                    fresh = _read_status(client, status.upload_id)
                    if fresh is not None and fresh.revision != status.revision:
                        return fresh
                raise UploadError(f"{step} refused: {exc.code}") from exc
        seen = _read_status(client, status.upload_id)
        if seen is not None and seen.revision != status.revision:
            return seen
    raise UploadUnknown(step)


def _run(cfg, client, journal, snapshot, node_id, key_resolver, known_hosts_lines, runner, timeout, rounds, sleep):
    assert cfg.server is not None
    status: UploadStatus | None = None
    try:
        registration = _register(client, journal, snapshot, node_id)
        status = _read_status(client, registration.status.upload_id) or registration.status
        if (status.server_id != node_id or status.manifest_sha256 != snapshot.manifest_sha256
                or status.files_count != snapshot.files_count or status.total_bytes != snapshot.total_bytes):
            raise UploadError("registry upload does not describe this snapshot")
        if status.state in ("failed", "expired"):
            # A terminal operation is never reused: the next run registers a brand-new upload (new command id).
            journal.data["attempt"] = int(journal.data.get("attempt", 0)) + 1
            journal.save()
            return _outcome(snapshot, status, changed=_source_changed(cfg, snapshot))
        try:
            target = resolve_transport_descriptor(cfg.server, registration.descriptor)
        except TransportError as exc:
            raise UploadError(str(exc)) from exc
        if target.staging_id != status.staging_id:
            raise UploadError("transport descriptor names a different staging than the registry")

        transfers = 0
        while status.state != "active":
            if status.state == "verifying":
                for _ in range(3):  # another actor holds the verify lease; wait, never re-send blindly
                    sleep(1.0)
                    status = _read_status(client, status.upload_id) or status
                    if status.state != "verifying":
                        break
                if status.state == "verifying":
                    raise UploadUnknown("verify")
            elif status.state in ("registered", "staging"):
                if transfers >= rounds:
                    break  # the server keeps refusing the staged bytes; report its state and error_code
                transfers += 1
                upload_snapshot(cfg, snapshot, target, key_resolver=key_resolver,
                                known_hosts_lines=known_hosts_lines, runner=runner, timeout=timeout)
                status = _command_step(client, journal, status, "verify")
            elif status.state == "verified":
                if status.verified_manifest_sha256 != snapshot.manifest_sha256:
                    raise UploadError("server verified a different digest than the snapshot manifest")
                status = _command_step(client, journal, status, "activate")
            else:
                break
        if status.state == "active":
            if not _ref_belongs(status.workspace_revision, status.upload_id):
                raise UploadError("active status carries no registry revision reference for this upload")
            if status.verified_manifest_sha256 != snapshot.manifest_sha256:
                raise UploadError("active revision digest differs from the snapshot manifest")
        return _outcome(snapshot, status, changed=_source_changed(cfg, snapshot))
    except UploadUnknown as unknown:
        current = _read_status(client, status.upload_id) if status is not None else None
        return _outcome(snapshot, current or status, state="unknown", unknown=unknown.step,
                        changed=_source_changed(cfg, snapshot))
