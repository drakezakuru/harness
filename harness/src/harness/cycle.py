"""Cycle token registry and at-least-once event ledger (`SID-01` / `PROTOCOL.md`).

One active cycle lock (`active.lock` per `folder_token`) prevents split-brain runs
across `read_only`, `ask`, and `full` permissions. Lock files are NEVER unlinked in
`release()` or `recover_stale()` to prevent flock inode races.
"""

from __future__ import annotations

import datetime as _dt
import fcntl
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import ConflictError, atomic_write_bytes, atomic_write_text, safe_open_read_bytes
from harness.port import ToolError

LOGGER = logging.getLogger(__name__)

TERMINAL_TOKEN_STATUSES = frozenset({"stopped", "completed", "error", "abandoned"})
ALL_TOKEN_STATUSES = frozenset({"running", "stopping"}) | TERMINAL_TOKEN_STATUSES


class CycleBusy(RuntimeError):
    """Another active cycle currently holds the lock for this folder_token."""


class CycleProtocolError(ValueError):
    """Ledger or token invariant violation (`sidecar_protocol`)."""


def folder_token_for(workspace: Path) -> str:
    """Compute canonical `sha256:<hex16>` folder token from realpath(workspace)."""
    real = os.path.realpath(workspace)
    digest = hashlib.sha256(real.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
    return f"sha256:{digest}"


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def process_start_time(pid: int) -> str:
    """Return a live process's Linux start time (no signal, including signal zero)."""
    if pid <= 0:
        return ""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return ""
    # comm may contain parentheses. State is field 3, start time is field 22.
    rparen = raw.rfind(")")
    fields = raw[rparen + 1 :].split() if rparen >= 0 else []
    return fields[19] if len(fields) > 19 and fields[0] not in {"Z", "X", "x"} else ""


def is_pid_alive(pid: int, start_time: str = "") -> bool:
    actual = process_start_time(pid)
    return bool(actual) and (not start_time or actual == start_time)


@dataclass(frozen=True)
class CycleToken:
    cycle_id: str
    session_id: str
    project_root: str
    folder_token: str
    pid: int
    start_time: str
    started_at: str
    heartbeat_at: str
    status: str
    owner_nonce: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CycleToken:
        return cls(
            cycle_id=str(data["cycle_id"]),
            session_id=str(data["session_id"]),
            project_root=str(data["project_root"]),
            folder_token=str(data["folder_token"]),
            pid=int(data["pid"]),
            start_time=str(data.get("start_time", "")),
            started_at=str(data["started_at"]),
            heartbeat_at=str(data["heartbeat_at"]),
            status=str(data["status"]),
            owner_nonce=str(data["owner_nonce"]),
        )


def _token_hex(folder_token: str) -> str:
    if not re.fullmatch(r"sha256:[0-9a-f]{16}", folder_token):
        raise CycleProtocolError("invalid folder token")
    return folder_token.replace(":", "_")


def _cycle_id_component(cycle_id: str) -> str:
    if (not cycle_id or cycle_id != cycle_id.strip() or cycle_id in {".", ".."}
            or any(c in cycle_id for c in "/\\:") or any(ord(c) < 32 for c in cycle_id)):
        raise CycleProtocolError("invalid cycle ID")
    return cycle_id


def _check_cycle_dir(root: Path, directory: Path) -> Path:
    """Disallow redirecting artifact or lock directories through a workspace symlink."""
    current = root
    for part in directory.relative_to(root).parts:
        current /= part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise CycleProtocolError("unsafe cycle directory")
    return directory


class CycleRegistry:
    """Per-folder cycle lock & token ownership manager."""

    def __init__(self, project_root: Path, *, state_dir: Path, read_only: bool = False) -> None:
        self.project_root = Path(os.path.realpath(project_root))
        self.state_dir = Path(os.path.realpath(state_dir))
        self.read_only = bool(read_only)
        if self.read_only and self.state_dir.is_relative_to(self.project_root):
            raise CycleProtocolError("read-only cycle state must be outside the workspace")
        self.folder_token = folder_token_for(self.project_root)
        self._lock_dir = self.state_dir / "cycles" / _token_hex(self.folder_token)
        self._lock_path = self._lock_dir / "active.lock"
        self._active_token_ref = self._lock_dir / "current_token.json"
        self._fd: int | None = None
        self._token: CycleToken | None = None

    def cycle_dir(self, cycle_id: str) -> Path:
        """Directory for cycle metadata & EventLedger (outside workspace in read_only mode)."""
        safe_id = _cycle_id_component(cycle_id)
        if self.read_only:
            return _check_cycle_dir(self.state_dir, self._lock_dir / safe_id)
        return _check_cycle_dir(self.project_root, self.project_root / ".harness" / "cycles" / safe_id)

    @contextmanager
    def guard_artifact_write(self) -> Iterator[None]:
        """Serialize manual snapshots/rollbacks with the runtime's per-workspace lock."""
        fd = self._acquire_lock_nonblocking()
        try:
            yield
        finally:
            os.close(fd)

    @staticmethod
    def _artifact_key(cycle_id: str) -> str:
        return hashlib.sha256(_cycle_id_component(cycle_id).encode("utf-8")).hexdigest()

    def write_authority(self, cycle_id: str) -> tuple[Path, str]:
        return self._lock_dir, f"writes-{self._artifact_key(cycle_id)}.jsonl"

    def preview_key(self, *, create: bool = False) -> bytes:
        name = "rewind-preview.key"
        try:
            key, _, info = safe_open_read_bytes(self._lock_dir, name, max_bytes=32)
        except ToolError as exc:
            if not create or not isinstance(exc.__cause__, FileNotFoundError):
                raise
            try:
                atomic_write_bytes(Path(name), os.urandom(32), workspace=self._lock_dir,
                                   mode=0o600, expect_missing=True)
            except ConflictError:
                pass
            return self.preview_key()
        if len(key) != 32 or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise ToolError("invalid host rewind authentication key")
        return key

    def _prune_artifacts(self, active_cycle_id: str) -> None:
        from harness.snapshot import prune_snapshots

        # Only the project owning this exact lock can prune its artifacts. The
        # protected cycle is either about to resume or has only just finished.
        try:
            prune_snapshots(self.cycle_dir(active_cycle_id).parent, active_cycle_id=active_cycle_id,
                            preserve_evidence=True)
        except (OSError, ValueError, ToolError) as exc:
            LOGGER.warning("cycle artifact retention skipped: %s", type(exc).__name__)

    def _token_path(self, cycle_id: str) -> Path:
        return self.cycle_dir(cycle_id) / "token.json"

    def _read_current_token(self) -> CycleToken | None:
        if not self._active_token_ref.is_file():
            return None
        try:
            ref = json.loads(self._active_token_ref.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(ref, dict):
            return None
        token_file = ref.get("token_path")
        if isinstance(token_file, str):
            p = Path(token_file)
            if p.is_file():
                try:
                    return CycleToken.from_dict(json.loads(p.read_text(encoding="utf-8")))
                except (OSError, ValueError, KeyError, TypeError):
                    pass
        try:
            return CycleToken.from_dict(ref)
        except (ValueError, KeyError, TypeError):
            return None

    def _write_token(self, token: CycleToken) -> None:
        tpath = self._token_path(token.cycle_id)
        tpath.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(token.to_dict(), ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(tpath, payload, mode=0o600, create_parents=True)
        ref_payload = json.dumps({**token.to_dict(), "token_path": str(tpath)}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self._active_token_ref, ref_payload, mode=0o600, create_parents=True)

    def _acquire_lock_nonblocking(self) -> int:
        _check_cycle_dir(self.state_dir, self._lock_dir).mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(fd)
            raise CycleBusy(f"active cycle lock busy for {self.folder_token}") from exc
        except OSError:
            os.close(fd)
            raise
        return fd

    def claim(self, cycle_id: str, session_id: str) -> tuple[CycleToken, dict[str, Any] | None]:
        """Non-blocking claim of the per-folder cycle lock. Must run BEFORE HandoffStore.claim()."""
        if self._fd is not None:
            raise CycleBusy("registry instance already holds an active cycle")
        fd = self._acquire_lock_nonblocking()
        recovered: dict[str, Any] | None = None
        try:
            recovered = self._recover_under_lock()
            self._prune_artifacts(cycle_id)
            now = utc_now_iso()
            pid = os.getpid()
            token = CycleToken(
                cycle_id=cycle_id,
                session_id=session_id,
                project_root=str(self.project_root),
                folder_token=self.folder_token,
                pid=pid,
                start_time=process_start_time(pid),
                started_at=now,
                heartbeat_at=now,
                status="running",
                owner_nonce=uuid.uuid4().hex,
            )
            self._write_token(token)
            self._fd = fd
            self._token = token
            return token, recovered
        except Exception:
            os.close(fd)
            raise

    def _recover_under_lock(self) -> dict[str, Any] | None:
        prior = self._read_current_token()
        if prior is None or prior.status in TERMINAL_TOKEN_STATUSES:
            return None
        # We hold the flock, so prior owner cannot be holding it; mark abandoned.
        abandoned = CycleToken(
            cycle_id=prior.cycle_id,
            session_id=prior.session_id,
            project_root=prior.project_root,
            folder_token=prior.folder_token,
            pid=prior.pid,
            start_time=prior.start_time,
            started_at=prior.started_at,
            heartbeat_at=prior.heartbeat_at,
            status="abandoned",
            owner_nonce=prior.owner_nonce,
        )
        tpath = Path(prior.project_root) / ".harness" / "cycles" / prior.cycle_id / "token.json"
        ro_tpath = self._lock_dir / prior.cycle_id / "token.json"
        for candidate in (tpath, ro_tpath):
            if candidate.parent.exists():
                try:
                    atomic_write_text(
                        candidate,
                        json.dumps(abandoned.to_dict(), ensure_ascii=False, indent=2) + "\n",
                        mode=0o600,
                        create_parents=True,
                    )
                except OSError:
                    pass
        atomic_write_text(
            self._active_token_ref,
            json.dumps(abandoned.to_dict(), ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
            create_parents=True,
        )
        return {
            "previous_cycle": prior.cycle_id,
            "previous_session": prior.session_id,
            "warning": f"stale cycle {prior.cycle_id} recovered as abandoned",
        }

    def recover_stale(self) -> dict[str, Any] | None:
        """Inspect lock and recover stale non-terminal token if process/flock is free. NEVER steals a live token."""
        if self._fd is not None:
            # Already held by this registry instance -> refuse to steal live token.
            return None
        prior = self._read_current_token()
        if prior is None or prior.status in TERMINAL_TOKEN_STATUSES:
            return None
        # Try non-blocking lock; if held by another process (or pid alive), refuse recovery.
        try:
            fd = self._acquire_lock_nonblocking()
        except CycleBusy:
            return None
        try:
            if is_pid_alive(prior.pid, prior.start_time):
                # Edge case: pid still alive even though flock not held yet during transition.
                return None
            return self._recover_under_lock()
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def heartbeat(self, token: CycleToken) -> CycleToken:
        """Update heartbeat timestamp without changing ownership."""
        if self._token is None or self._fd is None:
            raise CycleProtocolError("cannot heartbeat without an active claimed lock")
        if token.owner_nonce != self._token.owner_nonce or token.cycle_id != self._token.cycle_id:
            raise CycleProtocolError("owner_nonce mismatch on heartbeat")
        updated = CycleToken(
            cycle_id=self._token.cycle_id,
            session_id=self._token.session_id,
            project_root=self._token.project_root,
            folder_token=self._token.folder_token,
            pid=self._token.pid,
            start_time=self._token.start_time,
            started_at=self._token.started_at,
            heartbeat_at=utc_now_iso(),
            status=self._token.status,
            owner_nonce=self._token.owner_nonce,
        )
        self._write_token(updated)
        self._token = updated
        return updated

    def set_status(self, token: CycleToken, status: str) -> CycleToken:
        if status not in ALL_TOKEN_STATUSES:
            raise ValueError(f"invalid cycle token status: {status!r}")
        if self._token is None or self._fd is None:
            raise CycleProtocolError("cannot update status without active lock")
        if token.owner_nonce != self._token.owner_nonce or token.cycle_id != self._token.cycle_id:
            raise CycleProtocolError("owner_nonce mismatch on status update")
        updated = CycleToken(
            cycle_id=self._token.cycle_id,
            session_id=self._token.session_id,
            project_root=self._token.project_root,
            folder_token=self._token.folder_token,
            pid=self._token.pid,
            start_time=self._token.start_time,
            started_at=self._token.started_at,
            heartbeat_at=utc_now_iso(),
            status=status,
            owner_nonce=self._token.owner_nonce,
        )
        self._write_token(updated)
        self._token = updated
        return updated

    def release(self, token: CycleToken, *, status: str = "stopped") -> CycleToken:
        """Release lock only if owned by `token.owner_nonce`. NEVER unlinks `active.lock`."""
        if status not in TERMINAL_TOKEN_STATUSES:
            raise ValueError(f"terminal status required for release, got {status!r}")
        if self._token is None or self._fd is None:
            raise CycleProtocolError("release called when no lock is held")
        if token.owner_nonce != self._token.owner_nonce or token.cycle_id != self._token.cycle_id:
            raise CycleProtocolError("cannot release cycle lock -- owner_nonce mismatch")
        final_token = self.set_status(token, status)
        self._prune_artifacts(token.cycle_id)
        fd = self._fd
        self._fd = None
        self._token = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return final_token


class GlobalCycleRegistry:
    """Cross-folder active cycle registry (`LIF-05`) backed by `<state_dir>/active-cycles.json`."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(os.path.realpath(state_dir))
        self.path = self.state_dir / "active-cycles.json"
        self._lock_path = self.state_dir / "active-cycles.lock"

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        self.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + 0.25
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise CycleBusy("global cycle registry is busy") from exc
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    def _signal_path(self, cycle_id: str, folder_token: str) -> Path:
        return self.state_dir / "cycles" / _token_hex(folder_token) / _cycle_id_component(cycle_id) / "stop.signal"

    def stop_signal_path(self, token: CycleToken) -> Path:
        return self._signal_path(token.cycle_id, token.folder_token)

    def _load_entries(self) -> dict[str, dict[str, Any]]:
        try:
            raw, _, _ = safe_open_read_bytes(self.state_dir, self.path.name)
        except ToolError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return {}
            raise
        data = json.loads(raw)
        if isinstance(data, dict) and data.get("version") == 1 and isinstance(data.get("cycles"), list):
            # Retired Electron format contains no verified owner identities or stop endpoints.
            return {}
        if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("cycles"), dict):
            raise CycleProtocolError("invalid global cycle registry schema")
        live: dict[str, dict[str, Any]] = {}
        for cid, entry in data["cycles"].items():
            if not isinstance(entry, dict) or entry.get("cycle_id") != cid:
                continue
            if entry.get("status") not in {"running", "stopping"}:
                continue
            nonce, pid, st = entry.get("owner_nonce"), entry.get("pid"), entry.get("start_time")
            folder, project = entry.get("folder_token"), entry.get("project_root")
            if (not isinstance(nonce, str) or not re.fullmatch(r"[0-9a-f]{32}", nonce)
                    or type(pid) is not int or not isinstance(st, str)
                    or not isinstance(project, str) or not isinstance(folder, str)
                    or not Path(project).is_absolute() or folder_token_for(Path(project)) != folder):
                continue
            try:
                sig = self._signal_path(cid, folder)
            except CycleProtocolError:
                continue
            if st and is_pid_alive(pid, st):
                live[cid] = {**entry, "stop_signal_path": str(sig)}
        return live

    def _save_entries(self, entries: dict[str, dict[str, Any]]) -> None:
        payload = json.dumps({"v": 1, "cycles": entries}, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.path, payload, workspace=self.state_dir, mode=0o600)

    def register(self, token: CycleToken, *, stop_signal_path: Path | None = None) -> None:
        sig = self.stop_signal_path(token)
        if stop_signal_path is not None and stop_signal_path != sig:
            raise CycleProtocolError("non-canonical stop endpoint")
        if (token.status not in {"running", "stopping"} or not token.start_time
                or not re.fullmatch(r"[0-9a-f]{32}", token.owner_nonce)
                or token.folder_token != folder_token_for(Path(token.project_root))
                or not is_pid_alive(token.pid, token.start_time)):
            raise CycleProtocolError("cannot register an unverified active cycle")
        with self._write_lock():
            entries = self._load_entries()
            previous = entries.get(token.cycle_id)
            if previous is not None:
                if previous["owner_nonce"] != token.owner_nonce:
                    raise CycleBusy("cycle ID already registered")
                return  # Don't overwrite a stop request on re-registration.
            entries[token.cycle_id] = {**token.to_dict(), "stop_signal_path": str(sig)}
            self._save_entries(entries)

    def unregister(self, cycle_id: str, *, owner_nonce: str | None = None) -> None:
        with self._write_lock():
            entries = self._load_entries()
            entry = entries.get(cycle_id)
            if entry is not None and (owner_nonce is None or entry["owner_nonce"] == owner_nonce):
                del entries[cycle_id]
                self._save_entries(entries)

    def list_active(self) -> list[dict[str, Any]]:
        # Atomic replace means a read observes one complete generation without waiting for a writer.
        return [{k: v for k, v in entry.items() if k != "owner_nonce"} for entry in self._load_entries().values()]

    def _request_stops(self, cycle_id: str | None, reason: str) -> list[str]:
        with self._write_lock():
            entries = self._load_entries()
            requested: list[str] = []
            try:
                for cid, entry in entries.items():
                    if cycle_id is not None and cid != cycle_id:
                        continue
                    sig = self._signal_path(cid, entry["folder_token"])
                    payload = {"cycle_id": cid, "owner_nonce": entry["owner_nonce"], "reason": reason, "ts": utc_now_iso()}
                    atomic_write_text(
                        sig, json.dumps(payload, ensure_ascii=False) + "\n",
                        workspace=self.state_dir, mode=0o600, create_parents=True,
                    )
                    entry["status"] = "stopping"
                    requested.append(cid)
            finally:
                if requested:
                    self._save_entries(entries)
            return requested

    def stop_cycle(self, cycle_id: str, *, reason: str = "global_stop") -> bool:
        return bool(self._request_stops(_cycle_id_component(cycle_id), reason))

    def stop_all(self, *, reason: str = "global_stop") -> list[str]:
        """Request cooperative stop; returned IDs are not terminal acknowledgments."""
        return self._request_stops(None, reason)

    @staticmethod
    def is_stop_signaled(stop_signal_path: Path, *, token: CycleToken | None = None) -> bool:
        try:
            raw, _, _ = safe_open_read_bytes(stop_signal_path.parent, stop_signal_path.name, max_bytes=4096)
            payload = json.loads(raw)
        except (OSError, ValueError, ToolError):
            return False
        if not isinstance(payload, dict):
            return False
        if token is None:
            return isinstance(payload.get("owner_nonce"), str) and payload.get("cycle_id") == stop_signal_path.parent.name
        return payload.get("cycle_id") == token.cycle_id and payload.get("owner_nonce") == token.owner_nonce


def reconcile_cycle_state(
    project_root: Path,
    *,
    state_dir: Path,
    session_dir: Path | None = None,
    expected_hashes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Inspect lock/checkpoint and distinguish clean pause vs crash recovery + workspace drift (`LIF-03/04`)."""
    reg = CycleRegistry(project_root, state_dir=state_dir)
    prior = reg._read_current_token()
    recovered = reg.recover_stale()

    cp: dict[str, Any] | None = None
    if session_dir is not None:
        cp_path = Path(session_dir) / "checkpoint.json"
        if cp_path.is_file():
            try:
                loaded = json.loads(cp_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cp = loaded
            except (OSError, ValueError):
                cp = None

    clean_close = bool(cp.get("clean_close")) if cp else False
    step = int(cp.get("step", 0)) if cp else 0
    drift: list[str] = []
    if expected_hashes:
        root_real = Path(os.path.realpath(project_root))
        for rel, want_sha in expected_hashes.items():
            target = root_real / rel
            if not target.is_file():
                drift.append(rel)
                continue
            cur_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if cur_sha != want_sha:
                drift.append(rel)

    if recovered is None and prior is not None and prior.status not in TERMINAL_TOKEN_STATUSES:
        return {
            "status": prior.status,
            "recovery_kind": "live",
            "cycle": prior.cycle_id,
            "step": step,
            "clean_close": False,
            "modified_since_checkpoint": drift,
            "warning": None,
        }

    is_crash = bool(recovered is not None) or (cp is not None and not clean_close and not bool(cp.get("finished")))
    kind = "recovered_after_crash" if is_crash else "paused"
    warn_parts: list[str] = []
    if is_crash:
        warn_parts.append("recovered after unexpected termination")
    if drift:
        warn_parts.append(f"files modified after checkpoint: {', '.join(drift)}")

    return {
        "status": prior.status if prior else "idle",
        "recovery_kind": kind,
        "cycle": (recovered or {}).get("previous_cycle") or (prior.cycle_id if prior else None),
        "step": step,
        "clean_close": clean_close,
        "modified_since_checkpoint": drift,
        "warning": "; ".join(warn_parts) if warn_parts else None,
    }


def _canonical_event_Comparable(ev: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in ev.items() if k != "ts"}


def _ledger_recovery_marker(torn_line: bytes) -> bytes:
    # Disk-only marker, bound to the exact preserved bytes; never a wire event.
    digest = hashlib.sha256(torn_line).hexdigest().encode("ascii")
    return b'{"_ledger_recovery":"sha256:' + digest + b'"}'


class EventLedger:
    """Append-only durable `events.jsonl` ledger with monotonic `seq >= 1` and `event_id` dedup."""

    def __init__(self, cycle_dir: Path) -> None:
        self.cycle_dir = Path(cycle_dir)
        self.path = self.cycle_dir / "events.jsonl"
        self.warnings: list[str] = []
        self._by_seq: dict[int, dict[str, Any]] = {}
        self._by_id: dict[str, dict[str, Any]] = {}
        self._next_seq = 1
        self._append_prefix = b""
        self._load()

    def _load(self) -> None:
        if not self.cycle_dir.exists():
            return
        try:
            raw, _, _ = safe_open_read_bytes(self.cycle_dir, self.path.name, max_bytes=64 * 1024 * 1024)
        except ToolError as exc:
            if isinstance(exc.__cause__, FileNotFoundError):
                return
            raise
        if not raw:
            return
        # Split only on LF, preserving CR and other bytes for the recovery marker.
        lines = raw.split(b"\n")
        self._append_prefix = b"\n" if lines[-1] else b""
        idx = 0
        while idx < len(lines):
            line_bytes = lines[idx]
            if not line_bytes.strip():
                idx += 1
                continue
            try:
                obj = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if idx == len(lines) - 1:
                    self.warnings.append(f"truncated trailing ledger line ignored: {type(exc).__name__}")
                    self._append_prefix = b"\n" + _ledger_recovery_marker(line_bytes) + b"\n"
                    break
                if idx + 2 < len(lines) and lines[idx + 1] == _ledger_recovery_marker(line_bytes):
                    self.warnings.append(f"ledger recovery marker: torn line {idx + 1} preserved and ignored")
                    idx += 2
                    continue
                raise CycleProtocolError(f"corrupt event ledger line {idx + 1}") from exc
            if not isinstance(obj, dict):
                raise CycleProtocolError(f"invalid ledger record at line {idx + 1}")
            existing = self._validate_record(obj)
            if existing is None:
                self._remember(obj)
            idx += 1

    def _validate_record(self, ev: dict[str, Any], *, seq_optional: bool = False) -> dict[str, Any] | None:
        """Use the same identity, dedup and ordering rules before loading or appending."""
        if "seq" in ev:
            if type(ev["seq"]) is not int or ev["seq"] < 1:
                raise CycleProtocolError("sidecar_protocol: seq must be int >= 1")
        elif not seq_optional:
            raise CycleProtocolError("sidecar_protocol: seq must be int >= 1")
        ev_id = ev.get("event_id")
        if not isinstance(ev_id, str) or not ev_id:
            raise CycleProtocolError("sidecar_protocol: event_id must be a nonempty string")

        if ev_id in self._by_id:
            existing = self._by_id[ev_id]
            cmp_new = _canonical_event_Comparable(ev)
            cmp_old = _canonical_event_Comparable(existing)
            if "seq" not in ev:
                cmp_old.pop("seq", None)
            if cmp_new != cmp_old:
                raise CycleProtocolError("sidecar_protocol: duplicate event_id with mismatched payload")
            return existing

        seq = ev.get("seq", self._next_seq)
        if seq in self._by_seq:
            raise CycleProtocolError("sidecar_protocol: conflicting payload for same seq")
        if seq != self._next_seq:
            raise CycleProtocolError(f"sidecar_protocol: seq gap expected {self._next_seq}, got {seq}")
        return None

    def _remember(self, ev: dict[str, Any]) -> None:
        self._by_seq[ev["seq"]] = ev
        self._by_id[ev["event_id"]] = ev
        self._next_seq = ev["seq"] + 1

    def last_seq(self) -> int:
        return self._next_seq - 1

    def emit(self, event_dict: dict[str, Any]) -> dict[str, Any]:
        """Persist one event record to `events.jsonl` and fsync BEFORE returning for stdout emission."""
        ev = dict(event_dict)
        ev.setdefault("v", 1)
        if "event_id" not in ev:
            ev["event_id"] = f"ev-{uuid.uuid4().hex[:12]}"
        existing = self._validate_record(ev, seq_optional=True)
        if existing is not None:
            return dict(existing)
        ev.setdefault("seq", self._next_seq)
        ev.setdefault("ts", utc_now_iso())

        self.cycle_dir.mkdir(parents=True, exist_ok=True)
        line = self._append_prefix + (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            pending = memoryview(line)
            while pending:
                written = os.write(fd, pending)
                if written <= 0:
                    raise OSError("event ledger append made no progress")
                pending = pending[written:]
            os.fsync(fd)
        finally:
            os.close(fd)

        self._append_prefix = b""
        self._remember(ev)
        return dict(ev)

    def read_from(self, from_seq: int = 1) -> list[dict[str, Any]]:
        """Replay events with `seq >= from_seq`, deduplicated by `event_id` in seq order."""
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        for seq in sorted(self._by_seq):
            if seq < from_seq:
                continue
            ev = self._by_seq[seq]
            ev_id = str(ev["event_id"])
            if ev_id in seen:
                continue
            seen.add(ev_id)
            out.append(dict(ev))
        return out
