"""Advisory file claims and active-step records for multi-tab UI and workers.

Claims are *soft*: a conflicting claim yields a warning, never a hard failure.
Active steps back the hard git guard (see ``git_guard``). State lives in
0600 JSON files under a 0700 state directory, written atomically. All
durations are seconds; the clock is injectable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .proc_identity import current_process_identity, is_same_process_alive

DEFAULT_CLAIM_TIMEOUT_S = 300.0
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")


def _norm(path: str | Path) -> str:
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def _check_id(name: str, value: str) -> str:
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise ValueError(f"invalid {name}")
    return value


def _check_timeout(timeout_s: float) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not timeout_s > 0:
        raise ValueError("timeout_s must be a positive number of seconds")
    return float(timeout_s)


@dataclass(frozen=True, slots=True)
class Claim:
    path: str
    worker_id: str
    tab_id: str
    pid: int
    owner_started_at: int | None
    claimed_at: float
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "worker_id": self.worker_id,
            "tab_id": self.tab_id,
            "pid": self.pid,
            "owner_started_at": self.owner_started_at,
            "claimed_at": self.claimed_at,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True, slots=True)
class ActiveStep:
    worker_id: str
    tab_id: str
    directory: str
    pid: int
    owner_started_at: int | None
    started_at: float
    expires_at: float


@dataclass(frozen=True, slots=True)
class ClaimResult:
    granted: bool
    conflict: Claim | None = None
    warning: str | None = None


class FileClaimStore:
    """Directory-backed advisory claim + active-step store."""

    def __init__(
        self,
        state_dir: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        pid_alive: Callable[[int | None, int | None], bool] | None = None,
    ) -> None:
        self._root = Path(state_dir)
        self._clock = clock
        self._alive = pid_alive or (lambda pid, started: is_same_process_alive(pid, started))
        self._claims = self._root / "claims"
        self._steps = self._root / "steps"
        for d in (self._root, self._claims, self._steps):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(d, 0o700)

    # -- persistence -------------------------------------------------------
    def _write(self, target: Path, payload: dict[str, Any]) -> None:
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp, flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, json.dumps(payload, sort_keys=True).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)

    def _read(self, target: Path) -> dict[str, Any] | None:
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _claim_file(self, path: str) -> Path:
        return self._claims / (hashlib.sha256(path.encode("utf-8")).hexdigest() + ".json")

    def _step_file(self, worker_id: str) -> Path:
        return self._steps / f"{worker_id}.json"

    def _load_claim(self, f: Path) -> Claim | None:
        d = self._read(f)
        if d is None:
            return None
        try:
            c = Claim(
                path=str(d["path"]),
                worker_id=str(d["worker_id"]),
                tab_id=str(d["tab_id"]),
                pid=int(d["pid"]),
                owner_started_at=d.get("owner_started_at"),
                claimed_at=float(d["claimed_at"]),
                expires_at=float(d["expires_at"]),
            )
        except (KeyError, TypeError, ValueError):
            return None
        if c.expires_at <= self._clock() or not self._alive(c.pid, c.owner_started_at):
            self._unlink(f)
            return None
        return c

    @staticmethod
    def _unlink(f: Path) -> None:
        try:
            f.unlink()
        except OSError:
            pass

    # -- claims ------------------------------------------------------------
    def claim(
        self,
        path: str | Path,
        worker_id: str,
        tab_id: str,
        *,
        timeout_s: float = DEFAULT_CLAIM_TIMEOUT_S,
        force: bool = False,
    ) -> ClaimResult:
        """Claim ``path``. A live claim by another worker in another tab warns."""
        _check_id("worker_id", worker_id)
        _check_id("tab_id", tab_id)
        timeout_s = _check_timeout(timeout_s)
        p = _norm(path)
        f = self._claim_file(p)
        existing = self._load_claim(f)
        conflict = existing if existing and existing.worker_id != worker_id and existing.tab_id != tab_id else None
        if conflict and not force:
            return ClaimResult(
                False,
                conflict,
                f"{p} is claimed by worker {conflict.worker_id} in tab {conflict.tab_id}",
            )
        now = self._clock()
        ident = current_process_identity()
        claim = Claim(p, worker_id, tab_id, ident.pid, ident.owner_started_at, now, now + timeout_s)
        self._write(f, claim.to_dict())
        return ClaimResult(True, conflict, None)

    def check(self, path: str | Path, worker_id: str, tab_id: str) -> Claim | None:
        """Return a conflicting live claim for ``path`` (soft warning), if any."""
        c = self._load_claim(self._claim_file(_norm(path)))
        if c and c.worker_id != worker_id and c.tab_id != tab_id:
            return c
        return None

    def release(self, path: str | Path, worker_id: str) -> bool:
        f = self._claim_file(_norm(path))
        c = self._load_claim(f)
        if c is None or c.worker_id != worker_id:
            return False
        self._unlink(f)
        return True

    def release_worker(self, worker_id: str) -> int:
        """Auto-release everything a worker holds (call on completion)."""
        n = 0
        for f in list(self._claims.glob("*.json")):
            c = self._load_claim(f)
            if c and c.worker_id == worker_id:
                self._unlink(f)
                n += 1
        return n

    def list_claims(self) -> list[Claim]:
        out = [c for f in self._claims.glob("*.json") if (c := self._load_claim(f))]
        return sorted(out, key=lambda c: (c.path, c.worker_id))

    # -- active steps ------------------------------------------------------
    def begin_step(
        self,
        worker_id: str,
        tab_id: str,
        directory: str | Path,
        *,
        timeout_s: float = DEFAULT_CLAIM_TIMEOUT_S,
    ) -> ActiveStep:
        _check_id("worker_id", worker_id)
        _check_id("tab_id", tab_id)
        timeout_s = _check_timeout(timeout_s)
        now = self._clock()
        ident = current_process_identity()
        step = ActiveStep(worker_id, tab_id, _norm(directory), ident.pid, ident.owner_started_at, now, now + timeout_s)
        self._write(
            self._step_file(worker_id),
            {
                "worker_id": step.worker_id,
                "tab_id": step.tab_id,
                "directory": step.directory,
                "pid": step.pid,
                "owner_started_at": step.owner_started_at,
                "started_at": step.started_at,
                "expires_at": step.expires_at,
            },
        )
        return step

    def end_step(self, worker_id: str) -> None:
        _check_id("worker_id", worker_id)
        self._unlink(self._step_file(worker_id))
        self.release_worker(worker_id)

    def active_steps(self) -> list[ActiveStep]:
        out: list[ActiveStep] = []
        for f in list(self._steps.glob("*.json")):
            d = self._read(f)
            try:
                s = ActiveStep(
                    str(d["worker_id"]), str(d["tab_id"]), str(d["directory"]), int(d["pid"]),  # type: ignore[index]
                    d.get("owner_started_at"), float(d["started_at"]), float(d["expires_at"]),  # type: ignore[union-attr,index]
                )
            except (KeyError, TypeError, ValueError):
                self._unlink(f)
                continue
            if s.expires_at <= self._clock() or not self._alive(s.pid, s.owner_started_at):
                self._unlink(f)
                continue
            out.append(s)
        return sorted(out, key=lambda s: s.worker_id)

    def other_steps_in(self, directory: str | Path, worker_id: str) -> list[ActiveStep]:
        d = _norm(directory)
        return [s for s in self.active_steps() if s.worker_id != worker_id and s.directory == d]
