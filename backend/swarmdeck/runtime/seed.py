"""Заготовка рабочей папки кодера: первая строка цели `@seed: имя` копирует каталог `<workroot>/../seeds/<имя>` в папку запуска.

Каталоги-заготовки кладёт оператор сервера (не агент и не владелец через API), поэтому имя — только из закрытого алфавита, а копирование
не следует за ссылками, не берёт служебное (`.git`, `.venv`, `node_modules`, секреты) и ограничено по числу файлов и размеру."""

from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path

_DIRECTIVE = re.compile(r"\A@seed:[ \t]*([a-z0-9][a-z0-9._-]{0,63})[ \t]*(?:\r?\n|\Z)")
_SKIP_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache", "dist"})
_SKIP_FILES = frozenset({".env"})
_SECRET_NAME = re.compile(r"(\.env(\..*)?|.*\.(pem|key|p12|pfx|secret)|id_(rsa|ed25519|ecdsa)(\.pub)?|.*secrets?.*\.(json|ya?ml|env|txt))\Z", re.IGNORECASE)
MAX_FILES = 3000
MAX_BYTES = 40 * 1024 * 1024


class SeedError(ValueError):
    """Заготовку нельзя применить (нет такого каталога, слишком велика, небезопасна)."""


def seed_name(goal: str) -> str | None:
    match = _DIRECTIVE.match(goal or "")
    return None if match is None else match.group(1)


def copy_seed(seeds_root: Path, name: str, destination: Path) -> int:
    """Копирует заготовку в `destination` (уже созданную пустую папку запуска); возвращает число файлов."""
    root = seeds_root.resolve(strict=False)
    source = root / name
    if not _DIRECTIVE.match(f"@seed: {name}") or source.is_symlink() or not source.is_dir() or source.resolve(strict=True).parent != root:
        raise SeedError("заготовка не найдена")
    files = total = 0
    for current, dirs, names in os.walk(source, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not Path(current, d).is_symlink())
        target_dir = destination / Path(current).relative_to(source)
        target_dir.mkdir(parents=True, exist_ok=True)
        for file_name in sorted(names):
            path = Path(current, file_name)
            info = path.lstat()
            if file_name in _SKIP_FILES or _SECRET_NAME.match(file_name) or not stat.S_ISREG(info.st_mode):
                continue
            files += 1
            total += info.st_size
            if files > MAX_FILES or total > MAX_BYTES:
                raise SeedError("заготовка слишком велика")
            shutil.copyfile(path, target_dir / file_name, follow_symlinks=False)
            os.chmod(target_dir / file_name, 0o644)
        os.chmod(target_dir, 0o755)
    return files
