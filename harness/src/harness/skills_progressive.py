"""Progressive disclosure index and on-demand `skill_view` loader (`EXT-01`).

Index stays strictly <= 20 KiB; `skill_view` reads `SKILL.md` with symlink/containment
checks, secret path exclusion, secret redaction, caching, and `<untrusted_content>`.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from harness.atomic_write import safe_open_read_bytes
from harness.safety import redact
from harness.secret_paths import is_secret_path, is_secret_read_denied
from harness.tools import untrusted

LOGGER = logging.getLogger(__name__)

MAX_INDEX_BYTES = 20 * 1024
MAX_SKILL_BYTES = 64 * 1024
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


@dataclass(frozen=True)
class SkillIndexEntry:
    name: str
    description: str
    root: Path
    rel_path: str


class SkillsProgressiveIndex:
    """Bounded skill index with safe progressive `skill_view` loading and caching."""

    def __init__(self, roots: Sequence[Path], *, max_index_bytes: int = MAX_INDEX_BYTES) -> None:
        self.roots = [Path(os.path.realpath(r)) for r in roots if Path(r).exists()]
        self.max_index_bytes = min(int(max_index_bytes), MAX_INDEX_BYTES)
        self._entries: dict[str, SkillIndexEntry] = {}
        self._cache: dict[str, str] = {}
        self._scan()

    def _scan(self) -> None:
        for root in self.roots:
            if not root.is_dir() or root.is_symlink():
                continue
            for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
                # Prune symlinked directories & hidden/VCS directories
                dirnames[:] = sorted(
                    d for d in dirnames
                    if not d.startswith(".") and not (Path(dirpath) / d).is_symlink()
                )
                if "SKILL.md" not in filenames:
                    continue
                skill_file = Path(dirpath) / "SKILL.md"
                if skill_file.is_symlink():
                    continue
                rel_dir = Path(dirpath).relative_to(root)
                name = rel_dir.name if str(rel_dir) != "." else root.name
                if not _SLUG.fullmatch(name):
                    continue
                if name in self._entries:
                    LOGGER.debug("duplicate skill %r skipped at %s", name, skill_file)
                    continue
                rel_file = (rel_dir / "SKILL.md").as_posix() if str(rel_dir) != "." else "SKILL.md"
                if is_secret_path(rel_file) or is_secret_read_denied(rel_file):
                    continue
                try:
                    raw, _, _ = safe_open_read_bytes(root, rel_file, max_bytes=4096)
                    first_line = next(
                        (ln.strip("# ").strip() for ln in raw.decode("utf-8", errors="replace").splitlines() if ln.strip()),
                        name,
                    )
                except OSError:
                    continue
                self._entries[name] = SkillIndexEntry(
                    name=name,
                    description=redact(first_line)[:140],
                    root=root,
                    rel_path=rel_file,
                )

    def names(self) -> list[str]:
        return sorted(self._entries)

    def render_index(self) -> str:
        """Render skill catalog strictly within `self.max_index_bytes` UTF-8 bytes inside `<untrusted_content>`."""
        if not self._entries:
            return ""
        header = "[Доступные навыки (вызови skill_view с именем для загрузки)]:\n"
        marker = "... (индекс усечён по лимиту размера)\n"
        lines: list[str] = []
        used = len(header.encode("utf-8")) + 64
        truncated = False
        for name in sorted(self._entries):
            entry = self._entries[name]
            line = f"- {entry.name}: {entry.description}\n"
            b = len(line.encode("utf-8"))
            if used + b + len(marker.encode("utf-8")) > self.max_index_bytes:
                truncated = True
                break
            lines.append(line)
            used += b
        if not lines:
            return ""
        body = header + "".join(lines) + (marker if truncated else "")
        return untrusted("skills-index", body.rstrip())

    def view(self, name: str) -> str:
        """Load one skill body safely on demand; caches verified result."""
        if not isinstance(name, str) or not _SLUG.fullmatch(name):
            raise ValueError(f"недопустимое имя навыка: {name!r}")
        if name in self._cache:
            return self._cache[name]
        entry = self._entries.get(name)
        if entry is None:
            raise ValueError(f"навык не найден: {name}")
        if is_secret_path(entry.rel_path) or is_secret_read_denied(entry.rel_path):
            raise ValueError(f"доступ к пути навыка запрещён: {entry.rel_path}")
        raw, _, _ = safe_open_read_bytes(entry.root, entry.rel_path, max_bytes=MAX_SKILL_BYTES)
        text = redact(raw.decode("utf-8", errors="replace"))
        wrapped = untrusted(f"skill:{name}", text)
        self._cache[name] = wrapped
        return wrapped
