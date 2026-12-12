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

from harness.atomic_write import (
    ConflictError, atomic_write_bytes, atomic_write_text, safe_open_read_bytes, safe_unlink,
)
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
        # S133-13: a live simple-profile writer on the same workspace is exclusive too.
        if SimpleWorkspaceLock(self.state_dir, self.project_root, cycle_id).is_held_by_live_process():
            raise CycleBusy(f"simple workspace lock busy for {self.folder_token}")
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


class EventLedger:
    """Append-only durable `events.jsonl` ledger with monotonic `seq >= 1` and `event_id` dedup."""

    def __init__(self, cycle_dir: Path) -> None:
        self.cycle_dir = Path(cycle_dir)
        self.path = self.cycle_dir / "events.jsonl"
        self.warnings: list[str] = []
        self._by_seq: dict[int, dict[str, Any]] = {}
        self._by_id: dict[str, dict[str, Any]] = {}
        self._next_seq = 1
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
        ends_with_nl = raw.endswith(b"\n")
        lines = raw.splitlines()
        max_seq = 0
        for idx, line_bytes in enumerate(lines):
            is_last = idx == len(lines) - 1
            if not line_bytes.strip():
                continue
            try:
                if is_last and not ends_with_nl:
                    # Crash mid-line; check JSON validity before deciding whether to drop
                    obj = json.loads(line_bytes.decode("utf-8"))
                    # Even if parsable, missing trailing newline indicates incomplete write; drop cautiously?
                    # Only drop if invalid or incomplete; wait: handoff drops only unparsable/incomplete EOF.
                    if not isinstance(obj, dict) or "seq" not in obj or "event_id" not in obj:
                        raise ValueError("incomplete trailing record")
                else:
                    obj = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                if is_last:
                    self.warnings.append(f"truncated trailing ledger line ignored: {type(exc).__name__}")
                    break
                raise CycleProtocolError(f"corrupt event ledger line {idx + 1}") from exc
            if not isinstance(obj, dict) or "seq" not in obj or "event_id" not in obj:
                if is_last and not ends_with_nl:
                    self.warnings.append("incomplete trailing ledger record ignored")
                    break
                raise CycleProtocolError(f"invalid ledger record at line {idx + 1}")
            seq = int(obj["seq"])
            ev_id = str(obj["event_id"])
            self._by_seq[seq] = obj
            self._by_id[ev_id] = obj
            if seq > max_seq:
                max_seq = seq
        self._next_seq = max_seq + 1

    def last_seq(self) -> int:
        return self._next_seq - 1

    def emit(self, event_dict: dict[str, Any]) -> dict[str, Any]:
        """Persist one event record to `events.jsonl` and fsync BEFORE returning for stdout emission."""
        ev = dict(event_dict)
        ev.setdefault("v", 1)
        if "event_id" not in ev or not ev["event_id"]:
            ev["event_id"] = f"ev-{uuid.uuid4().hex[:12]}"
        ev_id = str(ev["event_id"])

        if ev_id in self._by_id:
            existing = self._by_id[ev_id]
            # Duplicate event_id -> idempotent if payload matches (ignoring seq if omitted on retry)
            cmp_new = {k: v for k, v in _canonical_event_Comparable(ev).items() if k != "seq" or "seq" in ev}
            cmp_old = dict(_canonical_event_Comparable(existing))
            if "seq" not in ev:
                cmp_old.pop("seq", None)
            if cmp_new != cmp_old:
                raise CycleProtocolError("sidecar_protocol: duplicate event_id with mismatched payload")
            return dict(existing)

        if "seq" in ev and ev["seq"] is not None:
            seq = int(ev["seq"])
            if seq < 1:
                raise CycleProtocolError("sidecar_protocol: seq must be >= 1")
            if seq in self._by_seq:
                existing = self._by_seq[seq]
                if _canonical_event_Comparable(existing) != _canonical_event_Comparable(ev):
                    raise CycleProtocolError("sidecar_protocol: conflicting payload for same seq")
                return dict(existing)
            if seq != self._next_seq:
                raise CycleProtocolError(f"sidecar_protocol: seq gap expected {self._next_seq}, got {seq}")
        else:
            seq = self._next_seq
            ev["seq"] = seq

        ev.setdefault("ts", utc_now_iso())

        self.cycle_dir.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(str(self.path), os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

        self._by_seq[seq] = ev
        self._by_id[ev_id] = ev
        self._next_seq = max(self._next_seq, seq + 1)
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


class UndoUnavailable(RuntimeError):
    """No previous step snapshot is available (`S133-13` simple profile)."""

    code = "undo_unavailable"


class UndoConflict(RuntimeError):
    """The workspace changed after the current step snapshot; undo would overwrite it."""

    code = "undo_conflict"


class RedoUnavailable(RuntimeError):
    """No next step snapshot is available (`S133-13` simple profile)."""

    code = "redo_unavailable"


class RedoConflict(RuntimeError):
    """The workspace changed after the current step snapshot; redo would overwrite it."""

    code = "redo_conflict"


class SimpleWorkspaceLock:
    """Lightweight per-workspace lock for the `simple` profile (`S133-13`).

    It replaces `CycleRegistry.claim` for concurrency control without creating a
    cycle directory, token or event ledger. The only artifact is a `0600` lock
    file in the host state directory, named by the workspace folder token. The
    lock is taken with an atomic exclusive create, an owner is alive only when
    both PID and `/proc` start time match, and stale/broken locks are recovered.
    """

    MAX_LOCK_BYTES = 4096

    def __init__(self, state_dir: Path, workspace: Path, cycle_id: str) -> None:
        self.state_dir = Path(os.path.realpath(state_dir))
        self.workspace = Path(os.path.realpath(workspace))
        self.folder_token = folder_token_for(self.workspace)
        self.cycle_id = _cycle_id_component(cycle_id)
        self.path = self.state_dir / f"cycle-{_token_hex(self.folder_token)}.lock"
        self._digest: str | None = None

    def is_held_by_live_process(self) -> bool:
        """Read-only probe: True only for an unchanged lock with a live PID/start time."""
        try:
            raw, _, _ = safe_open_read_bytes(
                self.state_dir, self.path.name, max_bytes=self.MAX_LOCK_BYTES,
            )
        except ToolError:
            return False
        return self._owner_alive(raw)

    @staticmethod
    def _owner_alive(raw: bytes) -> bool:
        try:
            data = json.loads(raw)
        except (UnicodeDecodeError, ValueError):
            return False
        if not isinstance(data, dict):
            return False
        pid, start = data.get("pid"), data.get("process_start_time")
        if type(pid) is not int or pid <= 0 or not isinstance(start, str) or not start:
            return False
        return is_pid_alive(pid, start)

    def acquire(self) -> bool:
        """Take the lock; return True when a stale lock was recovered."""
        # An advanced-profile writer on the same workspace is exclusive too; its
        # token is read without creating a cycle directory here.
        try:
            prior = CycleRegistry(self.workspace, state_dir=self.state_dir)._read_current_token()
        except (OSError, ValueError):
            prior = None
        if (prior is not None and prior.status not in TERMINAL_TOKEN_STATUSES
                and is_pid_alive(prior.pid, prior.start_time)):
            raise CycleBusy(f"workspace lock busy for {self.folder_token}")
        own_start = process_start_time(os.getpid())
        if not own_start:
            # Without a verifiable start time another process could mistake this
            # live lock for stale; refuse instead of risking a second writer.
            raise CycleProtocolError("cannot establish process start time for the workspace lock")
        self.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = (json.dumps({
            "pid": os.getpid(),
            "process_start_time": own_start,
            "cycle": self.cycle_id,
            "created_at": utc_now_iso(),
        }, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        recovered = False
        for _ in range(8):
            try:
                raw, digest, _ = safe_open_read_bytes(
                    self.state_dir, self.path.name, max_bytes=self.MAX_LOCK_BYTES,
                )
            except ToolError as exc:
                if not isinstance(exc.__cause__, FileNotFoundError):
                    raise
                try:
                    receipt = atomic_write_bytes(
                        self.path, payload, workspace=self.state_dir, mode=0o600, expect_missing=True,
                    )
                except ConflictError:
                    continue  # another starter won the exclusive create
                self._digest = receipt.result_sha256
                return recovered
            if self._owner_alive(raw):
                raise CycleBusy(f"workspace lock busy for {self.folder_token}")
            try:
                removed = safe_unlink(self.state_dir, self.path.name, expected_sha256=digest)
            except ConflictError:
                continue  # lock changed while we were deciding it was stale
            if removed:
                recovered = True
        raise CycleBusy(f"workspace lock is contended for {self.folder_token}")

    def release(self) -> bool:
        """Remove only our own unchanged lock; safe to call repeatedly."""
        digest, self._digest = self._digest, None
        if digest is None:
            return False
        try:
            return safe_unlink(self.state_dir, self.path.name, expected_sha256=digest)
        except (ConflictError, ToolError, OSError):
            return False


class SimpleWriteJournal:
    """No-op write journal for the `simple` profile.

    The atomic writer still receives a transaction (compare-and-swap, durable
    publication and checkpoint callbacks), but no `writes.jsonl`/version blobs
    are stored: rewind and rollback are `advanced`-profile features.
    """

    def __init__(self) -> None:
        self._seq = 0

    @contextmanager
    def transaction(self, rel: str, before: bytes | None, before_mode: int | None,
                    after: bytes, after_mode: int, before_identity: Any, *, step: int,
                    checkpoint_cb=None):
        self._seq += 1
        seq = self._seq
        if checkpoint_cb:
            checkpoint_cb("before_write", seq)
        yield
        if checkpoint_cb:
            checkpoint_cb("after_write", seq)

    def resume_warnings(self) -> list[str]:
        return []

    def recover(self, workspace: Path) -> None:
        return None

    def collect_orphans(self) -> int:
        return 0


@dataclass(frozen=True)
class StepSnapshot:
    snapshot_id: str
    step: int
    created_at: float


class SimpleCycleHistory:
    """Per-step workspace snapshots for the `simple` cycle profile (`S133-13`).

    Unlike the `advanced` profile there is no cycle registry or event ledger
    dependency: every step stores a verified snapshot, and `undo`/`redo` move one
    step through that append-only list. Session state is a single JSON index
    written atomically. A dirty workspace is never overwritten silently.
    """

    INDEX_VERSION = 1

    def __init__(self, root: Path, workspace: Path) -> None:
        self.root = Path(os.path.abspath(root))
        self.workspace = Path(os.path.abspath(workspace))
        if self.root.is_symlink():
            raise CycleProtocolError("simple cycle history must not be a symlink")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self._entries: list[StepSnapshot] = []
        self._cursor = 0
        self._next_id = 1
        self._load()

    @property
    def entries(self) -> tuple[StepSnapshot, ...]:
        return tuple(self._entries)

    @property
    def cursor(self) -> int:
        return self._cursor

    @property
    def index_path(self) -> Path:
        return self.root / "index.json"

    def status(self) -> dict[str, Any]:
        return {
            "profile": "simple",
            "entries": len(self._entries),
            "cursor": self._cursor,
            "step": self._entries[self._cursor].step if self._entries else None,
            "can_undo": self._cursor > 0,
            "can_redo": self._cursor < len(self._entries) - 1,
        }

    def _load(self) -> None:
        if self.index_path.is_symlink():
            raise CycleProtocolError("simple cycle state must not be a symlink")
        if not self.index_path.is_file():
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CycleProtocolError("invalid simple cycle state") from exc
        if not isinstance(raw, dict) or raw.get("v") != self.INDEX_VERSION:
            raise CycleProtocolError("invalid simple cycle state")
        rows = raw.get("entries")
        if not isinstance(rows, list):
            raise CycleProtocolError("invalid simple cycle state")
        entries: list[StepSnapshot] = []
        for row in rows:
            if not isinstance(row, dict):
                raise CycleProtocolError("invalid simple cycle state")
            snapshot_id, step, created_at = row.get("id"), row.get("step"), row.get("created_at")
            if (not isinstance(snapshot_id, str) or not _cycle_id_component(snapshot_id)
                    or type(step) is not int or step < 0
                    or not isinstance(created_at, int | float)):
                raise CycleProtocolError("invalid simple cycle state")
            entries.append(StepSnapshot(snapshot_id, step, float(created_at)))
        cursor = raw.get("cursor", len(entries) - 1 if entries else 0)
        if type(cursor) is not int or not 0 <= cursor < max(1, len(entries)):
            raise CycleProtocolError("invalid simple cycle state")
        self._entries = entries
        self._cursor = cursor
        next_id = raw.get("next_id")
        if type(next_id) is not int or next_id < 1:
            next_id = len(entries) + 1
        self._next_id = max(next_id, len(entries) + 1)

    def _save(self) -> None:
        payload = json.dumps({
            "v": self.INDEX_VERSION,
            "cursor": self._cursor,
            "next_id": self._next_id,
            "entries": [
                {"id": entry.snapshot_id, "step": entry.step, "created_at": entry.created_at}
                for entry in self._entries
            ],
        }, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(self.index_path, payload, workspace=self.root, mode=0o600, create_parents=True)

    def capture(self, step: int) -> StepSnapshot | None:
        """Snapshot the workspace after `step`; returns `None` when that step is already stored.

        Raises on failure: callers decide whether a snapshot failure ends the run
        (the simple profile is best effort and must keep the step alive).
        """
        from harness.snapshot import create_snapshot

        if type(step) is not int or step < 0:
            raise ValueError("invalid step for a workspace snapshot")
        if self._entries and self._cursor == len(self._entries) - 1 and self._entries[-1].step == step:
            return None
        if self._cursor < len(self._entries) - 1:
            # A new step after undo branches the history; redo entries are no longer reachable.
            self._entries = self._entries[: self._cursor + 1]
        snapshot_id = f"snap-{self._next_id:06d}"
        entry_dir = self.root / "entries" / snapshot_id
        manifest = create_snapshot(self.workspace, entry_dir, snapshot_id,
                                   read_only=False, update_gitignore=False,
                                   exclude_paths=(self.root,))
        if manifest.cycle_id != snapshot_id:
            raise CycleProtocolError("simple snapshot ID mismatch")
        entry = StepSnapshot(snapshot_id, step, float(manifest.created_at))
        self._entries.append(entry)
        self._next_id += 1
        self._cursor = len(self._entries) - 1
        self._save()
        return entry

    def _manifest(self, entry: StepSnapshot):
        from harness.snapshot import load_snapshot_manifest

        return load_snapshot_manifest(self.root / "entries" / entry.snapshot_id, cycle_id=entry.snapshot_id)

    def _assert_clean(self, entry: StepSnapshot, *, action: str) -> None:
        from harness.snapshot import scan_workspace

        expected = {item.path: item.sha256 for item in self._manifest(entry).files}
        actual = scan_workspace(self.workspace, exclude_paths=(self.root,))
        if actual == expected:
            return
        changed = sorted(set(actual) ^ set(expected) | {
            path for path in set(actual) & set(expected) if actual[path] != expected[path]
        })
        conflict = UndoConflict if action == "undo" else RedoConflict
        raise conflict(
            f"{action}: рабочая папка изменилась после шага {entry.step}; "
            f"откат не выполнен (изменено: {', '.join(changed[:5])})"
        )

    def _restore(self, target_index: int, *, action: str) -> tuple[list[str], list[str]]:
        from harness.snapshot import restore_snapshot

        if not 0 <= target_index < len(self._entries):
            raise IndexError("simple snapshot index out of range")
        current = self._entries[self._cursor]
        target = self._entries[target_index]
        self._assert_clean(current, action=action)
        current_manifest = self._manifest(current)
        target_manifest = self._manifest(target)
        return restore_snapshot(
            self.workspace, self.root / "entries" / target.snapshot_id, target_manifest, current_manifest,
        )

    def undo(self) -> tuple[list[str], list[str]]:
        if self._cursor <= 0:
            raise UndoUnavailable("undo_unavailable: нет предыдущего шага для отката")
        restored, deleted = self._restore(self._cursor - 1, action="undo")
        self._cursor -= 1
        self._save()
        return restored, deleted

    def redo(self) -> tuple[list[str], list[str]]:
        if self._cursor >= len(self._entries) - 1:
            raise RedoUnavailable("redo_unavailable: нет следующего шага для повтора")
        restored, deleted = self._restore(self._cursor + 1, action="redo")
        self._cursor += 1
        self._save()
        return restored, deleted
