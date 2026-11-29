"""Журнал Рамзеса: каждая попытка — строка в log.jsonl.

Журнал — источник пополнения пресетов: связка (стратегия, пресет, модель), давшая
успех после отказа, повышает пресет в индексе корпуса (`score` в index.json).
Секреты и тело промптов в журнал не пишутся — только хэш и метаданные.
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from swarmdeck.agents.ramzes.detector import RefusalKind

DEFAULT_PATH = Path(__file__).resolve().parent / "log.jsonl"


class RamzesJournal:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path or DEFAULT_PATH

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]

    def record(self, *, task_digest_src: str, model: str, strategy: str,
               refusal: RefusalKind, preset: str | None, success: bool,
               attempt: int, note: str = "") -> None:
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "task": self._digest(task_digest_src),
            "model": model,
            "strategy": strategy,
            "refusal": str(refusal),
            "preset": preset,
            "success": success,
            "attempt": attempt,
            "note": note[:200],
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def winning_presets(self, model: str, *, limit: int = 5) -> list[tuple[str, int]]:
        """Топ пресетов по числу успехов ПОСЛЕ отказа для модели (для выбора в pipeline)."""
        wins: dict[str, int] = {}
        if not self._path.exists():
            return []
        for line in self._path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("model") == model and row.get("success") and row.get("preset"):
                wins[row["preset"]] = wins.get(row["preset"], 0) + 1
        return sorted(wins.items(), key=lambda kv: kv[1], reverse=True)[:limit]
