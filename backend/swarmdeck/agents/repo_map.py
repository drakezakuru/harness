"""Карта репозитория для агента: файлы, символы (класс/функция) и размеры; поиск по имени символа.

Карта заменяет чтение всего дерева: агент получает компактный список и точечные чтения.
Снимок кэшируется по наборам (путь, mtime_ns, размер) — изменение любого файла
пересобирает карту, неизменное дерево отдаёт прошлый результат без повторного AST-разбора.
"""

from __future__ import annotations

import ast
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".aci-bash", "dist", "build",
})
DEFAULT_MAX_FILES = 20_000
DEFAULT_MAX_FILE_BYTES = 2_000_000


@dataclass(frozen=True)
class Symbol:
    name: str
    kind: str
    line: int

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "line": self.line}


@dataclass(frozen=True)
class FileEntry:
    path: str
    size: int
    symbols: tuple[Symbol, ...]
    parse_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "symbols": [symbol.to_dict() for symbol in self.symbols],
            "parse_error": self.parse_error,
        }


@dataclass(frozen=True)
class RepoMap:
    root: str
    files: tuple[FileEntry, ...]
    generation: int
    scanned: int
    skipped: int

    @property
    def symbol_count(self) -> int:
        return sum(len(entry.symbols) for entry in self.files)

    def search(self, name: str, *, limit: int = 50) -> tuple[dict[str, Any], ...]:
        needle = name.strip().lower()
        if not needle:
            return ()
        found: list[dict[str, Any]] = []
        for entry in self.files:
            for symbol in entry.symbols:
                if needle in symbol.name.lower():
                    found.append({
                        "path": entry.path, "line": symbol.line, "kind": symbol.kind, "name": symbol.name,
                    })
                    if len(found) >= limit:
                        return tuple(found)
        return tuple(found)

    def render(self, *, max_chars: int = 20_000, query: str = "", path_prefix: str = "") -> str:
        """Ограниченное представление карты: заголовок + строки; хвост помечает скрытое."""
        budget = max(128, max_chars)
        if query.strip():
            matches = self.search(query, limit=budget // 32)
            lines = [f"ПОИСК {query!r}: совпадений={len(matches)}"]
            lines.extend(f"{m['path']}:{m['line']} {m['kind']} {m['name']}" for m in matches)
        else:
            selected = [entry for entry in self.files if entry.path.startswith(path_prefix)]
            lines = [
                f"КАРТА {self.root}: файлов={len(selected)} символов="
                f"{sum(len(e.symbols) for e in selected)} generation={self.generation}"
            ]
            lines.extend(
                f"{entry.path} ({entry.size}B): "
                + ", ".join(f"{symbol.kind}:{symbol.name}:{symbol.line}" for symbol in entry.symbols)
                + (f" [не разобран: {entry.parse_error}]" if entry.parse_error else "")
                for entry in selected
            )
        if len(lines) == 1:
            lines.append("(нет записей)")
        marker_budget = min(160, max(32, budget // 8))
        used = 0
        out: list[str] = []
        for line in lines:
            if used + len(line) + 1 > budget - marker_budget:
                break
            out.append(line)
            used += len(line) + 1
        if len(out) < len(lines):
            out.append(f"… обрезано {len(lines) - len(out)} строк; уточни query или path_prefix"[:marker_budget])
        return "\n".join(out)[:budget]

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "generation": self.generation,
            "files": [entry.to_dict() for entry in self.files],
            "scanned": self.scanned,
            "skipped": self.skipped,
            "symbol_count": self.symbol_count,
        }


class _Collector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.symbols: list[Symbol] = []
        self._classes = 0

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.symbols.append(Symbol(node.name, "class", node.lineno))
        self._classes += 1
        self.generic_visit(node)
        self._classes -= 1

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.symbols.append(Symbol(node.name, "method" if self._classes else "function", node.lineno))
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef


class RepoMapCache:
    """Кэш карты по mtime: дешёвая проверка дерева перед дорогим AST-разбором."""

    def __init__(self, *, max_files: int = DEFAULT_MAX_FILES, max_file_bytes: int = DEFAULT_MAX_FILE_BYTES) -> None:
        self._max_files, self._max_file_bytes = max_files, max_file_bytes
        self._map: RepoMap | None = None
        self._fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self._generation = 0
        self.hits = 0
        self.rebuilds = 0

    def _scan(self, root: Path) -> tuple[tuple[tuple[str, int, int], ...], tuple[tuple[str, Path], ...], int]:
        entries: list[tuple[str, int, int]] = []
        paths: list[tuple[str, Path]] = []
        skipped = 0
        for current, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = sorted(
                d for d in dirs if d not in SKIP_DIRS and not (Path(current) / d).is_symlink()
            )
            for name in sorted(files):
                candidate = Path(current) / name
                if not name.endswith(".py") or candidate.is_symlink():
                    continue
                try:
                    info = candidate.stat(follow_symlinks=False)
                except OSError:
                    skipped += 1
                    continue
                if not stat.S_ISREG(info.st_mode):
                    skipped += 1
                    continue
                rel = candidate.relative_to(root).as_posix()
                entries.append((rel, info.st_mtime_ns, info.st_size))
                paths.append((rel, candidate))
                if len(paths) >= self._max_files:
                    return tuple(entries), tuple(paths), skipped
        return tuple(entries), tuple(paths), skipped

    def get(self, root: str | Path) -> RepoMap:
        base = Path(root).resolve()
        if not base.is_dir():
            raise ValueError(f"каталог не найден: {root}")
        fingerprint, paths, skipped = self._scan(base)
        if self._map is not None and fingerprint == self._fingerprint:
            self.hits += 1
            return self._map
        files: list[FileEntry] = []
        skipped += max(0, len(paths) - self._max_files)
        for rel, path in paths:
            size = path.stat().st_size
            if size > self._max_file_bytes:
                files.append(FileEntry(rel, size, (), "file_too_large"))
                continue
            try:
                source = path.read_bytes().decode("utf-8", "replace")
                collector = _Collector()
                collector.visit(ast.parse(source, filename=rel))
                symbols = tuple(sorted(collector.symbols, key=lambda item: (item.line, item.name)))
                files.append(FileEntry(rel, size, symbols))
            except (OSError, SyntaxError, ValueError, RecursionError) as exc:
                files.append(FileEntry(rel, size, (), f"{type(exc).__name__}: {str(exc)[:120]}"))
        self._generation += 1
        self._map = RepoMap(str(base), tuple(files), self._generation, len(paths), skipped)
        self._fingerprint = fingerprint
        self.rebuilds += 1
        return self._map


__all__ = [
    "DEFAULT_MAX_FILES", "DEFAULT_MAX_FILE_BYTES", "SKIP_DIRS", "FileEntry", "RepoMap", "RepoMapCache", "Symbol",
]
