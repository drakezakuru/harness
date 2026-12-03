"""Quote-verified Project Memory (`EXT-04` / `facts.json`).

Stores only facts backed by an exact literal quote in an allowed non-secret file
within `workspace`, using `safe_open_read_bytes` (`dir_fd` + `O_NOFOLLOW` +
`secret_paths`). Stale facts whose quotes disappear from the workspace are pruned.
"""

from __future__ import annotations

import datetime as _dt
import json
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from harness.atomic_write import atomic_write_text, safe_open_read_bytes
from harness.safety import redact
from harness.secret_paths import assert_write_path_allowed, is_secret_path, is_secret_read_denied
from harness.tools import untrusted

MAX_FACT_BYTES = 256 * 1024


@dataclass(frozen=True)
class VerifiedFact:
    fact_id: str
    text: str
    rel_path: str
    quote: str
    created_at: str


def _utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class ProjectMemoryStore:
    """Atomic, quote-verified project fact store (`<storage_dir>/facts.json`)."""

    def __init__(self, workspace: Path, storage_dir: Path) -> None:
        self.workspace = Path(workspace)
        self.storage_dir = Path(storage_dir)
        self.facts_path = self.storage_dir / "facts.json"
        self._facts: list[VerifiedFact] = []
        self._load()

    def _load(self) -> None:
        if not self.facts_path.is_file():
            self._facts = []
            return
        try:
            data = json.loads(self.facts_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._facts = []
            return
        if not isinstance(data, dict) or not isinstance(data.get("facts"), list):
            self._facts = []
            return
        loaded: list[VerifiedFact] = []
        for row in data["facts"]:
            if isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("fact_id", "text", "rel_path", "quote", "created_at")):
                loaded.append(VerifiedFact(**{k: row[k] for k in ("fact_id", "text", "rel_path", "quote", "created_at")}))
        self._facts = loaded

    def _save(self) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "facts": [asdict(f) for f in self._facts]}
        atomic_write_text(self.facts_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=0o600)

    def _verify_quote(self, rel_path: str, quote: str) -> str:
        clean_rel = assert_write_path_allowed(rel_path) if False else rel_path.strip()
        if not clean_rel or clean_rel.startswith("/") or "\\" in clean_rel or ".." in Path(clean_rel).parts:
            raise ValueError(f"недопустимый относительный путь для памяти проекта: {rel_path!r}")
        if is_secret_path(clean_rel) or is_secret_read_denied(clean_rel):
            raise ValueError(f"секретный путь запрещён для памяти проекта: {clean_rel}")
        raw, _, _ = safe_open_read_bytes(self.workspace, clean_rel, max_bytes=MAX_FACT_BYTES)
        content = raw.decode("utf-8", errors="replace")
        q = quote.strip()
        if not q or q not in content:
            raise ValueError(f"цитата не найдена в файле {clean_rel}")
        return clean_rel

    def add_fact(self, text: str, *, rel_path: str, quote: str) -> VerifiedFact:
        """Verify quote inside non-secret workspace file, redact secrets, and persist atomically."""
        clean_rel = self._verify_quote(rel_path, quote)
        fact = VerifiedFact(
            fact_id=f"fact-{uuid.uuid4().hex[:10]}",
            text=redact(text).strip(),
            rel_path=clean_rel,
            quote=redact(quote.strip())[:300],
            created_at=_utc_now(),
        )
        if not fact.text:
            raise ValueError("пустой текст факта")
        # Replace existing identical quote on same file to stay deduplicated
        self._facts = [f for f in self._facts if not (f.rel_path == clean_rel and f.quote == fact.quote)]
        self._facts.append(fact)
        self._save()
        return fact

    def list_facts(self) -> list[VerifiedFact]:
        return list(self._facts)

    def prune_stale(self) -> list[str]:
        """Remove facts whose file is missing/secret or whose quote no longer matches file content."""
        kept: list[VerifiedFact] = []
        removed: list[str] = []
        for fact in self._facts:
            try:
                self._verify_quote(fact.rel_path, fact.quote)
                kept.append(fact)
            except (OSError, ValueError):
                removed.append(fact.fact_id)
        if removed:
            self._facts = kept
            self._save()
        return removed

    def snapshot(self) -> str:
        """Render verified project facts as frozen `<untrusted_content>` context outside `role:'system'`."""
        if not self._facts:
            return ""
        lines = [f"- [{f.rel_path}] {f.text} (цитата: {f.quote})" for f in self._facts]
        return untrusted("project-memory", "[Память проекта (цитатно проверена)]:\n" + "\n".join(lines))
