"""Просмотр папок VPS только на чтение: корни из SWARMDECK_FS_ROOTS, descriptor-relative доступ."""

from __future__ import annotations

import codecs
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from dontdo.guards.base import GuardViolation
from dontdo.guards.fsview import assert_root_allowed, is_secret_name
from dontdo.guards.paths import open_parent_at, open_regular_file, safe_relative_name
from dontdo.guards.secrets import redact_text

ROOTS_ENV = "SWARMDECK_FS_ROOTS"
BACKUP_ENV = "SWARMDECK_FS_BACKUP_DIR"
BACKUP_DEFAULT = "/srv/swarmdeck/data/fs-backups"
MAX_LIST_ENTRIES = 1000
MAX_SCAN_ENTRIES = 20000
MAX_PREVIEW_BYTES = 256 * 1024
MAX_WRITE_BYTES = MAX_PREVIEW_BYTES
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
WRITE_TMP_PREFIX = ".swarmdeck-write-"
_ROOT_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
DEFAULT_ROOTS = (
    ("app", "Приложение", "/srv/swarmdeck/app"),
    ("data", "Данные", "/srv/swarmdeck/data"),
    ("work", "Рабочие папки", "/srv/work"),
    ("logs", "Логи", "/var/log/swarmdeck"),
)
SecretPredicate = Callable[[str], bool]


@dataclass(frozen=True)
class FsRoot:
    id: str
    label: str
    path: str

    @property
    def available(self) -> bool:
        return os.path.isdir(self.path)


def load_roots(env: Mapping[str, str] | None = None) -> list[FsRoot]:
    """Корни из JSON `[{id,label,path}]` или значения по умолчанию; ошибка конфигурации — ValueError."""
    raw = (os.environ if env is None else env).get(ROOTS_ENV, "").strip()
    if raw:
        try:
            items = [(i["id"], i.get("label") or i["id"], i["path"]) for i in json.loads(raw)]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("SWARMDECK_FS_ROOTS: ожидается JSON-список {id,label,path}") from exc
    else:
        items = list(DEFAULT_ROOTS)
    roots: list[FsRoot] = []
    for root_id, label, path in items:
        if not (isinstance(root_id, str) and _ROOT_ID.match(root_id) and isinstance(label, str) and isinstance(path, str)):
            raise ValueError("SWARMDECK_FS_ROOTS: неверный id, label или path")
        if not os.path.isabs(path) or any(r.id == root_id for r in roots):
            raise ValueError("SWARMDECK_FS_ROOTS: путь должен быть абсолютным, id — уникальным")
        assert_root_allowed(path)
        roots.append(FsRoot(root_id, label, os.path.realpath(path)))
    return roots


def _find_root(roots: list[FsRoot], root_id: str) -> FsRoot:
    for root in roots:
        if root.id == root_id:
            return root
    raise GuardViolation("B10", "корень не найден", code="not_found")


def _relative(path: str, secret_predicate: SecretPredicate = is_secret_name) -> str:
    """Пустой путь — корень; иначе проверенное относительное имя без секретных компонентов."""
    if path in ("", "."):
        return ""
    rel = safe_relative_name(path)
    if any(secret_predicate(part) for part in rel.split("/") if part):
        raise GuardViolation("B2", "путь скрыт: секретное имя", code="forbidden")
    return rel


def _open_root(root: FsRoot) -> int:
    try:
        return os.open(root.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise GuardViolation("B10", "корень недоступен", code="dependency_unavailable") from exc


def _translate(violation: GuardViolation) -> GuardViolation:
    """Причина отказа открытия → код Wire: нет файла/ссылка — not_found, права — forbidden."""
    cause = violation.__cause__
    if isinstance(cause, PermissionError):
        return GuardViolation("B10", "нет прав на чтение", code="forbidden")
    if isinstance(cause, OSError):
        return GuardViolation("B10", "объект не найден", code="not_found")
    return violation


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).isoformat()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def backup_root(env: Mapping[str, str] | None = None) -> str:
    return (os.environ if env is None else env).get(BACKUP_ENV, BACKUP_DEFAULT).strip() or BACKUP_DEFAULT


def _write_backup(backup_dir: str, root: FsRoot, data: bytes, digest: str) -> str:
    """Резервная копия содержимого до правки: адресуется хешем, повторно не пишется."""
    directory = os.path.join(backup_dir, root.id)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    path = os.path.join(directory, f"{digest}.bak")
    if not os.path.exists(path):
        tmp = f"{path}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    return path


def list_dir(root: FsRoot, path: str = "", *, secret_predicate: SecretPredicate = is_secret_name) -> dict:
    rel = _relative(path, secret_predicate)
    root_fd = _open_root(root)
    dir_fd = -1
    try:
        try:
            if rel:
                parent_fd, base = open_parent_at(root_fd, rel)
                try:
                    before = os.stat(base, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISDIR(before.st_mode):
                        raise FileNotFoundError(base)
                    dir_fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent_fd)
                    if os.fstat(dir_fd).st_ino != before.st_ino:
                        raise FileNotFoundError(base)
                finally:
                    os.close(parent_fd)
            else:
                dir_fd = os.dup(root_fd)
        except GuardViolation as violation:
            raise _translate(violation) from None
        except OSError as exc:
            raise _os_error(exc) from None
        entries = []
        scanned = 0
        try:
            with os.scandir(dir_fd) as it:
                for entry in it:
                    scanned += 1
                    if scanned > MAX_SCAN_ENTRIES:
                        break
                    name = entry.name
                    if secret_predicate(name):
                        continue
                    try:
                        safe_relative_name(name)
                        info = entry.stat(follow_symlinks=False)
                    except (GuardViolation, OSError):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        kind = "dir"
                    elif stat.S_ISREG(info.st_mode):
                        kind = "file"
                    else:
                        continue
                    entries.append({"name": name, "kind": kind, "size": 0 if kind == "dir" else info.st_size, "modified": _iso(info.st_mtime)})
        except PermissionError:
            raise GuardViolation("B10", "нет прав на чтение", code="forbidden") from None
        entries.sort(key=lambda e: (e["kind"] != "dir", e["name"].casefold(), e["name"]))
        truncated = len(entries) > MAX_LIST_ENTRIES or scanned > MAX_SCAN_ENTRIES
        return {"path": rel, "entries": entries[:MAX_LIST_ENTRIES], "truncated": truncated}
    finally:
        if dir_fd >= 0:
            os.close(dir_fd)
        os.close(root_fd)


def _os_error(exc: OSError) -> GuardViolation:
    if isinstance(exc, PermissionError):
        return GuardViolation("B10", "нет прав на чтение", code="forbidden")
    return GuardViolation("B10", "объект не найден", code="not_found")


def _open_file(root: FsRoot, path: str, secret_predicate: SecretPredicate = is_secret_name) -> tuple[int, os.stat_result]:
    rel = _relative(path, secret_predicate)
    if not rel:
        raise GuardViolation("B10", "нужен путь к файлу", code="validation_error")
    root_fd = _open_root(root)
    try:
        try:
            fd = open_regular_file(root_fd, rel)
        except GuardViolation as violation:
            raise _translate(violation) from None
    finally:
        os.close(root_fd)
    return fd, os.fstat(fd)


def read_preview(root: FsRoot, path: str, *, secret_predicate: SecretPredicate = is_secret_name) -> dict:
    """Первые 256 КБ как текст; двоичный файл — без текста."""
    fd, info = _open_file(root, path, secret_predicate)
    try:
        with os.fdopen(fd, "rb", closefd=False) as handle:
            chunk = handle.read(MAX_PREVIEW_BYTES)
    except OSError:
        raise GuardViolation("B10", "нет прав на чтение", code="forbidden") from None
    finally:
        os.close(fd)
    truncated = info.st_size > len(chunk)
    relative = _relative(path, secret_predicate)
    base = {"path": relative, "name": relative.rsplit("/", 1)[-1], "size": info.st_size,
            "modified": _iso(info.st_mtime), "truncated": truncated,
            "sha256": None if truncated else _sha(chunk)}
    try:
        if b"\x00" in chunk:
            raise UnicodeDecodeError("utf-8", b"", 0, 1, "nul")
        text = codecs.getincrementaldecoder("utf-8")().decode(chunk, final=not truncated)
    except UnicodeDecodeError:
        return {**base, "binary": True, "text": None, "redacted": False, "editable": False}
    text, kinds = redact_text(text)
    editable = not truncated and not kinds and info.st_size <= MAX_WRITE_BYTES
    return {**base, "binary": False, "text": text, "redacted": bool(kinds), "editable": editable}


def write_text(
    root: FsRoot,
    path: str,
    text: str,
    *,
    expected_sha256: str | None = None,
    backup_dir: str | None = None,
    secret_predicate: SecretPredicate = is_secret_name,
) -> dict:
    """Заменить текст файла атомарно; до записи — резервная копия, при `expected_sha256` — защита от гонки."""
    if not isinstance(text, str):
        raise GuardViolation("B10", "нужен текст", code="validation_error")
    rel = _relative(path, secret_predicate)
    if not rel:
        raise GuardViolation("B10", "нужен путь к файлу", code="validation_error")
    data = text.encode("utf-8")
    if len(data) > MAX_WRITE_BYTES:
        raise GuardViolation("B10", f"файл больше {MAX_WRITE_BYTES} байт", code="payload_too_large")

    root_fd = _open_root(root)
    try:
        try:
            parent_fd, base = open_parent_at(root_fd, rel)
        except GuardViolation as violation:
            raise _translate(violation) from None
        try:
            try:
                fd = os.open(
                    base, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent_fd
                )
            except OSError as exc:
                raise _os_error(exc) from None
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise GuardViolation("B10", "не обычный файл", code="not_found")
                if info.st_size > MAX_WRITE_BYTES:
                    raise GuardViolation("B10", "файл слишком большой для правки", code="payload_too_large")
                chunks: list[bytes] = []
                while chunk := os.read(fd, 64 * 1024):
                    chunks.append(chunk)
                    if sum(len(part) for part in chunks) > MAX_WRITE_BYTES:
                        raise GuardViolation("B10", "файл слишком большой для правки", code="payload_too_large")
                before = b"".join(chunks)
            finally:
                os.close(fd)
            if b"\x00" in before:
                raise GuardViolation("B10", "двоичный файл не редактируется", code="validation_error")
            try:
                before.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                raise GuardViolation("B10", "двоичный файл не редактируется", code="validation_error") from None
            before_sha = _sha(before)
            if expected_sha256 is not None:
                if not isinstance(expected_sha256, str) or not hmac.compare_digest(expected_sha256.lower(), before_sha):
                    raise GuardViolation("B10", "файл изменился с момента чтения", code="stale_revision")
            backup = None
            if backup_dir:
                try:
                    backup = _write_backup(backup_dir, root, before, before_sha)
                except OSError as exc:
                    raise GuardViolation("B10", "не удалось сохранить резервную копию", code="dependency_unavailable") from exc

            mode = stat.S_IMODE(info.st_mode) & 0o777
            tmp_name = f"{WRITE_TMP_PREFIX}{os.getpid()}-{secrets.token_hex(4)}"
            try:
                tmp_fd = os.open(
                    tmp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                    mode | 0o600,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                raise _os_error(exc) from None
            try:
                with os.fdopen(tmp_fd, "wb", closefd=False) as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                os.close(tmp_fd)
            try:
                os.chmod(tmp_name, mode, dir_fd=parent_fd)
                os.replace(tmp_name, base, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            except OSError as exc:
                try:
                    os.unlink(tmp_name, dir_fd=parent_fd)
                except OSError:
                    pass
                raise _os_error(exc) from None
            return {
                "path": rel,
                "name": rel.rsplit("/", 1)[-1],
                "sha256": _sha(data),
                "before_sha256": before_sha,
                "bytes": len(data),
                "before_bytes": len(before),
                "backup": backup,
            }
        finally:
            os.close(parent_fd)
    finally:
        os.close(root_fd)


def open_download(
    root: FsRoot, path: str, *, secret_predicate: SecretPredicate = is_secret_name
) -> tuple[Iterator[bytes], str, int]:
    """Потоковая выдача файла ≤ 50 МБ: (блоки, имя, размер)."""
    fd, info = _open_file(root, path, secret_predicate)
    if info.st_size > MAX_DOWNLOAD_BYTES:
        os.close(fd)
        raise GuardViolation("B10", "файл больше 50 МБ", code="payload_too_large")
    name = _relative(path, secret_predicate).rsplit("/", 1)[-1]

    handle = os.fdopen(fd, "rb")

    def blocks() -> Iterator[bytes]:
        sent = 0
        with handle:
            while block := handle.read(64 * 1024):
                sent += len(block)
                if sent > MAX_DOWNLOAD_BYTES:
                    return
                yield block

    return blocks(), name, info.st_size


def find_root(root_id: str, env: Mapping[str, str] | None = None, roots: list[FsRoot] | None = None) -> FsRoot:
    return _find_root(roots if roots is not None else load_roots(env), root_id)
