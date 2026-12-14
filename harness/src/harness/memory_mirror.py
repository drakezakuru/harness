"""Two-way Markdown mirror (`MEMORY.md`) and FTS5 search over the local memory store.

Export rewrites only the managed block; manual blocks and any text outside the
markers are preserved verbatim. Import is additive: it never deletes facts and
never touches manual rules.
"""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path

from .atomic_write import atomic_write_text
from .memory import Fact, MemoryDB
from .safety import redact

MANAGED_START = "<!-- sqwidix:managed:start -->"
MANAGED_END = "<!-- sqwidix:managed:end -->"
MANUAL_START = "<!-- sqwidix:manual:start -->"
MANUAL_END = "<!-- sqwidix:manual:end -->"
_MANAGED = re.compile(re.escape(MANAGED_START) + r"\n?(.*?)" + re.escape(MANAGED_END), re.S)
_DEFAULT_HEAD = "# Memory\n\n"


@dataclass(frozen=True)
class ImportResult:
    added: int
    skipped: int


def render_managed(facts: list[Fact] | tuple[Fact, ...]) -> str:
    lines = [f"- {' '.join(redact(f.text).split())}" for f in facts]
    return MANAGED_START + "\n" + "".join(ln + "\n" for ln in lines) + MANAGED_END


def _read_mirror(path: Path) -> str | None:
    if path.is_symlink():
        raise ValueError("MEMORY.md must not be a symbolic link")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError("MEMORY.md must be a regular file")
        return fh.read()


class MemoryMirror:
    def __init__(self, db: MemoryDB, user_id: str, path: str | Path) -> None:
        self.db, self.user_id, self.path = db, user_id, Path(path)

    def export(self) -> str:
        existing = _read_mirror(self.path) or ""
        block = render_managed(self.db.facts(self.user_id))
        if _MANAGED.search(existing):
            text = _MANAGED.sub(lambda _m: block, existing, count=1)
        elif existing:
            text = existing.rstrip("\n") + "\n\n" + block + "\n"
        else:
            text = _DEFAULT_HEAD + block + "\n\n" + MANUAL_START + "\n" + MANUAL_END + "\n"
        atomic_write_text(self.path.absolute(), text, mode=0o600, create_parents=True)
        return text

    def import_additive(self) -> ImportResult:
        existing = _read_mirror(self.path)
        if existing is None:
            return ImportResult(0, 0)
        m = _MANAGED.search(existing)
        if m is None:
            return ImportResult(0, 0)
        added = skipped = 0
        for line in m.group(1).splitlines():
            if not line.startswith("- "):
                continue
            text = redact(line[2:]).strip()
            if len(text) < 2:
                skipped += 1
                continue
            if self.db.add_fact(self.user_id, text, source="mirror").new:
                added += 1
            else:
                skipped += 1
        return ImportResult(added, skipped)


class MemorySearch:
    """FTS5 search over facts; falls back to LIKE when FTS5 is unavailable."""

    def __init__(self, db: MemoryDB, user_id: str, *, force_like: bool = False) -> None:
        self.db, self.user_id = db, user_id
        self.fts = False if force_like else self._init_fts()

    def _init_fts(self) -> bool:
        try:
            with self.db.locked() as conn:
                conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fact_fts USING fts5("
                    "text, fact_id UNINDEXED, user_id UNINDEXED)"
                )
            return True
        except sqlite3.Error:
            return False

    def _reindex(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM memory_fact_fts")
        conn.execute(
            "INSERT INTO memory_fact_fts (text, fact_id, user_id) "
            "SELECT text, id, user_id FROM memory_fact"
        )

    def search(self, query: str, *, limit: int = 20) -> tuple[Fact, ...]:
        if limit < 1:
            raise ValueError("limit must be positive")
        terms = re.findall(r"\w+", query, re.UNICODE)
        if not terms:
            return ()
        ids: list[int] = []
        with self.db.locked() as conn:
            if self.fts:
                try:
                    with self.db.write_transaction():
                        self._reindex(conn)
                    match = " ".join('"' + t + '"' for t in terms)
                    rows = conn.execute(
                        "SELECT fact_id FROM memory_fact_fts WHERE memory_fact_fts MATCH ? "
                        "AND user_id = ? ORDER BY rank LIMIT ?", (match, self.user_id, limit),
                    ).fetchall()
                    ids = [int(r[0]) for r in rows]
                except sqlite3.Error:
                    self.fts = False
            if not self.fts:
                clause = " AND ".join("text LIKE ? ESCAPE '\\'" for _ in terms)
                args = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in terms]
                rows = conn.execute(
                    f"SELECT id FROM memory_fact WHERE user_id = ? AND {clause} ORDER BY id LIMIT ?",
                    (self.user_id, *args, limit),
                ).fetchall()
                ids = [int(r[0]) for r in rows]
            by_id = {}
            for i in ids:
                row = conn.execute("SELECT * FROM memory_fact WHERE id = ?", (i,)).fetchone()
                if row is not None:
                    by_id[i] = MemoryDB._fact(row)
        return tuple(by_id[i] for i in ids if i in by_id)
