"""Progressive disclosure index and on-demand `skill_view` loader (`EXT-01`).

Index stays strictly <= 20 KiB; `skill_view` reads `SKILL.md` with symlink/containment
checks, secret path exclusion, secret redaction, caching, and `<untrusted_content>`.

S135-10: a skill may carry a `paths:` frontmatter (a glob or a list of globs, relative to
the workspace). Such a skill is listed and loadable only while a matching file is in the
context: named in the task, read, listed or targeted by an action. A file whose frontmatter
is invalid is refused (fail-closed) instead of being loaded raw; the reason stays visible
in the index and in `skill_view`. Other frontmatter keys are inert metadata.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from harness.atomic_write import safe_open_read_bytes
from harness.safety import redact
from harness.secret_paths import is_secret_path, is_secret_read_denied
from harness.tools import untrusted

from .instructions import (
    InstructionError,
    glob_matches,
    has_frontmatter,
    path_mentions,
    rule_frontmatter,
)
from .plugin_discovery import allowed, check_skill_digest, sidecar, skill_metadata, skill_records
from .plugins_store import enabled, load_patterns
from .port import ToolError

LOGGER = logging.getLogger(__name__)

MAX_INDEX_BYTES = 20 * 1024
MAX_SKILL_BYTES = 64 * 1024
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HEAD_BYTES = 4096


@dataclass(frozen=True)
class SkillIndexEntry:
    name: str
    description: str
    root: Path
    rel_path: str
    # S135-10: `paths:` globs make the skill conditional; `error` refuses it (fail-closed).
    paths: tuple[str, ...] | None = None
    active: bool = True
    error: str | None = None


def _frontmatter(text: str, name: str) -> tuple[dict[str, Any], str, str | None]:
    """`(meta, body, error)`: an invalid frontmatter never falls back to the raw text."""
    if not has_frontmatter(text):
        return {}, text, None
    try:
        meta, body = rule_frontmatter(text, source=f"навык {name}")
    except InstructionError as exc:
        return {}, "", f"невалидный frontmatter — {exc}"
    return meta, body, None


def _description(meta: dict[str, Any], body: str, fallback: str) -> str:
    described = meta.get("description")
    if isinstance(described, str) and described.strip():
        return described.strip().splitlines()[0]
    return next((line.strip("# ").strip() for line in body.splitlines() if line.strip()), fallback)


class SkillsProgressiveIndex:
    """Bounded skill index with safe progressive `skill_view` loading and caching."""

    def __init__(self, roots: Sequence[Path], *, max_index_bytes: int = MAX_INDEX_BYTES,
                 workspace: Path | None = None) -> None:
        candidates = [Path(r).absolute() for r in roots]
        self._workspace = workspace or next(
            (r.parent.parent for r in candidates if r.name == "skills" and r.parent.name == ".harness"), None,
        )
        self.roots = [r for r in candidates if r.is_dir() and not r.is_symlink()
                      and r.resolve(strict=True) == r and not is_secret_path(str(r))]
        self.max_index_bytes = min(int(max_index_bytes), MAX_INDEX_BYTES)
        self._entries: dict[str, SkillIndexEntry] = {}
        self._cache: dict[str, str] = {}
        self._scan()

    def _scan(self) -> None:
        patterns = load_patterns(self._workspace) if self._workspace is not None else ()
        for root in self.roots:
            if not root.is_dir() or root.is_symlink():
                continue
            if not allowed(sidecar(root), patterns):
                continue
            records = skill_records(root)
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
                if not _SLUG.fullmatch(name) or not enabled(name, patterns):
                    continue
                if name in self._entries:
                    LOGGER.debug("duplicate skill %r skipped at %s", name, skill_file)
                    continue
                rel_file = (rel_dir / "SKILL.md").as_posix() if str(rel_dir) != "." else "SKILL.md"
                if is_secret_path(rel_file) or is_secret_read_denied(rel_file):
                    continue
                # Validate declared sidecar/digest shape before a bounded-read refusal can skip it;
                # allowed() stays after the safe read so readable skills always verify their digest.
                manifest, expected = skill_metadata(root, skill_file.parent, records)
                try:
                    raw, digest, _ = safe_open_read_bytes(root, rel_file, max_bytes=_HEAD_BYTES)
                except (OSError, ToolError) as exc:
                    LOGGER.debug("skill %r skipped at %s: %s", name, skill_file, exc)
                    continue
                check_skill_digest(skill_file.parent, digest, expected, records)
                if not allowed(manifest, patterns):
                    continue
                meta, body, error = _frontmatter(raw.decode("utf-8", errors="replace"), name)
                paths = meta.get("paths")
                conditional = isinstance(paths, tuple)
                self._entries[name] = SkillIndexEntry(
                    name=name,
                    description=redact(_description(meta, body, name))[:140],
                    root=root,
                    rel_path=rel_file,
                    paths=paths if conditional else None,
                    active=error is None and not conditional,
                    error=error,
                )

    def names(self) -> list[str]:
        return sorted(self._entries)

    @property
    def conditional(self) -> bool:
        """True while at least one conditional skill is still waiting for a matching file."""
        return any(entry.error is None and not entry.active for entry in self._entries.values())

    def errors(self) -> tuple[tuple[str, str], ...]:
        """`(name, reason)` of the skills refused because their frontmatter is invalid."""
        return tuple((entry.name, str(entry.error)) for entry in sorted(self._entries.values(), key=lambda e: e.name)
                     if entry.error is not None)

    def note_paths(self, paths: Iterable[str]) -> list[str]:
        """Activate the conditional skills whose globs match one of these workspace-relative paths."""
        checked = [path for path in paths if isinstance(path, str) and path]
        activated: list[str] = []
        for name in sorted(self._entries):
            entry = self._entries[name]
            if entry.error is not None or entry.active or not entry.paths or not checked:
                continue
            if any(glob_matches(entry.paths, path) for path in checked):
                self._entries[name] = replace(entry, active=True)
                activated.append(name)
        return activated

    def note_text(self, text: str) -> list[str]:
        """Activate the conditional skills for the file paths named in a free text."""
        return self.note_paths(path_mentions(text))

    def _hidden(self) -> list[str]:
        hidden = sum(1 for entry in self._entries.values() if entry.error is None and not entry.active)
        refused = [entry.name for entry in sorted(self._entries.values(), key=lambda e: e.name) if entry.error]
        notes = []
        if hidden:
            notes.append(f"(ещё {hidden} скрыты до открытия подходящего файла: условие paths)")
        if refused:
            notes.append("(не загружены из-за невалидного frontmatter: " + ", ".join(refused) + ")")
        return notes

    def render_index(self) -> str:
        """Render skill catalog strictly within `self.max_index_bytes` UTF-8 bytes inside `<untrusted_content>`."""
        if not self._entries:
            return ""
        header = "[Доступные навыки (вызови skill_view с именем для загрузки)]:\n"
        marker = "... (индекс усечён по лимиту размера)\n"
        lines: list[str] = []
        used = len(header.encode("utf-8")) + 64
        tail = "".join(f"{note}\n" for note in self._hidden())
        used += len(tail.encode("utf-8"))
        truncated = False
        for name in sorted(self._entries):
            entry = self._entries[name]
            if entry.error is not None or not entry.active:
                continue
            line = f"- {entry.name}: {entry.description}\n"
            b = len(line.encode("utf-8"))
            if used + b + len(marker.encode("utf-8")) > self.max_index_bytes:
                truncated = True
                break
            lines.append(line)
            used += b
        if not lines and not tail.strip():
            return ""
        body = header + "".join(lines) + (marker if truncated else "") + tail
        return untrusted("skills-index", body.rstrip())

    def base_dir(self, name: str) -> Path:
        """S139-17: directory the skill's scripts/, references/ and assets/ live under."""
        if not isinstance(name, str) or not _SLUG.fullmatch(name):
            raise ValueError(f"недопустимое имя навыка: {name!r}")
        entry = self._entries.get(name)
        if entry is None:
            raise ValueError(f"навык не найден: {name}")
        return (entry.root / Path(entry.rel_path).parent).resolve()

    def view(self, name: str) -> str:
        """Load one skill body safely on demand; caches verified result."""
        if not isinstance(name, str) or not _SLUG.fullmatch(name):
            raise ValueError(f"недопустимое имя навыка: {name!r}")
        if self._workspace is not None and not enabled(name, load_patterns(self._workspace)):
            raise ValueError("навык отключён в рабочей папке")
        if name in self._cache:
            return self._cache[name]
        entry = self._entries.get(name)
        if entry is None:
            raise ValueError(f"навык не найден: {name}")
        if entry.error is not None:
            raise ValueError(f"навык {name} не загружен (fail-closed): {entry.error}")
        if not entry.active:
            raise ValueError(f"навык {name} не активен: условие paths ({', '.join(entry.paths or ())}) ещё не совпало "
                             "с открытым, перечисленным или указанным в задаче файлом")
        if is_secret_path(entry.rel_path) or is_secret_read_denied(entry.rel_path):
            raise ValueError(f"доступ к пути навыка запрещён: {entry.rel_path}")
        raw, _, _ = safe_open_read_bytes(entry.root, entry.rel_path, max_bytes=MAX_SKILL_BYTES)
        text = redact(raw.decode("utf-8", errors="replace"))
        # S139-17: relative resource paths in the body belong to the skill directory;
        # naming it explicitly keeps scripts/, references/ and assets/ from resolving
        # against the workspace.
        header = (
            f"[навык {name}; каталог навыка: {redact(str(self.base_dir(name)))}]\n"
            "Относительные пути scripts/, references/, assets/ из текста навыка резолвятся от этого каталога "
            "(не от рабочей папки); в локальном режиме read принимает абсолютный путь внутри каталога навыка.\n"
        )
        wrapped = header + untrusted(f"skill:{name}", text)
        self._cache[name] = wrapped
        return wrapped
