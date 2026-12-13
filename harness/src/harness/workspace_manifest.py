"""Canonical workspace manifest v1: the single pure implementation (client and server).

Wire form: a JSON array of ``{"path","size","sha256","mode"}`` objects.
Canonical bytes: UTF-8, ``ensure_ascii=False``, ``sort_keys=True``,
``separators=(",", ":")``, array sorted by path (code point order, which equals
UTF-8 byte order because lone surrogates are rejected). The digest is the
lower-case hex SHA-256 of exactly those bytes.

Fixed contract points:

* path: relative POSIX, unchanged by both NFC and NFKC normalisation (such paths
  are rejected, never silently rewritten); no empty, ``.`` or ``..`` component,
  no backslash, colon, NUL or control/format characters; at most 1024 bytes in
  total and 255 bytes per component. Exact duplicates and file/directory
  conflicts (``a`` together with ``a/b``) are rejected. Case-folding collisions
  are not detected here.
* size: ``int`` (not ``bool``), ``0 <= size <= 2**53 - 1``.
* sha256: 64 lower-case hex characters.
* mode: ``int`` (not ``bool``) holding permission bits only (``0 <= mode <= 0o777``).
* only regular files are described; directories are implied by paths.

The module uses only the standard library and imports neither the backend nor the
rest of the harness, so the server imports it as a local package dependency.
A manifest lists what the client claims to hold. It never proves that those
bytes are present on any server.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

MANIFEST_FORMAT = "manifest-v1"
LEGACY_MANIFEST_FORMAT = "legacy-path-size-sha256"
MODE_MASK = 0o777
MAX_PATH_BYTES = 1024
MAX_COMPONENT_BYTES = 255
MAX_SIZE = 2**53 - 1
MAX_ENTRIES = 20_000
KEYS = frozenset({"path", "size", "sha256", "mode"})

_SHA256 = re.compile(r"[0-9a-f]{64}")
_BAD_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


class ManifestError(ValueError):
    """Fail-closed manifest rejection. The message is a short code, never user input."""


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    size: int
    sha256: str
    mode: int

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256, "mode": self.mode}


def validate_path(path: object) -> str:
    if not isinstance(path, str) or not path:
        raise ManifestError("path_type")
    try:
        encoded = path.encode("utf-8", errors="strict")
    except UnicodeError:
        raise ManifestError("path_encoding") from None
    if len(encoded) > MAX_PATH_BYTES:
        raise ManifestError("path_too_long")
    if path != unicodedata.normalize("NFC", path) or path != unicodedata.normalize("NFKC", path):
        raise ManifestError("path_unicode_form")
    if path.startswith("/") or "\\" in path or ":" in path:
        raise ManifestError("path_form")
    if any(unicodedata.category(char) in _BAD_CATEGORIES for char in path):
        raise ManifestError("path_characters")
    for part in path.split("/"):
        if not part or part in {".", ".."}:
            raise ManifestError("path_component")
        if len(part.encode("utf-8")) > MAX_COMPONENT_BYTES:
            raise ManifestError("path_component_too_long")
    return path


def validate_sha256(value: object) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ManifestError("sha256")
    return value


def _strict_int(value: object, code: str, upper: int) -> int:
    if type(value) is not int or value < 0 or value > upper:
        raise ManifestError(code)
    return value


def make_entry(path: object, size: object, sha256: object, mode: object) -> ManifestEntry:
    return ManifestEntry(
        validate_path(path),
        _strict_int(size, "size", MAX_SIZE),
        validate_sha256(sha256),
        _strict_int(mode, "mode", MODE_MASK),
    )


def _coerce(item: object) -> ManifestEntry:
    if isinstance(item, ManifestEntry):
        return make_entry(item.path, item.size, item.sha256, item.mode)
    if isinstance(item, Mapping) and set(item) == KEYS:
        return make_entry(item["path"], item["size"], item["sha256"], item["mode"])
    raise ManifestError("entry_shape")


def parse_entries(items: Iterable[object]) -> tuple[ManifestEntry, ...]:
    """Validate entries and return them in canonical (path) order.

    Input order is irrelevant: permuting files never changes the result.
    """
    if isinstance(items, (str, bytes, Mapping)):
        raise ManifestError("manifest_shape")
    entries = sorted((_coerce(item) for item in items), key=lambda entry: entry.path)
    if len(entries) > MAX_ENTRIES:
        raise ManifestError("too_many_entries")
    for previous, current in pairwise(entries):
        if previous.path == current.path:
            raise ManifestError("duplicate_path")
    paths = {entry.path for entry in entries}
    for path in paths:
        parts = path.split("/")
        if any("/".join(parts[:index]) in paths for index in range(1, len(parts))):
            raise ManifestError("file_directory_conflict")
    return tuple(entries)


def canonical_bytes(entries: Iterable[object]) -> bytes:
    ordered = parse_entries(entries)
    return json.dumps(
        [entry.as_dict() for entry in ordered],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def manifest_digest(entries: Iterable[object]) -> str:
    return hashlib.sha256(canonical_bytes(entries)).hexdigest()


def digest_of_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def totals(entries: Sequence[ManifestEntry]) -> tuple[int, int]:
    """(files_count, total_bytes)."""
    return len(entries), sum(entry.size for entry in entries)


def parse_canonical_bytes(data: bytes) -> tuple[ManifestEntry, ...]:
    """Inverse of canonical_bytes; rejects anything that is not byte-identical canonical form."""
    try:
        items = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ManifestError("manifest_json") from None
    if not isinstance(items, list):
        raise ManifestError("manifest_shape")
    entries = parse_entries(items)
    if canonical_bytes(entries) != data:
        raise ManifestError("manifest_not_canonical")
    return entries


def hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1 << 16):
            digest.update(chunk)
    return digest.hexdigest()


def compute_entries(
    root: Path,
    files: Sequence[str],
    *,
    error_cls: type[Exception] = ManifestError,
) -> tuple[ManifestEntry, ...]:
    """Hash regular files under `root` into canonical manifest-v1 entries with TOCTOU checks."""
    import stat

    raw: list[ManifestEntry] = []
    for rel in sorted(files):
        target = root / rel
        try:
            info = target.lstat()
        except OSError:
            raise error_cls("workspace file disappeared during manifest hashing") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise error_cls("workspace file failed safety revalidation during hashing")
        digest = hash_file(target)
        try:
            after = target.lstat()
        except OSError:
            raise error_cls("workspace file disappeared during manifest hashing") from None
        if (after.st_size, after.st_mtime_ns, after.st_mode) != (info.st_size, info.st_mtime_ns, info.st_mode):
            raise error_cls("workspace file changed during manifest hashing")
        raw.append(ManifestEntry(rel, info.st_size, digest, stat.S_IMODE(info.st_mode)))
    try:
        return parse_entries(raw)
    except ManifestError as exc:
        raise error_cls(f"workspace manifest rejected: {exc}") from None


def register_payload(server_id: str, entries: Iterable[object]) -> dict[str, Any]:
    """Register command payload exactly as the server DTO expects it."""
    ordered = parse_entries(entries)
    count, total = totals(ordered)
    return {
        "server_id": server_id,
        "manifest_sha256": manifest_digest(ordered),
        "files_count": count,
        "total_bytes": total,
        "manifest": [entry.as_dict() for entry in ordered],
    }
