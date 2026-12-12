"""Consistent execution base for the harness swarm (05-ПЛАН-ДОДЕЛКИ, этап 0 / G0).

One identifiable base is shared by every agent. The descriptor binds together:

* ``base_sha`` — the git revision the snapshot was taken from;
* a canonical manifest-v1 of files (path, size, sha256, mode) — the single
  implementation lives in :mod:`harness.workspace_manifest`;
* an explicit, sorted list of deletions (plain checkout/worktree loses them);
* a digest of the pinned dependency files, so installation is reproducible.

All canonical bytes use UTF-8, ``ensure_ascii=False``, ``sort_keys=True`` and
``separators=(",", ":")``; ``base_id`` is the lower-case SHA-256 of the
descriptor payload. Ordering of inputs never changes the id.

Comparison with the *factual* server base is explicit: only a successful
``fetch_server_base`` from the live endpoint is fresh. A cached ``origin/main``
ref is modelled with ``server_source="cached_origin"`` and is never fresh.

Isolation helpers only *plan* git operations (no commits, merges, checkouts or
deletions are performed) and derive deterministic branch/directory names.
The ownership journal is append-only, idempotent and conflict-aware.

The module is pure standard library plus the in-repo manifest implementation;
it imports neither the backend nor the network stack at import time.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.execution import run_bounded
from harness.sync_transport import compute_manifest_entries
from harness.workspace_manifest import (
    ManifestEntry,
    ManifestError,
    manifest_digest,
    validate_path,
)

BASE_FORMAT = "execution-base-v1"
BASE_SCHEMA_VERSION = 1
OWNERSHIP_FORMAT = "ownership-journal-v1"
LIVE_SOURCE = "live_server"
CACHED_SOURCE = "cached_origin"
LOCAL_SOURCE = "local_head"

_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_EXCLUDE_DIRS = frozenset({".git", ".hg", ".svn", ".venv", "venv", "__pycache__", "node_modules", ".mypy_cache", ".ruff_cache", ".pytest_cache"})
_EXCLUDE_GLOBS = ("*.pyc", "*.pyo", "*.swp", "*~")
_STATUS_KIND = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "copied", "T": "type_changed"}
_REF_FORBIDDEN = ("..", "@{", "//", "\\", " ", "\x00", "\n", "\t")

Runner = Callable[..., subprocess.CompletedProcess[str]]
Opener = Callable[[str, float], Any]


class BaseError(ValueError):
    """Fail-closed rejection: short code, never echoes untrusted input."""


class OwnershipConflict(BaseError):
    """Another task/agent still owns one of the requested paths."""


def canonical_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_text(value: bytes | str) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def validate_sha(value: object, code: str = "base_sha") -> str:
    if not isinstance(value, str) or _SHA_RE.fullmatch(value) is None:
        raise BaseError(code)
    return value


def validate_digest(value: object, code: str = "digest") -> str:
    if not isinstance(value, str) or _DIGEST_RE.fullmatch(value) is None:
        raise BaseError(code)
    return value


def _safe_path(value: object) -> str:
    """Reuse the canonical path validator but keep this module's fail-closed error type."""
    try:
        return validate_path(value)
    except ManifestError as exc:
        raise BaseError(f"invalid_path:{exc}") from exc


@dataclass(frozen=True)
class Deletion:
    """A path that must be removed when the base is materialised elsewhere."""

    path: str
    reason: str = ""

    def __post_init__(self) -> None:
        _safe_path(self.path)
        if not isinstance(self.reason, str):
            raise BaseError("deletion_reason")

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason}


@dataclass(frozen=True)
class DependencyLock:
    """Pinned dependency set; the digest is the reproducibility token."""

    pins: tuple[tuple[str, str], ...]
    sources: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name, version in self.pins:
            if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                raise BaseError("dependency_pin")
        for source in self.sources:
            _safe_path(source)
        object.__setattr__(self, "pins", tuple(sorted(set(self.pins))))
        object.__setattr__(self, "sources", tuple(sorted(set(self.sources))))

    @property
    def digest(self) -> str:
        return sha256_text(canonical_bytes({"pins": [list(pin) for pin in self.pins], "sources": list(self.sources)}))

    def as_dict(self) -> dict[str, Any]:
        return {"pins": [list(pin) for pin in self.pins], "sources": list(self.sources), "digest": self.digest}


_PIN_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)\s*==\s*([^\s;#]+)")


def parse_dependency_files(root: Path, paths: Sequence[str]) -> DependencyLock:
    """Parse ``name==version`` pins from requirement-style files, sorted and deduplicated."""
    pins: set[tuple[str, str]] = set()
    sources: list[str] = []
    for rel in sorted(set(paths)):
        _safe_path(rel)
        target = Path(root) / rel
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise BaseError("dependency_file_unreadable") from exc
        sources.append(rel)
        for line in text.splitlines():
            match = _PIN_LINE.match(line)
            if match is not None:
                pins.add((match.group(1), match.group(2)))
    return DependencyLock(tuple(sorted(pins)), tuple(sorted(sources)))


def verify_environment(installed: Mapping[str, str], lock: DependencyLock) -> tuple[str, ...]:
    """Return sorted mismatch codes; empty when the environment reproduces the lock."""
    expected = dict(lock.pins)
    issues: list[str] = []
    for name in sorted(expected):
        actual = installed.get(name)
        if actual is None:
            issues.append(f"missing:{name}")
        elif actual != expected[name]:
            issues.append(f"mismatch:{name}")
    return tuple(issues)


def clean_environment_issues(env: Mapping[str, str]) -> tuple[str, ...]:
    """Diagnose ambient leakage that would make an install non-reproducible."""
    issues: list[str] = []
    if not env.get("VIRTUAL_ENV"):
        issues.append("no_virtualenv")
    if env.get("PYTHONNOUSERSITE") != "1":
        issues.append("user_site_enabled")
    pythonpath = env.get("PYTHONPATH", "")
    if pythonpath and any(part in {"", ".", ".."} for part in pythonpath.split(os.pathsep)):
        issues.append("unpinned_pythonpath")
    return tuple(issues)


def plan_install(lock: DependencyLock, python: str = "python", *, index_url: str = "") -> tuple[str, ...]:
    """Deterministic argv for a frozen install; never executed here."""
    command = [python, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"]
    if index_url:
        command.extend(["--index-url", index_url])
    command.extend(f"{name}=={version}" for name, version in lock.pins)
    return tuple(command)


def _excluded(rel: str, exclude: Sequence[str]) -> bool:
    parts = rel.split("/")
    for pattern in exclude:
        normalised = pattern.rstrip("/")
        if normalised in parts[:-1]:
            return True
        if fnmatch.fnmatch(parts[-1], normalised) or fnmatch.fnmatch(rel, pattern):
            return True
    return False


def collect_files(
    root: Path,
    include: Sequence[str] = (".",),
    exclude: Sequence[str] = tuple(_EXCLUDE_DIRS) + _EXCLUDE_GLOBS,
) -> tuple[str, ...]:
    """Deterministic relative POSIX paths; symlinks and unsafe names are rejected."""
    base = Path(root)
    found: set[str] = set()
    for item in sorted(set(include or ("."))):
        target = base / item
        if target.is_symlink():
            raise BaseError("symlink_in_source")
        if target.is_file():
            candidates = [target]
        elif target.is_dir():
            candidates = sorted(target.rglob("*"))
        else:
            raise BaseError("missing_source")
        for path in candidates:
            if path.is_symlink():
                raise BaseError("symlink_in_source")
            if not path.is_file():
                continue
            rel = path.relative_to(base).as_posix()
            if _excluded(rel, exclude):
                continue
            _safe_path(rel)
            found.add(rel)
    return tuple(sorted(found))


def _git_runner(root: Path, *args: str, timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    # S136-06: команда идёт в новой сессии; по таймауту SIGKILL получает вся группа процессов
    # (``start_new_session=True`` + ``killpg``), а не только процесс-лидер.
    return run_bounded(["git", "-C", str(root), *args], timeout=timeout)


def changes_from_git(root: Path, base_sha: str, runner: Runner = _git_runner) -> dict[str, tuple[str, ...]]:
    """Actual changes relative to ``base_sha`` (additions, modifications, deletions included)."""
    validate_sha(base_sha)
    result = runner(str(root), "diff", "--name-status", base_sha, "--")
    if result.returncode != 0:
        raise BaseError("git_diff_failed")
    grouped: dict[str, list[str]] = {name: [] for name in ("added", "modified", "deleted", "renamed", "copied", "type_changed")}
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) < 2:
            raise BaseError("git_diff_format")
        kind = _STATUS_KIND.get(fields[0][0])
        if kind is None:
            raise BaseError("git_diff_status")
        grouped[kind].append(fields[-1])
    return {key: tuple(sorted(value)) for key, value in grouped.items()}


def deletions_from_git(root: Path, base_sha: str, runner: Runner = _git_runner) -> tuple[Deletion, ...]:
    """Deletions relative to the base revision — the part a plain checkout loses."""
    deleted = changes_from_git(root, base_sha, runner)["deleted"]
    return tuple(Deletion(path, "deleted_since_base") for path in deleted)


@dataclass(frozen=True)
class BaseDescriptor:
    """One identifiable execution base shared by all agents."""

    base_sha: str
    files: tuple[ManifestEntry, ...]
    deletions: tuple[Deletion, ...] = ()
    dependencies: DependencyLock | None = None
    server_base_sha: str = ""
    server_source: str = ""

    def __post_init__(self) -> None:
        validate_sha(self.base_sha)
        object.__setattr__(self, "files", tuple(sorted(self.files, key=lambda entry: entry.path)))
        object.__setattr__(self, "deletions", tuple(sorted(self.deletions, key=lambda item: item.path)))
        seen: set[str] = set()
        for entry in self.files:
            if entry.path in seen:
                raise BaseError("duplicate_manifest_path")
            seen.add(entry.path)
        for deletion in self.deletions:
            if deletion.path in seen:
                raise BaseError("file_deletion_conflict")
        if self.server_source and self.server_source not in {LIVE_SOURCE, CACHED_SOURCE, LOCAL_SOURCE}:
            raise BaseError("source_kind")
        if self.server_base_sha:
            validate_sha(self.server_base_sha, "server_base_sha")

    @property
    def manifest_sha256(self) -> str:
        return manifest_digest(self.files)

    @property
    def deletions_sha256(self) -> str:
        return sha256_text(canonical_bytes([item.as_dict() for item in self.deletions]))

    @property
    def dependencies_sha256(self) -> str:
        return self.dependencies.digest if self.dependencies is not None else sha256_text(canonical_bytes([]))

    @property
    def file_paths(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.files)

    def payload(self) -> dict[str, Any]:
        return {
            "schema": BASE_SCHEMA_VERSION,
            "base_sha": self.base_sha,
            "manifest_sha256": self.manifest_sha256,
            "manifest": [entry.as_dict() for entry in self.files],
            "deletions_sha256": self.deletions_sha256,
            "deletions": [item.as_dict() for item in self.deletions],
            "dependencies": self.dependencies.as_dict() if self.dependencies is not None else None,
            "dependencies_sha256": self.dependencies_sha256,
        }

    @property
    def base_id(self) -> str:
        return sha256_text(canonical_bytes(self.payload()))

    @property
    def is_fresh(self) -> bool:
        return self.server_source == LIVE_SOURCE

    def to_dict(self) -> dict[str, Any]:
        data = self.payload()
        data["base_id"] = self.base_id
        data["server_base_sha"] = self.server_base_sha
        data["server_source"] = self.server_source
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BaseDescriptor:
        try:
            entries = tuple(
                ManifestEntry(
                    str(item["path"]), int(item["size"]), str(item["sha256"]), int(item["mode"])
                )
                for item in data["manifest"]
            )
            deletions = tuple(Deletion(str(item["path"]), str(item.get("reason", ""))) for item in data["deletions"])
            dep_data = data.get("dependencies")
            dependencies = None
            if dep_data is not None:
                dependencies = DependencyLock(
                    tuple((str(name), str(version)) for name, version in dep_data["pins"]),
                    tuple(str(source) for source in dep_data.get("sources", ())),
                )
            descriptor = cls(
                base_sha=str(data["base_sha"]),
                files=entries,
                deletions=deletions,
                dependencies=dependencies,
                server_base_sha=str(data.get("server_base_sha", "")),
                server_source=str(data.get("server_source", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BaseError("descriptor_shape") from exc
        expected_id = data.get("base_id")
        if expected_id is not None and expected_id != descriptor.base_id:
            raise BaseError("descriptor_id_mismatch")
        if data.get("manifest_sha256") not in (None, descriptor.manifest_sha256):
            raise BaseError("descriptor_manifest_mismatch")
        if data.get("deletions_sha256") not in (None, descriptor.deletions_sha256):
            raise BaseError("descriptor_deletions_mismatch")
        if data.get("dependencies_sha256") not in (None, descriptor.dependencies_sha256):
            raise BaseError("descriptor_dependencies_mismatch")
        return descriptor


def build_base(
    root: Path,
    base_sha: str,
    *,
    include: Sequence[str] = ("backend", "harness", "dontdo", "migrations"),
    exclude: Sequence[str] = tuple(_EXCLUDE_DIRS) + _EXCLUDE_GLOBS,
    deletions: Sequence[Deletion] | None = None,
    dependency_files: Sequence[str] = (),
    runner: Runner = _git_runner,
) -> BaseDescriptor:
    """Build the single base from a worktree, including deletions since ``base_sha``."""
    root = Path(root)
    validate_sha(base_sha)
    files = collect_files(root, include, exclude)
    entries = compute_manifest_entries(root, files)
    removed = tuple(deletions) if deletions is not None else deletions_from_git(root, base_sha, runner)
    lock = parse_dependency_files(root, dependency_files) if dependency_files else None
    return BaseDescriptor(base_sha, entries, removed, lock)


def cached_origin_base(data: Mapping[str, Any]) -> BaseDescriptor:
    """Build a descriptor explicitly marked as a stale cache (never a fresh server base)."""
    descriptor = BaseDescriptor.from_dict(data)
    return BaseDescriptor(
        base_sha=descriptor.base_sha,
        files=descriptor.files,
        deletions=descriptor.deletions,
        dependencies=descriptor.dependencies,
        server_base_sha=descriptor.server_base_sha,
        server_source=CACHED_SOURCE,
    )


def fetch_server_base(
    url: str,
    *,
    timeout: float = 5.0,
    attempts: int = 3,
    opener: Opener | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> BaseDescriptor:
    """Fetch and validate the factual base from the live server with bounded retry.

    Only a successful response is labelled fresh; a cached ref is never used here.
    """
    if attempts < 1 or timeout <= 0:
        raise BaseError("retry_parameters")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        raise BaseError("base_url")
    open_with = opener or urllib.request.urlopen
    last: BaseError | None = None
    for attempt in range(attempts):
        try:
            with open_with(url, timeout) as response:
                raw = response.read()
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, Mapping):
                raise BaseError("server_base_shape")
            return BaseDescriptor.from_dict(dict(data))
        except (urllib.error.URLError, TimeoutError, OSError):
            last = BaseError("server_unreachable")
        except (ValueError, UnicodeError):
            last = BaseError("server_base_invalid")
        if attempt + 1 < attempts:
            sleep(min(0.5 * (2**attempt), 2.0))
    raise BaseError("server_unreachable") from last


@dataclass(frozen=True)
class BaseComparison:
    local_id: str
    remote_id: str
    fresh: bool
    matches: bool
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "local_id": self.local_id,
            "remote_id": self.remote_id,
            "fresh": self.fresh,
            "matches": self.matches,
            "reasons": list(self.reasons),
        }


def compare_with_server(local: BaseDescriptor, server: BaseDescriptor) -> BaseComparison:
    """Compare bases; cached/unknown sources are reported as not fresh."""
    reasons: list[str] = []
    fresh = server.server_source == LIVE_SOURCE
    if server.server_base_sha and server.server_base_sha != local.base_sha:
        reasons.append("base_sha_mismatch")
    if server.manifest_sha256 != local.manifest_sha256:
        reasons.append("manifest_mismatch")
    if server.deletions_sha256 != local.deletions_sha256:
        reasons.append("deletions_mismatch")
    if server.dependencies_sha256 != local.dependencies_sha256:
        reasons.append("dependencies_mismatch")
    matches = not reasons
    if not fresh:
        reasons.insert(0, "cached_origin_not_fresh" if server.server_source == CACHED_SOURCE else "source_not_live")
    return BaseComparison(
        local_id=local.base_id,
        remote_id=server.base_id,
        fresh=fresh,
        matches=matches,
        reasons=tuple(reasons),
    )


def _safe_part(value: str, code: str) -> str:
    if not isinstance(value, str) or _SAFE_PART_RE.fullmatch(value) is None:
        raise BaseError(code)
    return value


@dataclass(frozen=True)
class WorktreePlan:
    branch: str
    directory: str
    commands: tuple[tuple[str, ...], ...]

    def as_dict(self) -> dict[str, Any]:
        return {"branch": self.branch, "directory": self.directory, "commands": [list(c) for c in self.commands]}


def plan_worktree(
    base: BaseDescriptor,
    agent_id: str,
    task_id: str,
    worktrees_root: Path,
    *,
    exists: bool = False,
) -> WorktreePlan:
    """Plan an isolated worktree/branch. Only argv arrays are returned, never executed."""
    agent = _safe_part(agent_id, "agent_id")
    task = _safe_part(task_id, "task_id")
    short = base.base_id[:12]
    branch = f"autopilot/{agent}-{task}-{short}"
    directory = f"{agent}-{task}-{short}"
    if exists:
        return WorktreePlan(branch, directory, ())
    command = ("git", "worktree", "add", "-b", branch, str(Path(worktrees_root) / directory), base.base_sha)
    return WorktreePlan(branch, directory, (command,))


def plan_zone_worktree(
    base: BaseDescriptor,
    run_id: str,
    zone_id: str,
    worktrees_root: Path,
    *,
    branch: str | None = None,
    directory: str | None = None,
) -> WorktreePlan:
    """F-01 4.3.6: plan one zone worktree ``zones/<run_id>/<zone_id>``; argv only, never executed.

    The directory is flat under ``worktrees_root`` (the run owns that root); the branch keeps
    the run and zone id. ``branch``/``directory`` are only for a pre-existing plan.
    """
    run = _safe_part(run_id, "run_id")
    zone = _safe_part(zone_id, "zone_id")
    ref = branch if branch is not None else f"zones/{run}/{zone}"
    if not isinstance(ref, str) or any(part in ref for part in _REF_FORBIDDEN) or ref.endswith("/"):
        raise BaseError("branch")
    name = directory if directory is not None else zone
    if not isinstance(name, str) or name in {".", ".."} or "/" in name or "\\" in name:
        raise BaseError("directory")
    command = ("git", "worktree", "add", "-b", ref, str(Path(worktrees_root) / name), base.base_sha)
    return WorktreePlan(ref, name, (command,))


def assert_within(path: Path, root: Path) -> Path:
    """Guard isolation: a path must stay under the agent's own worktree."""
    target = (root / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    anchor = Path(root).resolve()
    if target != anchor and anchor not in target.parents:
        raise BaseError("path_outside_worktree")
    return target


@dataclass(frozen=True)
class OwnershipEvent:
    event: str
    task_id: str
    agent_id: str
    base_id: str
    paths: tuple[str, ...]
    ts: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": OWNERSHIP_FORMAT,
            "event": self.event,
            "task_id": self.task_id,
            "agent_id": self.agent_id,
            "base_id": self.base_id,
            "paths": list(self.paths),
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OwnershipEvent:
        if data.get("format") != OWNERSHIP_FORMAT or data.get("event") not in {"claim", "release"}:
            raise BaseError("journal_event")
        return cls(
            event=str(data["event"]),
            task_id=_safe_part(str(data["task_id"]), "task_id"),
            agent_id=_safe_part(str(data["agent_id"]), "agent_id"),
            base_id=validate_digest(data["base_id"], "base_id"),
            paths=tuple(_safe_path(str(path)) for path in data["paths"]),
            ts=float(data["ts"]),
        )


class OwnershipJournal:
    """Append-only, idempotent, conflict-aware file ownership log (JSONL)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _read(self) -> list[OwnershipEvent]:
        if not self.path.exists():
            return []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise BaseError("journal_unreadable") from exc
        events: list[OwnershipEvent] = []
        for line in lines:
            if not line.strip():
                continue
            try:
                events.append(OwnershipEvent.from_dict(json.loads(line)))
            except (ValueError, TypeError, KeyError) as exc:
                raise BaseError("journal_corrupt") from exc
        return events

    def _append(self, event: OwnershipEvent) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

    def owners(self) -> dict[str, tuple[str, str]]:
        active: dict[str, tuple[str, str]] = {}
        for event in self._read():
            for path in event.paths:
                if event.event == "claim":
                    active[path] = (event.task_id, event.agent_id)
                else:
                    active.pop(path, None)
        return dict(sorted(active.items()))

    def claim(
        self,
        base: BaseDescriptor,
        agent_id: str,
        task_id: str,
        paths: Sequence[str],
        *,
        now: float | None = None,
    ) -> bool:
        """Return True when a new event was appended, False for an idempotent repeat."""
        clean = tuple(sorted({_safe_path(str(path)) for path in paths}))
        if not clean:
            raise BaseError("claim_empty")
        _safe_part(agent_id, "agent_id")
        _safe_part(task_id, "task_id")
        events = self._read()
        for event in events:
            if (event.event, event.task_id, event.agent_id, event.base_id, event.paths) == (
                "claim", task_id, agent_id, base.base_id, clean
            ):
                return False
        active = self.owners()
        for path in clean:
            owner = active.get(path)
            if owner is not None and owner != (task_id, agent_id):
                raise OwnershipConflict("path_owned")
        self._append(OwnershipEvent("claim", task_id, agent_id, base.base_id, clean, float(now if now is not None else time.time())))
        return True

    def release(self, base: BaseDescriptor, agent_id: str, task_id: str, paths: Sequence[str], *, now: float | None = None) -> bool:
        clean = tuple(sorted({_safe_path(str(path)) for path in paths}))
        if not clean:
            raise BaseError("release_empty")
        _safe_part(agent_id, "agent_id")
        _safe_part(task_id, "task_id")
        for event in self._read():
            if (event.event, event.task_id, event.agent_id, event.base_id, event.paths) == (
                "release", task_id, agent_id, base.base_id, clean
            ):
                return False
        self._append(OwnershipEvent("release", task_id, agent_id, base.base_id, clean, float(now if now is not None else time.time())))
        return True
