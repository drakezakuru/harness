"""B9 / OPS-04: ложится ли патч на текущую заготовку (`seed:<имя>`) без конфликтов. Только чтение файлов заготовки, ничего не запускает.

Устаревшая база (заготовку обновили после работы кодера) даёт `conflict`: принять такой патч нельзя, пока владелец не получит свежий.
Нет каталога заготовок или база не `seed:*` — `unknown` (не проверено), а не «чисто»."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_NAME = re.compile(r"^seed:([a-z0-9][a-z0-9._-]{0,63})$")
MAX_BASE_FILE_BYTES = 2 * 1024 * 1024


@dataclass
class _Hunk:
    start: int
    old: list[str] = field(default_factory=list)
    new: list[str] = field(default_factory=list)


@dataclass
class _File:
    old_path: str
    new_path: str
    hunks: list[_Hunk] = field(default_factory=list)


def _path(raw: str) -> str:
    raw = raw.split("\t", 1)[0].strip()
    return raw if raw == "/dev/null" else (raw[2:] if raw.startswith(("a/", "b/")) else raw)


def _parse(diff: str) -> list[_File]:
    files: list[_File] = []
    old_path = ""
    old_left = new_left = 0
    hunk: _Hunk | None = None
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                new_left -= 1
                hunk.new.append(line[1:])  # type: ignore[union-attr]
            elif line.startswith("-"):
                old_left -= 1
                hunk.old.append(line[1:])  # type: ignore[union-attr]
            elif line.startswith("\\"):
                pass
            else:
                old_left -= 1
                new_left -= 1
                hunk.old.append(line[1:])  # type: ignore[union-attr]
                hunk.new.append(line[1:])  # type: ignore[union-attr]
            continue
        if line.startswith("--- "):
            old_path = _path(line[4:])
        elif line.startswith("+++ "):
            files.append(_File(old_path, _path(line[4:])))
        elif (match := _HUNK.match(line)) is not None and files:
            hunk = _Hunk(int(match.group(1)))
            files[-1].hunks.append(hunk)
            old_left = int(match.group(2) if match.group(2) is not None else 1)
            new_left = int(match.group(3) if match.group(3) is not None else 1)
    return files


def _creates_file(item: _File) -> bool:
    """`diff -ruN` помечает новый файл не `/dev/null`, а пустой «старой» стороной: единственный hunk `-0,0`."""
    return len(item.hunks) == 1 and item.hunks[0].start == 0 and not item.hunks[0].old


def parse_files(diff: str) -> list[_File]:
    return _parse(diff)


def _read(root: Path, relative: str) -> list[str] | None:
    target = root / relative
    try:
        if target.is_symlink() or not target.is_file() or target.stat().st_size > MAX_BASE_FILE_BYTES:
            return None
        if root.resolve(strict=True) not in target.resolve(strict=True).parents:
            return None
        return target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def _hunks_apply(lines: list[str], hunks: list[_Hunk]) -> bool:
    cursor = 0
    for hunk in hunks:
        block = hunk.old
        if not block:  # чистая вставка без контекста: нужна только допустимая позиция
            if not 0 <= hunk.start <= len(lines) + 1:
                return False
            continue
        positions = [i for i in range(cursor, len(lines) - len(block) + 1) if lines[i : i + len(block)] == block]
        if not positions:
            return False
        at = min(positions, key=lambda i: abs(i - (hunk.start - 1)))
        cursor = at + len(block)
    return True


def apply_hunks(lines: list[str], hunks: list[_Hunk]) -> list[str] | None:
    """Результат наложения в памяти (те же правила поиска места, что у `_hunks_apply`); `None`, если патч не ложится."""
    out: list[str] = []
    cursor = 0
    for hunk in hunks:
        block = hunk.old
        if not block:  # чистая вставка: после строки `start` (0 — в начало файла)
            at = hunk.start
            if not cursor <= at <= len(lines):
                return None
        else:
            positions = [i for i in range(cursor, len(lines) - len(block) + 1) if lines[i : i + len(block)] == block]
            if not positions:
                return None
            at = min(positions, key=lambda i: abs(i - (hunk.start - 1)))
        out.extend(lines[cursor:at])
        out.extend(hunk.new)
        cursor = at + len(block)
    out.extend(lines[cursor:])
    return out


def patched_files(diff: str, base_label: str, seeds_root: Path | None) -> list[dict[str, Any]] | None:
    """Файлы патча после наложения на заготовку: `{path, lines}`; удалённые — `lines=None`. `None`, если заготовку не проверить
    или патч не ложится. Только чтение заготовки, ничего не запускается."""
    match = _NAME.match(base_label)
    if seeds_root is None or match is None:
        return None
    root = seeds_root / match.group(1)
    if root.is_symlink() or not root.is_dir():
        return None
    result = []
    for item in _parse(diff):
        if item.old_path == "/dev/null" or _creates_file(item):
            if (root / item.new_path).exists():
                return None
            lines: list[str] = []
        else:
            lines = _read(root, item.old_path)
            if lines is None:
                return None
        patched = apply_hunks(lines, item.hunks)
        if patched is None:
            return None
        result.append({"path": item.new_path if item.new_path != "/dev/null" else item.old_path, "lines": None if item.new_path == "/dev/null" else patched})
    return result


def check_against_seed(diff: str, base_label: str, seeds_root: Path | None) -> dict[str, Any]:
    unknown: dict[str, Any] = {"state": "unknown", "files": []}
    match = _NAME.match(base_label)
    if seeds_root is None or match is None:
        return unknown
    root = seeds_root / match.group(1)
    if root.is_symlink() or not root.is_dir():
        return unknown
    results = []
    for item in _parse(diff):
        if item.old_path == "/dev/null" or _creates_file(item):
            status = "exists" if (root / item.new_path).exists() else "ok"
        else:
            lines = _read(root, item.old_path)
            status = "missing" if lines is None else ("ok" if _hunks_apply(lines, item.hunks) else "conflict")
        results.append({"path": item.new_path if item.new_path != "/dev/null" else item.old_path, "status": status})
    state = "applies" if results and all(r["status"] == "ok" for r in results) else ("conflict" if results else "unknown")
    return {"state": state, "files": results}
