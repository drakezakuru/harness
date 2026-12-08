"""Server tool boundary (B2/B3/B10/B28/B31/B37/B38), not a process sandbox.

All model-controlled filesystem operations use an owned root descriptor. Directory
components are opened relative to descriptors with O_NOFOLLOW; files must be
single-link regular files on the root device. Writes replace a private new inode,
never truncate an existing inode. Concurrent privileged mount/rename attackers
are outside this tool-only boundary; workers must not share a mutable work tree
with untrusted host processes.
"""
from __future__ import annotations

import fnmatch
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

from harness.secret_paths import is_secret_path, is_vcs_or_config_path

MAX_FILE_BYTES = 1 << 20
MAX_OUTPUT_CHARS = 8000
MAX_ENTRIES = 4096
MAX_DEPTH = 32
MAX_PATH = 4096
MAX_PATTERN = 256


class HarnessToolDenied(RuntimeError):
    """Short code only: never expose OS exception paths or file contents."""


def unavailable() -> None:
    raise HarnessToolDenied("server_tool_unavailable")


def _parts(path: str, *, directory: bool = False) -> tuple[str, ...]:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH or "\x00" in path or "\\" in path:
        raise HarnessToolDenied("invalid_path")
    if directory and path == ".":
        return ()
    parts = tuple(path.split("/"))
    if len(parts) > MAX_DEPTH or any(p in ("", ".", "..") or ":" in p for p in parts):
        raise HarnessToolDenied("invalid_path")
    if is_secret_path(path) or is_vcs_or_config_path(path):
        raise HarnessToolDenied("protected_path")
    return parts


def _integer(value: int, maximum: int) -> None:
    if type(value) is not int or not 0 <= value <= maximum:
        raise HarnessToolDenied("invalid_range")


class WorkspaceTools:
    """Owns a descriptor until close(); callers must keep it alive for all loops."""

    def __init__(self, root: Path) -> None:
        self._fd = -1
        if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")):
            raise HarnessToolDenied("unsupported_platform")
        self._dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        # Trusted runtime path may be absolute, model paths never are. Walk even
        # its ancestors without following symlinks, rather than resolve-then-open.
        root = Path(os.path.abspath(root))
        fd = os.open("/", self._dir_flags)
        try:
            for part in root.parts[1:]:
                nxt = os.open(part, self._dir_flags, dir_fd=fd)
                os.close(fd)
                fd = nxt
            self._dev = os.fstat(fd).st_dev
            self._fd, fd = fd, -1
        except OSError:
            raise HarnessToolDenied("unsafe_root") from None
        finally:
            if fd >= 0:
                os.close(fd)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _check(self, info: os.stat_result, *, directory: bool = False) -> None:
        kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
        if not kind or info.st_dev != self._dev or (not directory and info.st_nlink != 1):
            raise HarnessToolDenied("unsafe_entry")

    @contextmanager
    def _directory(self, parts: tuple[str, ...], *, create: bool = False):
        fd = -1
        try:
            if self._fd < 0:
                raise HarnessToolDenied("workspace_closed")
            fd = os.dup(self._fd)
            for part in parts:
                try:
                    nxt = os.open(part, self._dir_flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    self._space(fd, 0)
                    os.mkdir(part, 0o700, dir_fd=fd)
                    nxt = os.open(part, self._dir_flags, dir_fd=fd)
                try:
                    self._check(os.fstat(nxt), directory=True)
                except BaseException:
                    os.close(nxt)
                    raise
                os.close(fd)
                fd = nxt
            yield fd
        except OSError:
            raise HarnessToolDenied("unsafe_or_missing_entry") from None
        finally:
            if fd >= 0:
                os.close(fd)

    def _space(self, fd: int, size: int) -> None:
        info = os.fstatvfs(fd)
        if info.f_bavail * info.f_frsize < size + 4096 or info.f_favail < 2:
            raise HarnessToolDenied("insufficient_space")

    def _regular(self, parent: int, name: str) -> int:
        # lstat first also avoids opening device nodes; fstat checks the opened
        # object after any substitution. O_NONBLOCK prevents FIFO blocking.
        before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        self._check(before)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        try:
            after = os.fstat(fd)
            self._check(after)
            if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino):
                raise HarnessToolDenied("entry_changed")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        parts = _parts(path)
        _integer(offset, MAX_FILE_BYTES)
        if limit is not None:
            _integer(limit, MAX_FILE_BYTES)
        by_line = start_line is not None or end_line is not None
        if by_line:
            if offset or limit is not None:
                raise HarnessToolDenied("mixed_read_ranges")
            for bound in (start_line, end_line):
                if bound is not None and (type(bound) is not int or bound < 1):
                    raise HarnessToolDenied("invalid_line_number")
            if end_line is not None and end_line < (start_line or 1):
                raise HarnessToolDenied("invalid_line_range")
        text = self._read_text(parts)
        if by_line:
            text = "".join(text.splitlines(keepends=True)[(start_line or 1) - 1:end_line])
        else:
            text = text[offset:None if limit is None else offset + limit]
        return self.output(text)

    def _read_text(self, parts: tuple[str, ...]) -> str:
        with self._directory(parts[:-1]) as parent:
            fd = self._regular(parent, parts[-1])
            try:
                before = os.fstat(fd)
                if before.st_size > MAX_FILE_BYTES:
                    raise HarnessToolDenied("file_too_large")
                raw = bytearray()
                while len(raw) <= MAX_FILE_BYTES:
                    chunk = os.read(fd, min(65536, MAX_FILE_BYTES + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
                after = os.fstat(fd)
                self._check(after)
                if len(raw) > MAX_FILE_BYTES:
                    raise HarnessToolDenied("file_too_large")
                if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                    raise HarnessToolDenied("entry_changed")
            finally:
                os.close(fd)
        return raw.decode("utf-8", errors="replace")

    @staticmethod
    def output(text: str) -> str:
        if len(text) <= MAX_OUTPUT_CHARS:
            return text
        marker = "\n[output truncated]"
        return text[:MAX_OUTPUT_CHARS - len(marker)] + marker

    def write(self, path: str, content: str) -> None:
        parts = _parts(path)
        if not isinstance(content, str) or len(content) > MAX_FILE_BYTES:
            raise HarnessToolDenied("file_too_large")
        raw = content.encode("utf-8")
        if len(raw) > MAX_FILE_BYTES:
            raise HarnessToolDenied("file_too_large")
        with self._directory(parts[:-1], create=True) as parent:
            def existing():
                try:
                    info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return None
                self._check(info)
                return info

            old = existing()
            self._space(parent, len(raw))
            temp = ".harness-write-" + secrets.token_hex(16)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
            try:
                view = memoryview(raw)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise HarnessToolDenied("write_failed")
                    view = view[written:]
                # Preserve ordinary executable bits, never setuid/setgid.
                if old is not None:
                    os.fchmod(fd, stat.S_IMODE(old.st_mode) & 0o777)
                os.fsync(fd)
                current = existing()
                if (None if old is None else (old.st_ino, old.st_mtime_ns, old.st_ctime_ns)) != (None if current is None else (current.st_ino, current.st_mtime_ns, current.st_ctime_ns)):
                    raise HarnessToolDenied("entry_changed")
                os.replace(temp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                os.close(fd)
                try:
                    os.unlink(temp, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def search_files(self, pattern: str, path: str = ".") -> str:
        parts = _parts(path, directory=True)
        if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN:
            raise HarnessToolDenied("invalid_pattern")
        _parts(pattern)  # glob syntax is allowed; path escape syntax is not
        hits = [rel for rel in self._search_paths(parts)
                if fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], pattern) or fnmatch.fnmatchcase(rel, pattern)]
        return self.output("\n".join(sorted(hits)) or "ничего не найдено")

    def grep(self, pattern: str, path: str = ".") -> str:
        from .secrets import redact_text

        if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN or "\n" in pattern or "\r" in pattern:
            raise HarnessToolDenied("invalid_pattern")
        hits: list[str] = []
        byte_count = 0
        parts = _parts(path, directory=True)
        try:
            with self._directory(parts[:-1]) as parent:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False) if parts else os.fstat(parent)
        except OSError:
            raise HarnessToolDenied("unsafe_entry") from None
        is_directory = stat.S_ISDIR(info.st_mode)
        self._check(info, directory=is_directory)
        paths = self._search_paths(parts, skip_unsafe=True) if is_directory else ("",)
        for rel in paths:
            file_parts = (*parts, *_parts(rel)) if rel else parts
            try:
                text = self._read_text(file_parts)
            except HarnessToolDenied as exc:
                if str(exc) == "file_too_large":
                    continue
                raise
            byte_count += len(text)
            if "\0" not in text:
                clean, _ = redact_text(text)
                for number, line in enumerate(clean.splitlines(), 1):
                    pos = line.find(pattern)
                    if pos >= 0:
                        hits.append(f"{'/'.join(file_parts)}:{number}:{line[max(0, pos - 120):pos + 420]}")
                    if len(hits) >= 100:
                        break
            if len(hits) >= 100 or byte_count >= 32 * 1024 * 1024:
                hits.append("[достигнут предел поиска]")
                break
        body, _ = redact_text("\n".join(hits) or "ничего не найдено")
        return self.output(body)

    def _search_paths(self, parts: tuple[str, ...], *, skip_unsafe: bool = False):
        count = 0

        def visit(fd: int, prefix: str, depth: int):
            nonlocal count
            if depth > MAX_DEPTH:
                raise HarnessToolDenied("search_limit")
            with os.scandir(fd) as entries:
                for entry in entries:
                    count += 1
                    if count > MAX_ENTRIES:
                        raise HarnessToolDenied("search_limit")
                    rel = prefix + entry.name
                    try:
                        _parts("/".join((*parts, rel)))
                        info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                        is_directory = stat.S_ISDIR(info.st_mode)
                        self._check(info, directory=is_directory)
                    except (HarnessToolDenied, OSError):
                        if skip_unsafe:
                            continue
                        raise
                    if is_directory:
                        child = os.open(entry.name, self._dir_flags, dir_fd=fd)
                        try:
                            opened = os.fstat(child)
                            self._check(opened, directory=True)
                            if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                raise HarnessToolDenied("entry_changed")
                            yield from visit(child, rel + "/", depth + 1)
                        finally:
                            os.close(child)
                    else:
                        yield rel

        with self._directory(parts) as fd:
            yield from visit(fd, "", len(parts))
