"""Результат кодера на `@seed` → текст unified diff против заготовки (то же, что делает `deploy/coder-patch.sh`, но без оболочки).

Только чтение: обходит папку запуска и заготовку без ссылок, берёт текстовые файлы в пределах размера, служебные и «мусорные» пути пропускает.
Сам ничего не записывает — предложение патча делает `services/patches.py`, а решение принимает владелец."""

from __future__ import annotations

import difflib
import os
from pathlib import Path

SKIP_DIRS = frozenset({".swarmdeck", ".cache", ".config", ".local", ".home", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", ".venv", ".git"})
MAX_FILE_BYTES = 256 * 1024
MAX_FILES = 200
MAX_DIFF_BYTES = 200 * 1024  # как предел патча в `dontdo/guards/patches.py`


def _files(root: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for current, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not Path(current, d).is_symlink())
        for name in sorted(names):
            path = Path(current, name)
            if path.is_symlink() or name.endswith(".pyc") or not path.is_file():
                continue
            found[path.relative_to(root).as_posix()] = path
    return found


def _lines(path: Path | None) -> list[str] | None:
    """None — файл нечитаем как текст (бинарный, слишком большой): в патч не входит."""
    if path is None:
        return []
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
        if b"\x00" in data:
            return None
        return data.decode("utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return None


def _emit(old: list[str], new: list[str], relative: str) -> list[str]:
    out: list[str] = []
    for line in difflib.unified_diff(old, new, f"a/{relative}", f"b/{relative}", n=3):
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return out


def diff_against_seed(seed: Path, work: Path) -> str:
    """Пустая строка — изменений нет. `ValueError` — изменений слишком много (файлов или байт): такой патч не предлагается."""
    before, after = _files(seed), _files(work)
    chunks: list[str] = []
    changed = 0
    for relative in sorted(before.keys() | after.keys()):
        old, new = _lines(before.get(relative)), _lines(after.get(relative))
        if old is None or new is None or old == new:
            continue
        changed += 1
        if changed > MAX_FILES:
            raise ValueError("слишком много изменённых файлов")
        chunks.extend(_emit(old, new, relative))
    text = "".join(chunks)
    if len(text.encode("utf-8")) > MAX_DIFF_BYTES:
        raise ValueError("патч слишком большой")
    return text
