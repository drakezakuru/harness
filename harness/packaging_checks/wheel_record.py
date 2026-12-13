# SPDX-License-Identifier: MIT
"""Offline consistency check for small, unsigned SHA-256 wheels, not provenance."""

import base64
import csv
import hashlib
import io
import os
import stat
import struct
import sys
import zipfile
import zlib


MAX_ARCHIVE = 4 * 1024 * 1024
MAX_MEMBERS = 2048
MAX_CONTENT = 16 * 1024 * 1024
MAX_RECORD = 256 * 1024


class Mismatch(Exception):
    """An inventory, length or digest did not match. Messages omit user data."""


def _inventory(archive):
    entries = archive.infolist()
    if len(entries) > MAX_MEMBERS or sum(i.file_size for i in entries) > MAX_CONTENT:
        raise ValueError("wheel exceeds inspection limits")
    if sum(i.compress_size for i in entries) > MAX_ARCHIVE:
        raise ValueError("invalid compressed total")
    seen = set()
    files = {}
    roots = set()
    for item in entries:
        name = item.filename
        path = name.removesuffix("/")
        if (item.orig_filename != name or "\\" in path or ":" in path
                or not path.isprintable() or any(p in {"", ".", ".."} for p in path.split("/"))):
            raise Mismatch("Invalid wheel member name.")
        if path in seen:
            raise Mismatch("Duplicate wheel member.")
        seen.add(path)
        if (item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or item.flag_bits & 1):
            raise ValueError("unsupported compression or encryption")
        kind = stat.S_IFMT(item.external_attr >> 16) if item.create_system == 3 else 0
        if kind and kind != (stat.S_IFDIR if item.is_dir() else stat.S_IFREG):
            raise ValueError("not a regular file or directory")
        if item.is_dir():
            if item.file_size:
                raise Mismatch("Directory with payload.")
            continue
        root = name.partition("/")[0]
        if root.endswith(".dist-info"):
            roots.add(root)
        files[name] = item

    if len(roots) != 1:
        raise Mismatch("Missing or ambiguous distribution directory.")
    root = roots.pop()
    record = root + "/RECORD"
    if record not in files or root == ".dist-info":
        raise Mismatch("Missing RECORD.")
    if len(files) == 1:
        raise Mismatch("No wheel payload.")
    if any(record + suffix in files for suffix in (".jws", ".p7s")):
        raise ValueError("legacy signatures outside this profile")
    if files[record].file_size > MAX_RECORD:
        raise ValueError("RECORD exceeds inspection limits")
    return files, record


def _check_rows(archive, files, record):
    manifest = archive.read(files[record]).decode("utf-8")
    rows = csv.reader(io.StringIO(manifest, newline=""), strict=True)
    pending = files.copy()
    for row in rows:
        if len(row) != 3:
            raise Mismatch("Expected three RECORD fields.")
        name, expected_hash, expected_size = row
        item = pending.pop(name, None)
        if item is None:
            raise Mismatch("Duplicate or unknown RECORD path.")
        if name == record:
            if expected_hash or expected_size:
                raise Mismatch("RECORD must not describe its own digest or length.")
            continue
        if expected_size != str(item.file_size):
            raise Mismatch("Incorrect RECORD length.")
        digest = hashlib.sha256()
        count = 0
        with archive.open(item) as member:
            while chunk := member.read(65536):
                count += len(chunk)
                digest.update(chunk)
        if count != item.file_size:
            raise Mismatch("Incomplete member.")
        encoded = base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode("ascii")
        if expected_hash != "sha256=" + encoded:
            raise Mismatch("Expected matching SHA-256 in RECORD.")
    if pending:
        raise Mismatch("Missing RECORD row.")
    return len(files) - 1


def verify(path):
    """Return the number of matching payloads; never extract or run wheel code."""
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError("expected a regular local file")
    # Cap the snapshot before ZipFile loads the central directory into memory.
    with open(path, "rb") as source:
        data = source.read(MAX_ARCHIVE + 1)
    if len(data) > MAX_ARCHIVE:
        raise ValueError("archive exceeds inspection limits")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files, record = _inventory(archive)
        return _check_rows(archive, files, record)


def main(paths):
    if len(paths) != 1:
        print("Usage: wheel_record.py <local.whl>", file=sys.stderr)
        return 2
    try:
        count = verify(paths[0])
    except Mismatch as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError, EOFError, csv.Error,
            zipfile.BadZipFile, zlib.error, struct.error, OverflowError):
        print("Unreadable, unsupported or oversized input; no result.", file=sys.stderr)
        return 2
    print(f"RECORD matches {count} files. Publisher authenticity not checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
