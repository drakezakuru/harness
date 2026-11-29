"""Процедурная память харнесса: курируемые/выученные навыки с индексом и загрузкой по запросу.

Навык — только текст в скрытом промпте. Он не регистрирует новые действия и не даёт_tools:
доступные агенту действия по-прежнему задаются таблицей `harness.actions.ACTIONS`.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass

from harness.memory import MemoryDB, MemoryError, normalize
from harness.safety import redact

_SLUG = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
_WORD = re.compile(r"[^\w]+", re.UNICODE)


@dataclass(frozen=True)
class _IndexEntry:
    slug: str
    title: str
    tags: tuple[str, ...]
    pinned: bool


def _task_words(task: str) -> set[str]:
    return {word for word in _WORD.split(normalize(task)) if len(word) >= 3}


@dataclass(frozen=True)
class Skill:
    """Одна процедурная память: короткое описание в индексе и полное тело по запросу."""

    slug: str
    title: str
    body: str
    tags: tuple[str, ...] = ()
    origin: str = "curated"
    version: int = 1
    updated_at: float = 0.0
    pinned: bool = False
    disabled: bool = False
    hits: int = 0

    def __post_init__(self) -> None:
        if not _SLUG.fullmatch(self.slug):
            raise MemoryError(f"некорректный slug навыка: {self.slug!r}")
        if not self.title.strip() or not self.body.strip():
            raise MemoryError("у навыка должны быть название и тело")
        if self.origin not in {"curated", "learned", "auto"}:
            raise MemoryError(f"неизвестный origin навыка: {self.origin!r}")
        if self.version < 1:
            raise MemoryError("версия навыка должна быть >= 1")

    def matches(self, task: str) -> int:
        """Детерминированная релевантность: slug и теги весят больше тела."""
        words = _task_words(task)
        if not words:
            return 0
        slug, tags, body = normalize(self.slug), normalize(" ".join(self.tags)), normalize(self.body)
        score = 3 * sum(w in slug for w in words)
        score += 3 * sum(w in tags for w in words)
        score += sum(w in body for w in words)
        return score + (10 if self.pinned else 0) if score else 0


def curated_defaults() -> tuple[Skill, ...]:
    """Базовые навыки: только инструкции, никаких новых инструментов."""
    return (
        Skill(
            "protocol-json",
            "Один JSON-объект за ход",
            "Отвечай ровно одним JSON-объектом с полями action и params. "
            "Не добавляй пояснений вне объекта и не выдумывай действия.",
            ("протокол", "json", "answer"),
        ),
        Skill(
            "evidence-first",
            "Проверка фактами",
            "Перед выводом проверь утверждение фактической командой или чтением файла. "
            "Если проверка не удалась — честно напиши FAIL в отчёте.",
            ("проверка", "тесты", "evidence", "отчёт"),
            pinned=True,
        ),
        Skill(
            "context-budget",
            "Бюджет контекста",
            "Большие наблюдения компактифицируй, оставляя первую строку и ссылку на полный transcript.",
            ("контекст", "бюджет", "память"),
        ),
    )


class SkillBook:
    """Хранилище навыков в том же SQLite-файле, что и память."""

    def __init__(self, db: MemoryDB, *, budget_chars: int = 2000, clock: Callable[[], float] = time.time,
                 user_id: str | None = None) -> None:
        if budget_chars < 1:
            raise MemoryError("бюджет навыков должен быть положительным")
        self.db, self.budget_chars, self._clock = db, budget_chars, clock
        self._prefix = "" if user_id is None else hashlib.sha256(user_id.encode()).hexdigest() + ":"
        self._schema()

    def _schema(self) -> None:
        with self.db.locked() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS skill (
                    slug TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    tags TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at REAL NOT NULL,
                    pinned INTEGER NOT NULL,
                    disabled INTEGER NOT NULL,
                    hits INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def _row(self, row: sqlite3.Row) -> Skill:
        return Skill(
            slug=str(row["slug"]).removeprefix(self._prefix), title=str(row["title"]), body=str(row["body"]),
            tags=tuple(json.loads(str(row["tags"]))), origin=str(row["origin"]),
            version=int(row["version"]), updated_at=float(row["updated_at"]),
            pinned=bool(row["pinned"]), disabled=bool(row["disabled"]), hits=int(row["hits"]),
        )

    def add(self, skill: Skill, *, now: float | None = None) -> Skill:
        """Идемпотентное добавление: то же содержимое не увеличивает версию."""
        at = self._clock() if now is None else now
        with self.db.locked() as conn:
            old_row = conn.execute(
                 "SELECT * FROM skill WHERE slug = ?", (self._prefix + skill.slug,)
            ).fetchone()
            if old_row is not None:
                old = self._row(old_row)
                if (old.title, old.body, old.tags, old.origin, old.pinned, old.disabled) == (
                    skill.title, skill.body, skill.tags, skill.origin, skill.pinned, skill.disabled
                ):
                    return old
                skill = Skill(
                    **{**skill.__dict__, "version": old.version + 1, "updated_at": at, "hits": old.hits}
                )
            else:
                skill = Skill(**{**skill.__dict__, "updated_at": at})
            conn.execute(
                """INSERT INTO skill (slug, title, body, tags, origin, version, updated_at, pinned, disabled, hits)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(slug) DO UPDATE SET
                       title = excluded.title, body = excluded.body, tags = excluded.tags,
                       origin = excluded.origin, version = excluded.version,
                       updated_at = excluded.updated_at, pinned = excluded.pinned,
                       disabled = excluded.disabled, hits = excluded.hits""",
                 (self._prefix + skill.slug, skill.title, skill.body, json.dumps(list(skill.tags), ensure_ascii=False),
                 skill.origin, skill.version, skill.updated_at, int(skill.pinned), int(skill.disabled), skill.hits),
            )
        return skill

    def get(self, slug: str, *, max_body_chars: int | None = None) -> Skill | None:
        sql = "SELECT * FROM skill WHERE slug = ?"
        params = (self._key(slug),)
        if max_body_chars is not None:
            sql += " AND NOT disabled AND length(body) <= ?"
            params += (max_body_chars,)
        with self.db.locked() as conn:
            row = conn.execute(sql, params).fetchone()
        return self._row(row) if row is not None else None

    def all(self) -> tuple[Skill, ...]:
        with self.db.locked() as conn:
            rows = conn.execute(
                "SELECT * FROM skill WHERE slug GLOB ? AND instr(slug, ':') = ? ORDER BY slug",
                (self._prefix + "*", len(self._prefix)),
            ).fetchall()
        return tuple(self._row(row) for row in rows)

    def remove(self, slug: str) -> bool:
        with self.db.locked() as conn:
            cur = conn.execute(
                "DELETE FROM skill WHERE slug = ?", (self._key(slug),)
            )
        return cur.rowcount > 0

    def note_use(self, slug: str, *, now: float | None = None) -> None:
        at = self._clock() if now is None else now
        key = self._key(slug)
        with self.db.locked() as conn:
            if conn.execute("UPDATE skill SET hits = hits + 1 WHERE slug = ?", (key,)).rowcount:
                self.db.meta_set("skill_used_at:" + key, str(at))

    def _key(self, slug: str) -> str:
        if not _SLUG.fullmatch(slug):
            raise MemoryError(f"некорректный slug навыка: {slug!r}")
        return self._prefix + slug

    def promote(self, slug: str, *, now: float | None = None) -> Skill | None:
        """Перевести выученный навык в курируемый; повтор ничего не меняет."""
        current = self.get(slug)
        if current is None or current.origin == "curated":
            return current
        return self.add(Skill(**{**current.__dict__, "origin": "curated"}), now=now)

    def index(self) -> tuple[str, ...]:
        """Компактный указатель: только slug, название и теги — без полного тела."""
        return self._index(self._catalog())

    def _catalog(self) -> tuple[_IndexEntry, ...]:
        with self.db.locked() as conn:
            rows = conn.execute(
                """SELECT slug, title, tags, pinned FROM skill
                   WHERE slug GLOB ? AND instr(slug, ':') = ? AND NOT disabled
                   ORDER BY pinned DESC, slug""",
                (self._prefix + "*", len(self._prefix)),
            ).fetchall()
        return tuple(_IndexEntry(row["slug"].removeprefix(self._prefix), row["title"],
                                 tuple(json.loads(row["tags"])), bool(row["pinned"]))
                     for row in rows)

    @staticmethod
    def _index(catalog: tuple[_IndexEntry, ...]) -> tuple[str, ...]:
        out = []
        for skill in catalog:
            tags = f" [{', '.join(skill.tags)}]" if skill.tags else ""
            out.append(f"- {skill.slug}: {skill.title}{tags}")
        return tuple(out)

    @staticmethod
    def _ranked(task: str, catalog: tuple[_IndexEntry, ...]) -> tuple[_IndexEntry, ...]:
        """Ранжировать по индексу, не загружая тела для поиска."""
        words = _task_words(task)

        def score(entry: _IndexEntry) -> int:
            slug, tags, title = normalize(entry.slug), normalize(" ".join(entry.tags)), normalize(entry.title)
            relevance = sum(3 * (word in slug) + 3 * (word in tags) + (word in title) for word in words)
            return relevance + (10 if entry.pinned else 0) if relevance else 0

        scored = sorted(
            ((score(entry), entry) for entry in catalog),
            key=lambda pair: (-pair[0], not pair[1].pinned, pair[1].slug),
        )
        return tuple(entry for relevance, entry in scored if relevance > 0)

    def select(self, task: str, *, budget_chars: int | None = None) -> tuple[Skill, ...]:
        """Загрузить только релевантные тела в рамках бюджета (load-on-demand)."""
        budget = self.budget_chars if budget_chars is None else budget_chars
        if budget < 1:
            raise MemoryError("бюджет навыков должен быть положительным")
        return self._load(task, self._catalog(), budget)

    def _load(self, task: str, catalog: tuple[_IndexEntry, ...], budget: int,
              *, separator: int = 0) -> tuple[Skill, ...]:
        chosen: list[Skill] = []
        used = 0
        for entry in self._ranked(task, catalog):
            allowance = budget - used - len(f"### {entry.slug}: {entry.title}\n\n") - separator
            if allowance < 1:
                continue
            skill = self.get(entry.slug, max_body_chars=allowance)
            if skill is None or skill.disabled:
                continue
            cost = len(self._body(skill)) + separator
            if used + cost > budget:  # concurrent updates may have grown the body
                continue
            chosen.append(skill)
            used += cost
        return tuple(chosen)

    @staticmethod
    def _body(skill: Skill) -> str:
        return f"### {skill.slug}: {skill.title}\n{skill.body}\n"

    def render(self, task: str, *, budget_chars: int | None = None, note_use: bool = False) -> str:
        """Скрытый блок с индексом и отобранными телами; длина не превышает бюджет."""
        budget = self.budget_chars if budget_chars is None else budget_chars
        if budget < 1:
            return ""
        catalog = self._catalog()
        if not catalog:
            return ""
        index = "Индекс навыков (полный текст подгружается по запросу):\n" + "\n".join(self._index(catalog))
        if len(index) > budget:
            return index[: max(0, budget - 1)] + "…"
        parts = [index]
        for skill in self._load(task, catalog, budget - len(index), separator=1):
            parts.append(self._body(skill))
            if note_use:
                self.note_use(skill.slug)
        return "\n".join(parts)

    def auto_save(
        self, task: str, outcome: str, *, steps: int = 0, min_steps: int = 3,
        min_chars: int = 120, force: bool = False, now: float | None = None,
    ) -> Skill | None:
        """Сохранить процедуру после сложной задачи; идемпотентно по (задача, итог)."""
        complex_enough = force or steps >= min_steps or len(outcome) >= min_chars
        if not complex_enough:
            return None
        task, outcome = redact(task), redact(outcome)
        digest = hashlib.sha256((task + "\n" + outcome).encode("utf-8")).hexdigest()[:8]
        base = re.sub(r"[^a-z0-9]+", "-", normalize(task))[:40].strip("-") or "task"
        slug = f"auto-{base}-{digest}"
        words = tuple(w for w in dict.fromkeys(normalize(task).split()) if len(w) >= 4)[:5]
        body = (
            f"Задача: {task}\nИтог: {outcome}\nШагов: {steps}.\n"
            "Подход: зафиксируй фактическую проверку, затем результат и ограничения."
        )
        with self.db.locked() as conn:
            self._insert_missing(conn, Skill(slug, task[:80] or "Выученная процедура", body,
                                             ("auto",) + words, "auto"), now=now)
            return self.get(slug)

    def _insert_missing(self, conn: sqlite3.Connection, skill: Skill, *, now: float | None = None) -> None:
        conn.execute(
            """INSERT INTO skill (slug, title, body, tags, origin, version, updated_at, pinned, disabled, hits)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(slug) DO NOTHING""",
            (self._prefix + skill.slug, skill.title, skill.body, json.dumps(skill.tags, ensure_ascii=False),
             skill.origin, skill.version, self._clock() if now is None else now, skill.pinned, skill.disabled, skill.hits),
        )


def install_defaults(shop: SkillBook) -> tuple[Skill, ...]:
    """Установить базовые курируемые навыки, не перетирая существующие правки."""
    defaults = curated_defaults()
    with shop.db.locked() as conn:
        for skill in defaults:
            shop._insert_missing(conn, skill)
        slugs = {skill.slug for skill in defaults}
        return tuple(skill for skill in shop.all() if skill.slug in slugs)
