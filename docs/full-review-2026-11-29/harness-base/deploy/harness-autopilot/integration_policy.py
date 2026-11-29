"""Интеграционная политика: два пакета в одном модуле.

Часть 1 (RS-RECEIPTS): gate-артефакты пишутся вне git в
``<receipts_root>/<package>/<sha>/`` с manifest и sha256, path/sha уходят в
state/result, retention 30 дней и архивация легасных .distgate-*.

Часть 2 (RS-MERGE-QUEUE): последовательная очередь слияний с preflight через
`git merge-tree`, RepairJob по точному списку файлов и github_merge_group() на
временных ветках. Обе части сохранены при слиянии LIVE в ветку RS-RECEIPTS.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# === RS-RECEIPTS: receipts policy (gate artifacts outside git) ===

DEFAULT_RECEIPTS_ROOT = Path("/srv/harness-work/receipts")
# Публичный alias, используемый пропатченным контроллером.
RECEIPTS_ROOT = DEFAULT_RECEIPTS_ROOT
LEGACY_DIRS = (".distgate-artifacts", ".distgate-verify")
RETENTION_DAYS = 30
SCHEMA = "swarmdeck.receipt/v1"
MANIFEST = "manifest.json"
ARCHIVE_MANIFEST = "MANIFEST.json"
_SAFE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ReceiptError(RuntimeError):
    """Некорректный receipt, конфликт или нарушение контракта путей."""


def _name(value: str, what: str) -> str:
    if not isinstance(value, str) or not _SAFE.fullmatch(value) or value in (".", ".."):
        raise ReceiptError(f"unsafe {what}: {value!r}")
    return value


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def receipt_path(root: Path | str, package: str, sha: str) -> Path:
    """Единственный путь receipt'а. Package/sha проверяются на обход каталогов."""
    return Path(root) / _name(package, "package") / _name(sha, "sha")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write(path, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())


@contextmanager
def _lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _lock_for(root: Path, package: str, sha: str) -> Path:
    return root / ".locks" / f"{_name(package, 'package')}--{_name(sha, 'sha')}.lock"


def _as_bytes(value: bytes | str | Path) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    if isinstance(value, Path):
        return value.read_bytes()
    raise ReceiptError(f"unsupported artifact payload: {type(value).__name__}")


def write_receipt(
    root: Path | str,
    package: str,
    sha: str,
    artifacts: Mapping[str, bytes | str | Path],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Записать артефакты гейта в receipt вне репозитория; вернуть manifest.

    Повтор вызова с тем же (package, sha) идемпотентен: файлы перезаписываются
    целиком через temp+os.replace, читатель никогда не видит частичную запись.
    """
    root = Path(root)
    target = receipt_path(root, package, sha)
    stamp = time.time() if now is None else float(now)
    with _lock(_lock_for(root, package, sha)):
        target.mkdir(parents=True, exist_ok=True)
        files: dict[str, dict[str, Any]] = {}
        for rel, payload in sorted(artifacts.items()):
            rel_name = "/".join(_name(part, "artifact path") for part in rel.strip("/").split("/"))
            if rel_name in (MANIFEST, ARCHIVE_MANIFEST):
                raise ReceiptError(f"reserved artifact name: {rel_name}")
            data = _as_bytes(payload)
            _atomic_write(target / rel_name, data)
            files[rel_name] = {"sha256": sha256_bytes(data), "size": len(data)}
        manifest: dict[str, Any] = {
            "schema": SCHEMA,
            "package": package,
            "sha": sha,
            "path": str(target),
            "created_at": stamp,
            "files": files,
            "file_count": len(files),
            "total_bytes": sum(item["size"] for item in files.values()),
        }
        manifest["sha256"] = sha256_bytes(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode()
        )
        _atomic_json(target / MANIFEST, manifest)
        return read_receipt(root, package, sha)


def read_receipt(root: Path | str, package: str, sha: str, *, verify: bool = True) -> dict[str, Any]:
    """Прочитать receipt и при ``verify`` сверить все хэши и размеры."""
    target = receipt_path(root, package, sha)
    manifest_file = target / MANIFEST
    if not manifest_file.is_file():
        raise ReceiptError(f"missing receipt manifest: {manifest_file}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    if manifest.get("schema") != SCHEMA:
        raise ReceiptError(f"unsupported receipt schema: {manifest.get('schema')!r}")
    if manifest.get("package") != package or manifest.get("sha") != sha or manifest.get("path") != str(target):
        raise ReceiptError("receipt identity mismatch")
    if verify:
        for rel, meta in sorted(manifest.get("files", {}).items()):
            artifact = target / rel
            if not artifact.is_file():
                raise ReceiptError(f"missing receipt artifact: {artifact}")
            if sha256_file(artifact) != meta["sha256"] or artifact.stat().st_size != meta["size"]:
                raise ReceiptError(f"hash/size mismatch: {artifact}")
    return manifest


def receipt_ref(root: Path | str, package: str, sha: str) -> dict[str, str]:
    """Ссылка, которую контроллер кладёт в state/result."""
    return {
        "receipt_path": str(receipt_path(root, package, sha)),
        "receipt_manifest": str(receipt_path(root, package, sha) / MANIFEST),
        "package": package,
        "sha": sha,
    }


def record_result(
    root: Path | str,
    package: str,
    sha: str,
    result: dict[str, Any] | None = None,
    *,
    state_path: Path | str | None = None,
) -> dict[str, Any]:
    """Записать receipt path и sha в result и (опционально) в durable state JSON."""
    ref = receipt_ref(root, package, sha)
    if result is not None:
        result.update(ref)
    if state_path is not None:
        state_file = Path(state_path)
        with _lock(state_file.with_name(state_file.name + ".lock")):
            state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.is_file() else {}
            receipts = state.setdefault("receipts", {})
            receipts[package] = {**ref, "updated_at": time.time()}
            _atomic_json(state_file, state)
    return ref


def _legacy_paths(repo_root: Path) -> Iterator[Path]:
    for dirname in LEGACY_DIRS:
        base = repo_root / dirname
        if base.is_dir():
            for path in sorted(base.rglob("*")):
                if path.is_symlink() or (path.is_file() and not path.is_symlink()):
                    yield path


def gate(
    root: Path | str,
    repo_root: Path | str,
    package: str,
    sha: str,
    artifacts: Mapping[str, bytes | str | Path],
    *,
    result: dict[str, Any] | None = None,
    state_path: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Один прогон гейта: артефакты уходят в receipt, репозиторий не трогается.

    Гарантия: проверяется, что каталоги ``.distgate-*`` в репозитории
    не появились/не изменились за время прогона; при нарушении — ReceiptError.
    """
    repo = Path(repo_root)
    before = {str(p.relative_to(repo)): (p.lstat().st_size, p.lstat().st_mtime_ns) for p in _legacy_paths(repo)}
    write_receipt(root, package, sha, artifacts, now=now)
    after = {str(p.relative_to(repo)): (p.lstat().st_size, p.lstat().st_mtime_ns) for p in _legacy_paths(repo)}
    if before != after:
        raise ReceiptError("gate touched in-repo .distgate-* artifacts")
    return record_result(root, package, sha, result, state_path=state_path)


def archive_repo_artifacts(
    root: Path | str,
    repo_root: Path | str,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Одноразовая миграция легасных .distgate-* файлов: копия + хэши в архив.

    Исходные файлы остаются на месте — удаление из git делается отдельным пакетом
    (``git rm``), чтобы архив оставался единственным источником старых данных.
    """
    root = Path(root)
    stamp = time.time() if now is None else float(now)
    bucket = datetime.fromtimestamp(stamp, UTC).strftime("%Y%m%dT%H%M%SZ")
    dest = root / ".archive" / "legacy-distgate" / bucket
    dest.mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict[str, Any]] = {}
    for source in _legacy_paths(Path(repo_root)):
        rel = str(source.relative_to(repo_root))
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            link = os.readlink(source)
            target.symlink_to(link)
            digest = sha256_bytes(link.encode())
            if os.readlink(target) != link:
                raise ReceiptError(f"archive symlink mismatch: {rel}")
            entries[rel] = {
                "kind": "symlink",
                "symlink_target": link,
                "sha256": digest,
                "size": len(link.encode()),
                "archived_path": str(target),
            }
            continue
        shutil.copyfile(source, target)
        digest = sha256_file(target)
        if digest != sha256_file(source):
            raise ReceiptError(f"archive copy hash mismatch: {rel}")
        entries[rel] = {
            "kind": "file",
            "sha256": digest,
            "size": source.stat().st_size,
            "archived_path": str(target),
        }
    manifest = {
        "schema": "swarmdeck.receipt-archive/v1",
        "archived_at": stamp,
        "source_root": str(repo_root),
        "source_dirs": list(LEGACY_DIRS),
        "file_count": len(entries),
        "files": entries,
    }
    _atomic_json(dest / ARCHIVE_MANIFEST, manifest)
    return {"manifest_path": str(dest / ARCHIVE_MANIFEST), "file_count": len(entries), "root": str(dest)}


def archive_old_receipts(
    root: Path | str,
    *,
    now: float | None = None,
    retention_days: int = RETENTION_DAYS,
) -> list[dict[str, Any]]:
    """Перенести receipt'ы старше retention в ``.archive/<YYYY-MM>/`` с MANIFEST.json."""
    root = Path(root)
    stamp = time.time() if now is None else float(now)
    bucket = datetime.fromtimestamp(stamp, UTC).strftime("%Y-%m")
    moved: list[dict[str, Any]] = []
    with _lock(root / ".locks" / "archive.lock"):
        for package_dir in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")) if root.is_dir() else []:
            for sha_dir in sorted(p for p in package_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
                manifest_file = sha_dir / MANIFEST
                if not manifest_file.is_file():
                    continue
                manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                created_at = float(manifest.get("created_at", sha_dir.stat().st_mtime))
                if stamp - created_at <= retention_days * 86400:
                    continue
                read_receipt(root, package_dir.name, sha_dir.name)  # контроль целостности перед переносом
                dest = root / ".archive" / bucket / package_dir.name / sha_dir.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    shutil.rmtree(dest)
                shutil.move(str(sha_dir), str(dest))
                original = json.loads((dest / MANIFEST).read_text(encoding="utf-8"))
                for rel, meta in sorted(original.get("files", {}).items()):
                    if sha256_file(dest / rel) != meta["sha256"]:
                        raise ReceiptError(f"archived hash mismatch: {dest / rel}")
                archive_meta = {
                    "schema": "swarmdeck.receipt-archive/v1",
                    "archived_at": stamp,
                    "original_path": str(sha_dir),
                    "archive_path": str(dest),
                    "retention_days": retention_days,
                    "files": original.get("files", {}),
                }
                _atomic_json(dest / ARCHIVE_MANIFEST, archive_meta)
                moved.append({"from": str(sha_dir), "to": str(dest), "sha256": original.get("sha256", "")})
    return moved


# === RS-MERGE-QUEUE: sequential merge queue + GitHub merge group ===

class GitError(RuntimeError):
    pass


class PreflightError(GitError):
    pass


class MergeGroupConflict(GitError):
    def __init__(self, branch: str, files: tuple[str, ...]) -> None:
        self.branch = branch
        self.files = files
        super().__init__(f"merge-group conflict in {branch}: {', '.join(files)}")


@dataclass(frozen=True)
class Preflight:
    branch: str
    base: str
    head: str
    code: int
    files: tuple[str, ...]
    tree: str

    def __bool__(self) -> bool:
        return self.code == 0


@dataclass(frozen=True)
class MergeResult:
    branch: str
    head: str
    base_before: str
    base_after: str
    commit: str
    at: float


@dataclass(frozen=True)
class RepairJob:
    branch: str
    head: str
    base: str
    files: tuple[str, ...]
    reason: str
    at: float

    @property
    def key(self) -> str:
        return f"{self.branch}@{self.head}@{self.base}"


@dataclass
class QueueEntry:
    branch: str
    head: str
    expected_base: str
    state: str = "waiting"
    result: MergeResult | RepairJob | None = None


@dataclass(frozen=True)
class MergeGroupResult:
    group_ref: str
    base: str
    merged: tuple[str, ...]
    tree: str
    checks_passed: bool
    attempts: int


def git(repo: Path | str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    cp = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
    )
    if check and cp.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({cp.returncode}): "
            f"{cp.stdout.strip()} {cp.stderr.strip()}".strip()
        )
    return cp


def resolve(repo: Path | str, ref: str) -> str:
    cp = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False)
    if cp.returncode != 0:
        raise PreflightError(f"unresolvable ref {ref!r} in {repo}: {cp.stderr.strip()}")
    return cp.stdout.strip()


def status_clean(repo: Path | str) -> bool:
    return git(repo, "status", "--porcelain").stdout.strip() == ""


def preflight(repo: Path | str, base: str, branch: str) -> Preflight:
    base_sha = resolve(repo, base)
    head_sha = resolve(repo, branch)
    cp = git(
        repo,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        base_sha,
        head_sha,
        check=False,
    )
    if cp.returncode not in (0, 1):
        raise PreflightError(
            f"merge-tree failed ({cp.returncode}) for {base_sha} + {head_sha}: "
            f"{cp.stderr.strip()}"
        )
    lines = [line for line in cp.stdout.splitlines() if line.strip()]
    tree = lines[0] if lines else ""
    files = tuple(lines[1:])
    if cp.returncode == 1 and not files:
        raise PreflightError(f"merge-tree reported a conflict without files: {cp.stdout!r}")
    return Preflight(branch, base_sha, head_sha, cp.returncode, files, tree)


class MergeQueue:
    def __init__(
        self,
        repo: Path | str,
        *,
        base: str = "master",
        dedupe_window: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
        merger: Callable[[str, str], str] | None = None,
    ) -> None:
        self.repo = Path(repo)
        self.base_ref = base
        self.dedupe_window = dedupe_window
        self._clock = clock
        self._merger = merger
        self._cond = threading.Condition()
        self._entries: list[QueueEntry] = []
        self._repairs: dict[str, RepairJob] = {}
        self._merged: dict[str, MergeResult] = {}
        self._active: str | None = None

    @property
    def active(self) -> str | None:
        with self._cond:
            return self._active

    @property
    def pending(self) -> tuple[str, ...]:
        with self._cond:
            return tuple(e.branch for e in self._entries)

    @property
    def repairs(self) -> dict[str, RepairJob]:
        with self._cond:
            return dict(self._repairs)

    @property
    def results(self) -> dict[str, MergeResult]:
        with self._cond:
            return dict(self._merged)

    def base(self) -> str:
        return resolve(self.repo, self.base_ref)

    def enqueue(self, branch: str) -> QueueEntry:
        with self._cond:
            head = resolve(self.repo, branch)
            entry = QueueEntry(branch, head, self.base())
            self._entries.append(entry)
            return entry

    def _default_merge(self, branch: str, expected_base: str) -> str:
        current = self.base()
        if current != expected_base:
            raise GitError(f"base moved before merge: {expected_base} -> {current}")
        git(self.repo, "checkout", "-q", self.base_ref)
        git(self.repo, "merge", "--no-ff", "-m", f"merge queue: {branch}", branch)
        if not status_clean(self.repo):
            raise GitError(f"worktree dirty after merging {branch}")
        return resolve(self.repo, "HEAD")

    def _repair(
        self, entry: QueueEntry, base: str, check: Preflight, reason: str
    ) -> RepairJob:
        job = RepairJob(
            branch=entry.branch,
            head=check.head,
            base=base,
            files=check.files,
            reason=reason,
            at=self._clock(),
        )
        with self._cond:
            self._repairs[job.key] = job
        entry.state = "repaired"
        entry.result = job
        return job

    def _revalidate(self, base: str) -> None:
        with self._cond:
            entries = list(self._entries)
            self._entries.clear()
        for entry in entries:
            check = preflight(self.repo, base, entry.branch)
            if check.code:
                self._repair(entry, base, check, "base moved; conflict on new base")
                continue
            with self._cond:
                self._entries.append(
                    replace(entry, expected_base=base, head=check.head, state="waiting")
                )

    def run_one(self, *, wait: bool = True) -> MergeResult | RepairJob | None:
        with self._cond:
            if wait:
                while self._active is not None:
                    self._cond.wait()
            elif self._active is not None:
                return None
            if not self._entries:
                return None
            entry = self._entries.pop(0)
            self._active = entry.branch
            entry.state = "merging"
        try:
            base = self.base()
            check = preflight(self.repo, base, entry.branch)
            if check.code:
                return self._repair(entry, base, check, "preflight conflict")
            entry = replace(entry, expected_base=base, head=check.head)
            key = f"{entry.branch}@{entry.head}"
            with self._cond:
                previous = self._merged.get(key)
            if previous is not None and self._clock() - previous.at <= self.dedupe_window:
                entry.state = "merged"
                entry.result = previous
                return previous
            merger = self._merger or self._default_merge
            commit = merger(entry.branch, base)
            result = MergeResult(
                branch=entry.branch,
                head=entry.head,
                base_before=base,
                base_after=self.base(),
                commit=commit,
                at=self._clock(),
            )
            with self._cond:
                self._merged[key] = result
            entry.state = "merged"
            entry.result = result
            self._revalidate(self.base())
            return result
        finally:
            with self._cond:
                self._active = None
                self._cond.notify_all()

    def run(self) -> list[MergeResult | RepairJob]:
        outcomes: list[MergeResult | RepairJob] = []
        while True:
            with self._cond:
                if not self._entries:
                    return outcomes
            outcome = self.run_one()
            if outcome is not None:
                outcomes.append(outcome)

    def rearm(self, branch: str, *, force: bool = False) -> bool:
        with self._cond:
            jobs = [j for j in self._repairs.values() if j.branch == branch]
        if not jobs:
            return False
        head = resolve(self.repo, branch)
        if not force and all(j.head == head for j in jobs):
            return False
        with self._cond:
            for job in jobs:
                self._repairs.pop(job.key, None)
            self._entries.append(QueueEntry(branch, head, self.base()))
        return True


def default_check(repo: Path | str) -> bool:
    return status_clean(repo)


def github_merge_group(
    repo: Path | str,
    branches: Iterable[str],
    *,
    base: str = "master",
    check: Callable[[Path], bool] | None = None,
    max_attempts: int = 5,
) -> MergeGroupResult:
    branches = tuple(branches)
    if not branches:
        raise ValueError("merge group needs at least one branch")
    verify = check or default_check
    group_ref = "merge_group/" + str(abs(hash((str(repo), branches, time.time_ns()))))[:12]
    source = Path(repo)
    last_conflict: MergeGroupConflict | None = None
    for attempt in range(1, max_attempts + 1):
        base_sha = resolve(source, base)
        with tempfile.TemporaryDirectory(prefix="merge-group-") as raw:
            clone = Path(raw) / "group"
            git(source.parent, "clone", "-q", "--no-local", str(source), str(clone))
            git(clone, "checkout", "-q", "-b", group_ref, base_sha)
            try:
                for branch in branches:
                    candidate_cp = git(clone, "rev-parse", "--verify", f"{branch}^{{commit}}", check=False)
                    if candidate_cp.returncode != 0:
                        candidate_cp = git(
                            clone, "rev-parse", "--verify", f"origin/{branch}^{{commit}}", check=False
                        )
                    if candidate_cp.returncode != 0:
                        raise PreflightError(f"unresolvable ref {branch!r} in merge group")
                    candidate = candidate_cp.stdout.strip()
                    if candidate == resolve(clone, "HEAD"):
                        continue
                    check_merge = git(
                        clone,
                        "merge-tree",
                        "--write-tree",
                        "--name-only",
                        "--no-messages",
                        resolve(clone, "HEAD"),
                        candidate,
                        check=False,
                    )
                    if check_merge.returncode == 1:
                        files = tuple(
                            line for line in check_merge.stdout.splitlines() if line.strip()
                        )[1:]
                        raise MergeGroupConflict(branch, files)
                    git(clone, "merge", "--no-ff", "-m", f"merge group: {branch}", candidate)
            except MergeGroupConflict as exc:
                last_conflict = exc
                continue
            if not verify(clone):
                raise GitError("merge-group checks failed on the combined result")
            if resolve(source, base) != base_sha:
                continue
            return MergeGroupResult(
                group_ref=group_ref,
                base=base_sha,
                merged=branches,
                tree=git(clone, "rev-parse", "HEAD^{tree}").stdout.strip(),
                checks_passed=True,
                attempts=attempt,
            )
    if last_conflict is not None:
        raise last_conflict
    raise GitError(f"merge group did not stabilise after {max_attempts} attempts")


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("repo")
    p_pre.add_argument("base")
    p_pre.add_argument("branch")
    p_queue = sub.add_parser("queue")
    p_queue.add_argument("repo")
    p_queue.add_argument("branches", nargs="+")
    p_group = sub.add_parser("merge-group")
    p_group.add_argument("repo")
    p_group.add_argument("branches", nargs="+")
    args = parser.parse_args(argv)
    if args.command == "preflight":
        result = preflight(args.repo, args.base, args.branch)
        print(json.dumps({
            "code": result.code,
            "files": list(result.files),
            "base": result.base,
            "head": result.head,
            "tree": result.tree,
        }, ensure_ascii=False))
        return result.code
    if args.command == "queue":
        queue = MergeQueue(args.repo)
        for branch in args.branches:
            queue.enqueue(branch)
        outcomes = queue.run()
        print(json.dumps([
            {
                "kind": type(o).__name__,
                "branch": o.branch,
                "head": o.head,
                "files": list(o.files) if isinstance(o, RepairJob) else [],
                "commit": o.commit if isinstance(o, MergeResult) else "",
            }
            for o in outcomes
        ], ensure_ascii=False))
        return 0
    result = github_merge_group(args.repo, args.branches)
    print(json.dumps({
        "group_ref": result.group_ref,
        "base": result.base,
        "merged": list(result.merged),
        "tree": result.tree,
        "attempts": result.attempts,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
