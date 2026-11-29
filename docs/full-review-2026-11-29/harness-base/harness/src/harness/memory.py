"""Persistent memory харнесса: профиль пользователя и выученные факты в локальном SQLite.

Факты и профиль рендерятся в скрытый системный промпт на каждом ходу; обновляет их
`MemorySkill` из взаимодействий. Хранилище не требует внешних зависимостей: SQLite из stdlib.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from harness.safety import redact

DEFAULT_DB_NAME = "memory.sqlite3"

_WORD = re.compile(r"[^\w]+", re.UNICODE)
_FACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)запомни\s*(?:что\s*)?([^.!?\n]{2,200})"), "факт"),
    (re.compile(r"(?i)помни\s*что\s*([^.!?\n]{2,200})"), "факт"),
    (re.compile(r"(?i)я\s+предпочитаю\s+([^.!?\n]{2,200})"), "предпочитает"),
    (re.compile(r"(?i)я\s+(?:люблю|нравится)\s+([^.!?\n]{2,200})"), "нравится"),
    (re.compile(r"(?i)я\s+использую\s+([^.!?\n]{2,200})"), "использует"),
    (re.compile(r"(?i)я\s+работаю\s+(?:над|с)\s+([^.!?\n]{2,200})"), "работает"),
    (re.compile(r"(?i)мой\s+стек\s*[:—-]?\s*([^.!?\n]{2,200})"), "стек"),
    (re.compile(r"(?i)remember\s+(?:that\s+)?([^.!?\n]{2,200})"), "факт"),
    (re.compile(r"(?i)i\s+prefer\s+([^.!?\n]{2,200})"), "предпочитает"),
    (re.compile(r"(?i)i\s+(?:use|work\s+(?:on|with))\s+([^.!?\n]{2,200})"), "использует"),
    (re.compile(r"(?i)my\s+stack\s+is\s+([^.!?\n]{2,200})"), "стек"),
)
_PROFILE_PATTERN = re.compile(
    r"(?i)(?:профиль|profile)\s*:\s*([a-zA-Z_][a-zA-Z0-9_-]*)\s*=\s*([^.!?;\n]{1,120})"
)
_NAME_PATTERN = re.compile(r"(?i)(?:меня\s+зовут|call\s+me)\s+([^.!?\n]{2,60})")


class MemoryError(ValueError):
    """Ошибка хранилища памяти."""


@dataclass(frozen=True)
class Fact:
    id: int
    user_id: str
    text: str
    source: str
    confidence: float
    created_at: float
    hits: int = 0
    new: bool = False


@dataclass(frozen=True)
class Observation:
    facts: tuple[Fact, ...]
    profile: dict[str, str]
    new_interaction: bool
    new_facts: tuple[Fact, ...] = ()


def normalize(text: str) -> str:
    """Каноническое представление факта для дедупликации."""
    return " ".join(_WORD.sub(" ", text.lower()).split())


def extract_facts(text: str) -> tuple[str, ...]:
    """Детерминированное извлечение устойчивых утверждений из текста без вызова модели."""
    found: list[str] = []
    for pattern, label in _FACT_PATTERNS:
        for match in pattern.finditer(text):
            value = match.group(1).strip(" \t:-—")
            if not value or len(value) < 2:
                continue
            fact = f"{label}: {value}"
            if fact not in found:
                found.append(fact)
    return tuple(found)


def extract_profile(text: str) -> dict[str, str]:
    """Явные поля профиля и имя пользователя из текста interactions."""
    out: dict[str, str] = {}
    for match in _PROFILE_PATTERN.finditer(text):
        out[match.group(1).lower()] = match.group(2).strip()
    for match in _NAME_PATTERN.finditer(text):
        out.setdefault("name", match.group(1).strip())
    return out


class MemoryDB:
    """Один локальный SQLite-файл на пользовательскую память, с блокировкой и WAL."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._schema()

    def _schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_profile (
                    user_id TEXT NOT NULL,
                    field_key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (user_id, field_key)
                );
                CREATE TABLE IF NOT EXISTS memory_fact (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    text TEXT NOT NULL,
                    norm TEXT NOT NULL,
                    source TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    created_at REAL NOT NULL,
                    hits INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (user_id, norm)
                );
                CREATE INDEX IF NOT EXISTS memory_fact_user ON memory_fact (user_id, created_at);
                CREATE TABLE IF NOT EXISTS memory_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    @contextmanager
    def locked(self) -> Iterator[sqlite3.Connection]:
        """Общий доступ к соединению: вызывающий держит ту же блокировку, что и хранилище."""
        with self._lock:
            yield self._conn

    @contextmanager
    def write_transaction(self) -> Iterator[None]:
        """Serialize read-modify-write operations across SQLite connections."""
        with self.locked() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def set_profile(self, user_id: str, key: str, value: str) -> bool:
        """Записать поле профиля; повтор того же значения ничего не меняет."""
        if not user_id.strip() or not key.strip() or not value.strip():
            raise MemoryError("user_id, ключ и значение профиля не могут быть пустыми")
        now = self._clock()
        with self._lock:
            cur = self._conn.execute(
                """INSERT INTO memory_profile (user_id, field_key, value, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, field_key) DO UPDATE SET
                       value = excluded.value, updated_at = excluded.updated_at
                   WHERE memory_profile.value != excluded.value""",
                (user_id, key, value, now),
            )
            return cur.rowcount > 0

    def profile(self, user_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT field_key, value FROM memory_profile WHERE user_id = ? ORDER BY field_key", (user_id,)
            ).fetchall()
        return {str(row["field_key"]): str(row["value"]) for row in rows}

    def add_fact(
        self, user_id: str, text: str, *, source: str = "interaction", confidence: float = 1.0
    ) -> Fact:
        """Добавить факт идемпотентно: один и тот же текст не создаёт дубликат."""
        clean = text.strip()
        if not user_id.strip() or len(clean) < 2:
            raise MemoryError("факт и user_id не могут быть пустыми")
        if not 0.0 < confidence <= 1.0:
            raise MemoryError("confidence должен быть в диапазоне (0, 1]")
        norm = normalize(clean)
        now = self._clock()
        with self._lock:
            inserted = self._conn.execute(
                """INSERT INTO memory_fact (user_id, text, norm, source, confidence, created_at)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, norm) DO NOTHING""",
                (user_id, clean, norm, source, confidence, now),
            ).rowcount > 0
            row = self._conn.execute(
                "SELECT * FROM memory_fact WHERE user_id = ? AND norm = ?", (user_id, norm)
            ).fetchone()
        if row is None:
            raise MemoryError("не удалось прочитать добавленный факт")
        return self._fact(row, new=inserted)

    @staticmethod
    def _fact(row: sqlite3.Row, *, new: bool = False) -> Fact:
        return Fact(
            id=int(row["id"]), user_id=str(row["user_id"]), text=str(row["text"]),
            source=str(row["source"]), confidence=float(row["confidence"]),
            created_at=float(row["created_at"]), hits=int(row["hits"]), new=new,
        )

    def facts(self, user_id: str, *, limit: int | None = None) -> tuple[Fact, ...]:
        sql = ("SELECT * FROM memory_fact WHERE user_id = ? "
               "ORDER BY confidence DESC, created_at ASC, id ASC")
        params: tuple[Any, ...] = (user_id,)
        if limit is not None:
            if limit < 1:
                raise MemoryError("limit должен быть положительным")
            sql += " LIMIT ?"
            params += (limit,)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return tuple(self._fact(row) for row in rows)

    def prune_facts(self, user_id: str, *, keep: int) -> int:
        """Удалить старые и менее уверенные факты сверх лимита; вернуть число удалённых."""
        if keep < 1:
            raise MemoryError("keep должен быть положительным")
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM memory_fact WHERE user_id = ? ORDER BY confidence ASC, created_at DESC, id DESC",
                (user_id,),
            ).fetchall()
            doomed = [int(row["id"]) for row in rows[: max(0, len(rows) - keep)]]
            for fact_id in doomed:
                self._conn.execute("DELETE FROM memory_fact WHERE id = ?", (fact_id,))
        return len(doomed)

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM memory_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def meta_set(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO memory_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def note_interaction(self, digest: str, *, now: float | None = None) -> bool:
        """Учесть новое взаимодействие; повтор того же текста (replay) не считается заново."""
        at = self._clock() if now is None else now
        with self._lock:
            if self.meta_get("last_interaction_digest") == digest:
                return False
            self.meta_set("last_interaction_digest", digest)
            self.meta_set("last_interaction_at", str(at))
            self.meta_set("interactions", str(int(self.meta_get("interactions", "0") or 0) + 1))
        return True

    def interactions(self) -> int:
        return int(self.meta_get("interactions", "0") or 0)


class MemorySkill:
    """Навык, который обновляет память из взаимодействий (profile + learned facts)."""

    def __init__(self, db: MemoryDB, user_id: str) -> None:
        if not user_id.strip():
            raise MemoryError("user_id не может быть пустым")
        self.db, self.user_id = db, user_id

    def observe(self, user_text: str, assistant_text: str = "") -> Observation:
        profile = {key: redact(f"{key}={value}").removeprefix(f"{key}=")
                   for key, value in extract_profile(redact(user_text)).items() if value}
        updated_profile = {key: value for key, value in profile.items()
                           if self.db.set_profile(self.user_id, key, value)}
        facts: list[Fact] = []
        new_facts: list[Fact] = []
        for text in (redact(user_text), redact(assistant_text)):
            for item in extract_facts(text):
                fact = self.db.add_fact(self.user_id, item, source="interaction")
                facts.append(fact)
                if fact.new:
                    new_facts.append(fact)
        digest = hashlib.sha256((user_text + "\n" + assistant_text).encode("utf-8")).hexdigest()
        new = self.db.note_interaction(digest)
        return Observation(tuple(facts), updated_profile, new, tuple(new_facts))
