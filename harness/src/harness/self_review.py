"""Периодический self-review: обновляет навыки и базовый промпт, не меняя личность.

Триггеры: раз в сутки (по времени) или после N задач/долгого использования. Решение
идемпотентно: повторный запуск в то же состояние не меняет файл базового промпта.
"""

from __future__ import annotations

import hashlib
import math
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from harness.memory import Fact, MemoryDB, MemoryError
from harness.skills import SkillBook
from harness.soul import Persona


@dataclass(frozen=True)
class ReviewResult:
    performed: bool
    facts_kept: int
    skills_promoted: tuple[str, ...]
    prompt_changed: bool
    at: float


class SelfReview:
    """Обновление процедурной памяти и базового промпта по расписанию и по UsageCounter."""

    def __init__(
        self,
        db: MemoryDB,
        user_id: str,
        skills: SkillBook,
        persona: Persona,
        base_prompt_path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        interval_hours: float = 24.0,
        every_n_tasks: int = 20,
        max_facts: int = 50,
        promote_after_hits: int = 2,
    ) -> None:
        if not math.isfinite(interval_hours * 3600) or interval_hours <= 0 or min(
            every_n_tasks, max_facts, promote_after_hits
        ) < 1:
            raise MemoryError("некорректные параметры self-review")
        self.db, self.user_id, self.skills, self.persona = db, user_id, skills, persona
        self.base_prompt_path = Path(base_prompt_path)
        self._scope = "review:" + hashlib.sha256(user_id.encode()).hexdigest() + ":"
        self._clock = clock
        self.interval_s = interval_hours * 3600.0
        self.every_n_tasks = every_n_tasks
        self.max_facts = max_facts
        self.promote_after_hits = promote_after_hits

    def note_task(self, digest: str) -> bool:
        """Учесть завершённую задачу; повтор того же digest не увеличивает счётчик."""
        with self.db.write_transaction():
            if self.db.meta_get(self._scope + "last_task_digest") == digest:
                return False
            self.db.meta_set(self._scope + "last_task_digest", digest)
            self.db.meta_set(self._scope + "tasks_since_review", str(self.tasks_since() + 1))
            return True

    def tasks_since(self) -> int:
        return int(self.db.meta_get(self._scope + "tasks_since_review", "0") or 0)

    def last_review(self) -> float | None:
        value = self.db.meta_get(self._scope + "last_review_at")
        return None if value is None else float(value)

    def due(self, *, now: float | None = None) -> bool:
        at = self._clock() if now is None else now
        last = self.last_review()
        if last is None:
            return True
        return at - last >= self.interval_s or self.tasks_since() >= self.every_n_tasks

    def _prompt(self, facts: tuple[Fact, ...]) -> str:
        lines = [self.persona.render(), "", "## Выученное (self-review)"]
        if facts:
            lines += [f"- {fact.text}" for fact in facts]
        else:
            lines.append("(пока пусто)")
        return "\n".join(lines) + "\n"

    def render_base_prompt(self) -> str:
        """Актуальный базовый промпт, даже если review ещё не запускался."""
        if self.base_prompt_path.exists():
            return self.base_prompt_path.read_text(encoding="utf-8")
        return self._prompt(self.db.facts(self.user_id, limit=self.max_facts))

    def _write(self, content: str) -> bool:
        """Атомарная запись; вернуть True, только если содержимое действительно изменилось."""
        if self.base_prompt_path.exists() and self.base_prompt_path.read_text(encoding="utf-8") == content:
            return False
        self.base_prompt_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.base_prompt_path.parent, prefix=".base-prompt-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.base_prompt_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return True

    def run(self, *, force: bool = False, now: float | None = None) -> ReviewResult:
        with self.db.write_transaction():
            return self._run(force=force, now=now)

    def _run(self, *, force: bool, now: float | None) -> ReviewResult:
        at = self._clock() if now is None else now
        if not force and not self.due(now=at):
            return ReviewResult(False, 0, (), False, at)
        facts = self.db.facts(self.user_id, limit=self.max_facts)
        self.db.prune_facts(self.user_id, keep=self.max_facts)
        promoted: list[str] = []
        for skill in self.skills.all():
            if skill.origin == "auto" and skill.hits >= self.promote_after_hits:
                updated = self.skills.promote(skill.slug, now=at)
                if updated is not None:
                    promoted.append(updated.slug)
        changed = self._write(self._prompt(facts))
        self.db.meta_set(self._scope + "last_review_at", str(at))
        self.db.meta_set(self._scope + "tasks_since_review", "0")
        return ReviewResult(True, len(facts), tuple(promoted), changed, at)
