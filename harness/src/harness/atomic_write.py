"""Atomic file IO with dir_fd + O_NOFOLLOW + st_nlink/st_dev verification (B2 / SAF-02)."""

from __future__ import annotations

import hashlib
import os
import stat
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from harness.port import ToolError

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
_WRITE_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC

# Enter after reading the actual preimage and before creating the replacement;
# leave successfully only after the replacement is durable.
FileIdentity = tuple[int, int, int]
WriteTransaction = Callable[[str, bytes | None, int | None, bytes, int, FileIdentity | None], AbstractContextManager[None]]


def file_identity(st: os.stat_result) -> tuple[int, int, int]:
    return st.st_dev, st.st_ino, st.st_ctime_ns


class ConflictError(ToolError):
    """Expected base hash does not match current file bytes on disk."""


@dataclass(frozen=True)
class WriteReceipt:
    path: Path
    created: bool
    base_sha256: str | None
    result_sha256: str
    mode: int


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_rel_parts(rel_path: str | Path) -> tuple[str, ...]:
    raw = str(rel_path)
    if not raw:
        raise ToolError("пустой путь запрещён")
    for ch in raw:
        if ord(ch) < 0x20:
            raise ToolError("путь содержит недопустимый управляющий символ")
    norm = unicodedata.normalize("NFKC", raw).replace("\\", "/")
    if ":" in norm:
        raise ToolError("путь содержит недопустимый символ ':'")
    if norm.startswith("/"):
        raise ToolError("ожидался относительный путь внутри рабочей папки")
    parts = [p for p in norm.split("/") if p != "."]
    if not parts or any(p in ("", "..") for p in parts):
        raise ToolError(f"недопустимый относительный путь: {rel_path}")
    return tuple(parts)


def _check_regular_stat(info: os.stat_result, root_dev: int) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise ToolError("путь не является обычным файлом")
    if info.st_dev != root_dev:
        raise ToolError("выход за пределы устройства рабочей папки запрещён")
    if info.st_nlink != 1:
        raise ToolError("жёсткие ссылки (hardlinks) запрещены")


def _open_dir_chain(root: Path, dir_parts: Sequence[str], *, create_parents: bool = False) -> tuple[int, int]:
    """Open `root` and traverse `dir_parts` step-by-step via dir_fd + O_NOFOLLOW."""
    # O_NOFOLLOW on an absolute pathname protects only its final component.
    # Pin every component, including the supplied root's ancestors.
    absolute = Path(os.path.abspath(root))
    fd = os.open(absolute.anchor, _DIR_FLAGS)
    try:
        for part in absolute.parts[1:]:
            nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nxt
        root_dev = os.fstat(fd).st_dev
        for part in dir_parts:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create_parents:
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            info = os.fstat(nxt)
            if not stat.S_ISDIR(info.st_mode) or info.st_dev != root_dev:
                os.close(nxt)
                raise ToolError("небезопасный каталог на пути")
            os.close(fd)
            fd = nxt
        return fd, root_dev
    except ToolError:
        os.close(fd)
        raise
    except OSError as exc:
        os.close(fd)
        raise ToolError(f"ошибка открытия каталога: {type(exc).__name__}") from exc


def _check_parent(root: Path, parts: Sequence[str], original_fd: int) -> None:
    fd, _ = _open_dir_chain(root, parts)
    try:
        a, b = os.fstat(fd), os.fstat(original_fd)
        if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
            raise ConflictError("target parent changed before mutation")
    finally:
        os.close(fd)


def assert_disk_space(directory: Path | int, required_bytes: int, *, inodes: int) -> None:
    fs = os.fstatvfs(directory) if isinstance(directory, int) else os.statvfs(directory)
    if fs.f_bavail * fs.f_frsize < required_bytes or (fs.f_files and fs.f_favail < inodes):
        raise ToolError("ENOSPC: insufficient space for atomic mutation")


def safe_open_read_bytes(
    workspace: Path,
    rel_path: str | Path,
    *,
    max_bytes: int = 10 * 1024 * 1024,
) -> tuple[bytes, str, os.stat_result]:
    """Read raw file bytes safely using dir_fd + O_NOFOLLOW + st_nlink == 1 + st_dev check."""
    parts = _validate_rel_parts(rel_path)
    parent_fd, root_dev = _open_dir_chain(workspace, parts[:-1], create_parents=False)
    name = parts[-1]
    file_fd = -1
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        _check_regular_stat(before, root_dev)
        if before.st_size > max_bytes:
            raise ToolError(f"файл слишком велик для чтения: {rel_path}")
        file_fd = os.open(name, _READ_FLAGS | os.O_NONBLOCK, dir_fd=parent_fd)
        after = os.fstat(file_fd)
        _check_regular_stat(after, root_dev)
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
            raise ToolError("файл изменился при открытии")
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(file_fd, min(65536, max_bytes + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ToolError(f"файл слишком велик для чтения: {rel_path}")
        latest = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if file_identity(after) != file_identity(latest):
            raise ConflictError("файл изменился при чтении")
        data = bytes(buf)
        return data, sha256_bytes(data), after
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"не прочитать {rel_path}: {type(exc).__name__}") from exc
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(parent_fd)


def _canonical_existing_private_dir(directory: Path | str) -> Path | None:
    """Resolve an existing non-symlink directory; configured parent symlinks stay allowed."""
    path = Path(directory)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ToolError(f"небезопасный каталог: {type(exc).__name__}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ToolError("небезопасный каталог")
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ToolError(f"небезопасный каталог: {type(exc).__name__}") from exc


def safe_read_optional_metadata_bytes(
    directory: Path | str, name: str, *, max_bytes: int = 16 * 1024 * 1024
) -> bytes | None:
    """Read an optional regular metadata file without following symlinks; missing -> None."""
    root = _canonical_existing_private_dir(directory)
    if root is None:
        return None
    try:
        raw, _, _ = safe_open_read_bytes(root, name, max_bytes=max_bytes)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise
    return raw


def safe_append_private_line(directory: Path | str, name: str, line: str, *, mode: int = 0o600) -> None:
    """Append one UTF-8 line via dir_fd + O_APPEND + O_NOFOLLOW; preserve 0600 and fsync.

    Creating a new file also fsyncs the already-pinned containing directory.
    """
    root = _canonical_existing_private_dir(directory)
    if root is None:
        raise ToolError("небезопасный каталог: отсутствует")
    parts = _validate_rel_parts(name)
    dir_fd, root_dev = _open_dir_chain(root, parts[:-1])
    target = parts[-1]
    file_fd = -1
    try:
        try:
            before = os.stat(target, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            before = None
        except OSError as exc:
            raise ToolError(f"небезопасный файл {name}: {type(exc).__name__}") from exc
        if before is not None:
            _check_regular_stat(before, root_dev)
        flags = (os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        try:
            file_fd = os.open(target, flags, mode, dir_fd=dir_fd)
        except OSError as exc:
            raise ToolError(f"не записать {name}: {type(exc).__name__}") from exc
        opened = os.fstat(file_fd)
        _check_regular_stat(opened, root_dev)
        if before is not None and (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ToolError(f"файл изменился перед записью: {name}")
        os.fchmod(file_fd, mode)
        _write_all_fd(file_fd, line.encode("utf-8"))
        os.fsync(file_fd)
        if before is None:
            os.fsync(dir_fd)
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        os.close(dir_fd)


def _temp_name(target_name: str) -> str:
    prefix = target_name[:180] if len(target_name) > 180 else target_name
    return f".{prefix}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"


def _write_all_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    workspace: Path | None = None,
    mode: int | None = None,
    expected_base_sha256: str | None = None,
    expect_missing: bool = False,
    create_parents: bool = False,
    transaction: WriteTransaction | None = None,
    max_preimage_bytes: int = 10 * 1024 * 1024,
    expected_identity: tuple[int, int, int] | None = None,
) -> WriteReceipt:
    """Atomically write `data` to `path` via O_EXCL temp + fsync + replace + fsync(dir).

    When `workspace` is provided, `path` must be relative to `workspace` (or inside it) and is
    traversed step-by-step from `workspace` using `dir_fd` + `O_NOFOLLOW` + `st_nlink == 1` + `st_dev`.
    """
    if workspace is not None:
        ws = Path(workspace)
        p = Path(path)
        rel = p.relative_to(ws) if p.is_absolute() else p
        parts = _validate_rel_parts(rel)
        root_dir = ws
        target_path = ws.joinpath(*parts)
    else:
        target_path = Path(path)
        if not target_path.parent.exists() and create_parents:
            target_path.parent.mkdir(parents=True, exist_ok=True)
        root_dir = target_path.parent
        parts = (target_path.name,)

    parent_fd, root_dev = _open_dir_chain(root_dir, parts[:-1], create_parents=create_parents)
    name = parts[-1]
    tmp_name = _temp_name(name)
    tmp_fd = -1
    tmp_created = False
    try:
        existing_base_sha: str | None = None
        existing_mode: int | None = None
        preimage: bytes | None = None
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        created = st is None
        if st is not None:
            _check_regular_stat(st, root_dev)
            if expect_missing:
                raise ConflictError(f"конфликт записи {target_path}: файл уже существует")
            existing_mode = stat.S_IMODE(st.st_mode)
            rfd = os.open(name, _READ_FLAGS | os.O_NONBLOCK, dir_fd=parent_fd)
            with os.fdopen(rfd, "rb") as stream:
                opened = os.fstat(rfd)
                _check_regular_stat(opened, root_dev)
                if file_identity(st) != file_identity(opened):
                    raise ConflictError(f"файл изменился при открытии: {target_path}")
                if transaction is None:
                    existing_base_sha = hashlib.file_digest(stream, "sha256").hexdigest()
                else:
                    if opened.st_size > max_preimage_bytes:
                        raise ToolError("file preimage exceeds the write journal quota")
                    preimage = stream.read(max_preimage_bytes + 1)
                    if len(preimage) > max_preimage_bytes:
                        raise ToolError("file preimage exceeds the write journal quota")
                    existing_base_sha = sha256_bytes(preimage)
        if ((expected_base_sha256 is not None and existing_base_sha != expected_base_sha256)
                or (expected_identity is not None and (st is None or file_identity(st) != expected_identity))):
            raise ConflictError(f"файл изменился перед записью: {target_path}")

        final_mode = mode if mode is not None else (existing_mode if existing_mode is not None else 0o600)
        if transaction is not None:
            assert_disk_space(parent_fd, len(data), inodes=1)
        work = (transaction("/".join(parts), preimage, existing_mode, data, final_mode,
                            file_identity(st) if st is not None else None)
                if transaction is not None else nullcontext())
        with work:
            tmp_fd = os.open(tmp_name, _WRITE_FLAGS, 0o600, dir_fd=parent_fd)
            tmp_created = True
            _write_all_fd(tmp_fd, data)
            os.fchmod(tmp_fd, final_mode)
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1

            # Verify the pinned parent is still reachable through the workspace, and
            # reject a changed preimage immediately before our publication syscall.
            if transaction is not None or expected_base_sha256 is not None or expect_missing:
                _check_parent(root_dir, parts[:-1], parent_fd)
            if created and (expect_missing or transaction is not None):
                try:
                    os.link(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
                except FileExistsError as exc:
                    raise ConflictError(f"конфликт записи {target_path}: файл уже существует") from exc
                os.unlink(tmp_name, dir_fd=parent_fd)
            else:
                if transaction is not None or expected_base_sha256 is not None or expected_identity is not None:
                    try:
                        latest = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError as exc:
                        raise ConflictError(f"файл исчез перед записью: {target_path}") from exc
                    if st is None or file_identity(st) != file_identity(latest):
                        raise ConflictError(f"файл изменился перед записью: {target_path}")
                os.replace(tmp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            tmp_created = False
            os.fsync(parent_fd)
        return WriteReceipt(
            path=target_path,
            created=created,
            base_sha256=existing_base_sha,
            result_sha256=sha256_bytes(data),
            mode=final_mode,
        )
    except ToolError:
        raise
    except OSError as exc:
        raise ToolError(f"не записать {target_path}: {type(exc).__name__}") from exc
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_created:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
        os.close(parent_fd)


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    workspace: Path | None = None,
    mode: int | None = None,
    expected_base_sha256: str | None = None,
    create_parents: bool = False,
) -> WriteReceipt:
    return atomic_write_bytes(
        path,
        text.encode(encoding),
        workspace=workspace,
        mode=mode,
        expected_base_sha256=expected_base_sha256,
        create_parents=create_parents,
    )


def safe_unlink(
    workspace: Path, rel_path: str | Path, *, expected_sha256: str | None = None,
    expected_identity: tuple[int, int, int] | None = None,
) -> bool:
    """Unlink a regular file via dir_fd, optionally rechecking its reviewed content."""
    parts = _validate_rel_parts(rel_path)
    parent_fd, root_dev = _open_dir_chain(workspace, parts[:-1], create_parents=False)
    name = parts[-1]
    try:
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        _check_regular_stat(st, root_dev)
        if expected_identity is not None and file_identity(st) != expected_identity:
            raise ConflictError(f"file changed before deletion: {rel_path}")
        _check_parent(workspace, parts[:-1], parent_fd)
        if expected_sha256 is not None:
            rfd = os.open(name, _READ_FLAGS | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                opened = os.fstat(rfd)
                _check_regular_stat(opened, root_dev)
                with os.fdopen(os.dup(rfd), "rb") as stream:
                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if ((st.st_ino, st.st_ctime_ns) != (opened.st_ino, opened.st_ctime_ns)
                        or (opened.st_ino, opened.st_ctime_ns) != (current.st_ino, current.st_ctime_ns)
                        or digest != expected_sha256):
                    raise ConflictError(f"файл изменился перед удалением: {rel_path}")
            finally:
                os.close(rfd)
        os.unlink(name, dir_fd=parent_fd)
        os.fsync(parent_fd)
        return True
    finally:
        os.close(parent_fd)
