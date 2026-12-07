"""Серверная файловая граница harness workspace (A2/stage03): staging → frozen → published.

Корень `root` — доверенный каталог на одной файловой системе (его выдаёт resolver stage05, сюда он
приходит готовым параметром). Раскладка:

* `staging/<owner>/<node>/<staging_id>` — сюда пишет транспорт; для сервера это недоверенные байты;
* `frozen/<upload_id>.g<generation>`     — приватная копия, снятая при verify (через `frozen/tmp-*`): хеш считается по байтам
  копии, поэтому правка staging после verify не меняет то, что будет опубликовано;
* `published/<revision_ref>` + `markers/<revision_ref>.json` — неизменяемый вход (файлы без write-битов).

Публикация — одна атомарная `rename` каталога после записи marker (intent). Marker записывается раньше
каталога, значит «каталог без marker» невозможен; «marker без каталога» — незавершённая публикация.
Модуль синхронный и без БД: вызывающий запускает его вне транзакции (`asyncio.to_thread`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqwidix.workspace_manifest import MAX_ENTRIES, ManifestEntry, canonical_bytes, digest_of_bytes

from dontdo.guards import harness_workspace as guard

CHUNK = 1 << 20
WRITE_BITS = 0o222
_FROZEN = re.compile(r"[0-9a-f-]{36}\.g[0-9]{1,18}")


class StoreError(Exception):
    """Сбой границы хранилища (не проверка содержимого): вызывающий не превращает его в успех."""


class MarkerConflict(StoreError):
    """Marker/каталог публикации уже есть, но относятся к другому upload, поколению или digest."""


@dataclass(frozen=True)
class Finding:
    """Итог чтения фактических байт. `digest` задан только при ok и считан по наблюдённым байтам."""

    ok: bool
    code: str | None = None
    digest: str | None = None
    files: int = 0
    total_bytes: int = 0


def frozen_name(upload_id: uuid.UUID, generation: int) -> str:
    name = f"{upload_id}.g{int(generation)}"
    if _FROZEN.fullmatch(name) is None:
        raise StoreError("frozen_name")
    return name


def _bad(code: str) -> Finding:
    return Finding(False, code)


def _drop_tree(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    for base, dirs, _ in os.walk(path, followlinks=False):
        for name in dirs:
            try:
                os.chmod(Path(base, name), 0o700)
            except OSError:
                pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def published_mode(mode: int) -> int:
    """Права файла во frozen/published: без write-битов, но читаемый владельцем (exec сохраняется)."""
    return (mode & 0o555) | 0o400


class _Scan:
    """Один проход по дереву: всё, что есть на диске, сверяется с manifest, байты читаются один раз."""

    def __init__(self, manifest: dict[str, ManifestEntry], *, staged: bool, sink: Path | None) -> None:
        self.manifest, self.staged, self.sink = manifest, staged, sink
        self.seen: dict[str, ManifestEntry] = {}
        self.dirs = {"/".join(path.split("/")[:i]) for path in manifest for i in range(1, path.count("/") + 1)}
        self.problem: str | None = None

    def fail(self, code: str) -> None:
        if self.problem is None:
            self.problem = code

    def _expected_mode(self, entry: ManifestEntry) -> int:
        return entry.mode if self.staged else published_mode(entry.mode)

    def walk(self, dirfd: int, prefix: str, sink_dir: Path | None) -> None:
        with os.scandir(dirfd) as scanner:
            items = sorted(scanner, key=lambda item: item.name)
        for item in items:
            if self.problem is not None:
                return
            rel = prefix + item.name
            st = item.stat(follow_symlinks=False)
            if stat.S_ISDIR(st.st_mode):
                if rel not in self.dirs:
                    return self.fail("extra_dir")
                child = os.open(item.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dirfd)
                try:
                    target = None
                    if sink_dir is not None:
                        target = sink_dir / item.name
                        os.mkdir(target, 0o700)
                    self.walk(child, rel + "/", target)
                finally:
                    os.close(child)
            elif stat.S_ISREG(st.st_mode):
                self._file(dirfd, item.name, rel, sink_dir)
            else:
                self.fail("unsupported_entry")

    def _file(self, dirfd: int, name: str, rel: str, sink_dir: Path | None) -> None:
        expected = self.manifest.get(rel)
        if expected is None:
            return self.fail("extra_file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        out = -1
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return self.fail("unsupported_entry")
            mode = st.st_mode & 0o777
            if mode != self._expected_mode(expected):
                return self.fail("mode_mismatch")
            if sink_dir is not None:
                out = os.open(sink_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            digest, size = hashlib.sha256(), 0
            while chunk := os.read(fd, CHUNK):
                size += len(chunk)
                if size > expected.size:
                    return self.fail("size_mismatch")
                digest.update(chunk)
                if out >= 0:
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(out, view):]
            if size != expected.size:
                return self.fail("size_mismatch")
            if digest.hexdigest() != expected.sha256:
                return self.fail("content_mismatch")
            if out >= 0:
                os.fsync(out)
            # Режим берём из manifest, а не из staging: наблюдённый режим уже сверен выше.
            self.seen[rel] = ManifestEntry(rel, size, digest.hexdigest(), expected.mode)
        finally:
            os.close(fd)
            if out >= 0:
                os.close(out)

    def finish(self) -> Finding:
        if self.problem is None and set(self.manifest) != set(self.seen):
            self.problem = "missing_file"
        if self.problem is not None:
            return _bad(self.problem)
        observed = list(self.seen.values())
        data = canonical_bytes(observed)
        return Finding(True, None, digest_of_bytes(data), len(observed), sum(e.size for e in observed))


def _seal(path: Path, manifest: dict[str, ManifestEntry]) -> None:
    """Делает дерево неизменяемым: файлы без write-битов, каталоги r-x (снизу вверх)."""
    for rel, entry in manifest.items():
        os.chmod(path / rel, published_mode(entry.mode))
    dirs = sorted({str(Path(rel).parent) for rel in manifest} - {"."}, key=lambda d: -d.count("/"))
    for rel in dirs:
        parent = Path(rel)
        while True:
            os.chmod(path / parent, 0o500)
            if parent.parent == Path("."):
                break
            parent = parent.parent
    os.chmod(path, 0o500)


class WorkspaceStore:
    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        if not self.root.is_absolute() or self.root.is_symlink():
            raise StoreError("root")
        for sub in ("staging", "frozen", "published", "markers"):
            (self.root / sub).mkdir(mode=0o700, parents=True, exist_ok=True)

    # -- пути -----------------------------------------------------------------------------------

    def _dir_fd(self, *parts: str) -> int:
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _scan(self, parts: tuple[str, ...], entries: tuple[ManifestEntry, ...], *, staged: bool,
              sink: Path | None = None) -> Finding:
        manifest = {entry.path: entry for entry in entries}
        if len(manifest) > MAX_ENTRIES:
            return _bad("too_many_entries")
        try:
            fd = self._dir_fd(*parts)
        except FileNotFoundError:
            return _bad("missing_tree")
        except OSError:
            return _bad("unsupported_entry")
        scan = _Scan(manifest, staged=staged, sink=sink)
        try:
            scan.walk(fd, "", sink)
        except OSError:
            scan.fail("unreadable")
        finally:
            os.close(fd)
        return scan.finish()

    # -- verify: staging -> frozen --------------------------------------------------------------

    def stage_copy(self, locator: str, staging_id: str, entries: tuple[ManifestEntry, ...]) -> tuple[Finding, str | None]:
        """Читает фактические байты staging, сверяет полный набор и снимает приватную запечатанную копию.

        Долгая часть verify: вызывается вне транзакции БД. Копия лежит под временным именем и становится
        frozen-поколением только через `promote_frozen` (короткий шаг под блокировкой строки).
        Хеш посчитан по тем же байтам, что записаны в копию; при несовпадении копии нет.
        """
        guard.check_staging_locator(locator, staging_id=staging_id)
        name = f"tmp-{uuid.uuid4().hex}"
        tmp = self.root / "frozen" / name
        os.mkdir(tmp, 0o700)
        try:
            finding = self._scan(("staging", *locator.split("/")), entries, staged=True, sink=tmp)
            if not finding.ok:
                _drop_tree(tmp)
                return finding, None
            _seal(tmp, {entry.path: entry for entry in entries})
            return finding, name
        except BaseException:
            _drop_tree(tmp)
            raise

    def promote_frozen(self, tmp_name: str, upload_id: uuid.UUID, generation: int) -> None:
        if re.fullmatch(r"tmp-[0-9a-f]{32}", tmp_name) is None:
            raise StoreError("tmp_name")
        target = self.root / "frozen" / frozen_name(upload_id, generation)
        _drop_tree(target)
        os.rename(self.root / "frozen" / tmp_name, target)
        _fsync_dir(target.parent)

    def discard_tmp(self, tmp_name: str) -> None:
        if re.fullmatch(r"tmp-[0-9a-f]{32}", tmp_name) is not None:
            _drop_tree(self.root / "frozen" / tmp_name)

    def check_frozen(self, upload_id: uuid.UUID, generation: int, entries: tuple[ManifestEntry, ...]) -> Finding:
        return self._scan(("frozen", frozen_name(upload_id, generation)), entries, staged=False)

    def discard_frozen(self, upload_id: uuid.UUID, generation: int) -> None:
        _drop_tree(self.root / "frozen" / frozen_name(upload_id, generation))

    def discard_frozen_before(self, upload_id: uuid.UUID, generation: int) -> None:
        """Убирает frozen-копии всех поколений ниже `generation`: после нового итога они не нужны."""
        for path in (self.root / "frozen").glob(f"{upload_id}.g*"):
            tail = path.name.rsplit(".g", 1)[-1]
            if tail.isdigit() and int(tail) < generation:
                _drop_tree(path)

    # -- activate: frozen -> published ----------------------------------------------------------

    def marker_id(self, upload_id: uuid.UUID, generation: int, digest: str) -> str:
        return "pm-" + hashlib.sha256(f"{upload_id}:{int(generation)}:{digest}".encode()).hexdigest()[:32]

    def _marker_path(self, ref: str) -> Path:
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", ref) is None or ref in {".", ".."}:
            raise StoreError("revision_ref")
        return self.root / "markers" / f"{ref}.json"

    def read_marker(self, ref: str) -> dict | None:
        try:
            data = json.loads(self._marker_path(ref).read_bytes())
        except FileNotFoundError:
            return None
        except (ValueError, OSError):
            raise MarkerConflict("marker_unreadable") from None
        return data if isinstance(data, dict) else None

    def prepare_publish(self, ref: str, upload_id: uuid.UUID, generation: int, digest: str,
                        entries: tuple[ManifestEntry, ...]) -> str:
        """Долгая часть activate (вне транзакции БД): сверка байт и запись marker-намерения.

        Если публикация этого снимка уже есть (сбой после rename), её байты проверяются тут же.
        Возвращает marker id. Чужой marker или каталог без marker — MarkerConflict, не перезапись.
        """
        marker_id = self.marker_id(upload_id, generation, digest)
        want = self._want(ref, marker_id, upload_id, generation, digest)
        target = self.root / "published" / ref
        marker = self._marker_path(ref)
        current = self.read_marker(ref)
        if current is not None and current != want:
            raise MarkerConflict("marker_other")
        present = target.exists() or target.is_symlink()
        if present:
            if current is None:
                raise MarkerConflict("published_without_marker")
            found = self._scan(("published", ref), entries, staged=False)
            if not found.ok or found.digest != digest:
                raise MarkerConflict("published_bytes")
            return marker_id
        found = self._scan(("frozen", frozen_name(upload_id, generation)), entries, staged=False)
        if not found.ok or found.digest != digest:
            if found.code == "missing_tree":
                # Параллельный activate мог переименовать frozen в published между проверками выше и здесь.
                again = self.read_marker(ref)
                if again == want and (target.exists() or target.is_symlink()):
                    published = self._scan(("published", ref), entries, staged=False)
                    if published.ok and published.digest == digest:
                        return marker_id
                    raise MarkerConflict("published_bytes")
            raise StoreError("frozen_changed")
        if current is None:
            tmp = marker.with_name(f".{ref}.{uuid.uuid4().hex}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, json.dumps(want, sort_keys=True).encode())
                os.fsync(fd)
            finally:
                os.close(fd)
            os.rename(tmp, marker)
            _fsync_dir(marker.parent)
        return marker_id

    @staticmethod
    def _want(ref: str, marker_id: str, upload_id: uuid.UUID, generation: int, digest: str) -> dict:
        return {"marker": marker_id, "upload_id": str(upload_id), "generation": int(generation),
                "digest": digest, "revision_ref": ref}

    def finalize_publish(self, ref: str, upload_id: uuid.UUID, generation: int, digest: str) -> str:
        """Короткая часть activate (под блокировкой строки): один rename frozen → published.

        Требует marker из `prepare_publish`. Если каталог уже опубликован под тем же marker (повтор или
        параллельный activate), ничего не делает: его байты проверил prepare, а каталог запечатан.
        """
        marker_id = self.marker_id(upload_id, generation, digest)
        if self.read_marker(ref) != self._want(ref, marker_id, upload_id, generation, digest):
            raise MarkerConflict("marker_missing")
        target = self.root / "published" / ref
        frozen = self.root / "frozen" / frozen_name(upload_id, generation)
        if not (target.exists() or target.is_symlink()):
            try:
                os.chmod(frozen, 0o700)  # перенос каталога меняет его ".." и требует права записи
                os.rename(frozen, target)
            except OSError:
                if not target.exists():
                    raise StoreError("publish_rename") from None
            os.chmod(target, 0o500)
            _fsync_dir(target.parent)
        else:
            os.chmod(target, 0o500)
        return marker_id

    def inspect_published(self, ref: str, upload_id: uuid.UUID, generation: int, digest: str,
                          entries: tuple[ManifestEntry, ...]) -> str:
        """Reconciliation: `absent` | `intent` (marker без каталога) | `published` | `conflict`."""
        marker_id = self.marker_id(upload_id, generation, digest)
        want = {"marker": marker_id, "upload_id": str(upload_id), "generation": int(generation),
                "digest": digest, "revision_ref": ref}
        try:
            current = self.read_marker(ref)
        except MarkerConflict:
            return "conflict"
        target = self.root / "published" / ref
        present = target.exists() or target.is_symlink()
        if current is None:
            return "conflict" if present else "absent"
        if current != want:
            return "conflict"
        if not present:
            return "intent"
        found = self._scan(("published", ref), entries, staged=False)
        return "published" if found.ok and found.digest == digest else "conflict"

    def published_path(self, ref: str) -> Path:
        self._marker_path(ref)
        return self.root / "published" / ref
