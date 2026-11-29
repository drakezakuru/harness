"""Чистка рабочих папок кодера (`/srv/swarmdeck/data/sandbox/<запуск>`): `python -m swarmdeck.ops.sandbox_cleanup [--days N] [--apply]`.

По умолчанию — только предпросмотр (ничего не удаляется). Под удаление попадает папка запуска, если: её имя — UUID запуска, она настоящий каталог
(не ссылка), в ней нет изменений новее срока (по самому свежему файлу внутри), и за ней нет живого контейнера (`docker ps` с меткой запуска).
Результат кодера, принятый как патч, хранится в базе отдельно от папки, поэтому старая папка не нужна. Свежие и неизвестные папки не трогаются."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DAYS = 30
_RUN_DIR = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True)
class Candidate:
    path: Path
    run_id: str
    bytes: int
    age_days: float


def _newest_mtime(root: Path) -> float:
    newest = root.lstat().st_mtime
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            try:
                newest = max(newest, os.lstat(os.path.join(current, name)).st_mtime)
            except OSError:
                continue
    return newest


def _size(root: Path) -> int:
    total = 0
    for current, _dirs, files in os.walk(root, followlinks=False):
        for name in files:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                continue
    return total


def live_run_ids() -> set[str]:
    """Запуски с живым контейнером. Нет `docker` или он не отвечает — исключение: без проверки ничего не удаляем."""
    result = subprocess.run(
        ["docker", "ps", "--filter", "label=swarmdeck.run_id", "--format", '{{.Label "swarmdeck.run_id"}}'],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def find_candidates(root: Path, *, days: float, live: set[str], now: float | None = None) -> list[Candidate]:
    moment = time.time() if now is None else now
    found: list[Candidate] = []
    for entry in sorted(root.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or _RUN_DIR.fullmatch(entry.name) is None or entry.name in live:
            continue
        age = (moment - _newest_mtime(entry)) / 86400
        if age >= days:
            found.append(Candidate(entry, entry.name, _size(entry), age))
    return found


def remove(candidate: Candidate, root: Path) -> None:
    resolved = candidate.path.resolve(strict=True)
    if resolved.parent != root.resolve(strict=True) or candidate.path.is_symlink():
        raise ValueError("папка вне корня чистки")
    shutil.rmtree(resolved)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Чистка рабочих папок кодера (по умолчанию — только предпросмотр)")
    parser.add_argument("--root", default="/srv/swarmdeck/data/sandbox")
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS, help="возраст самого свежего файла, дней (по умолчанию 30)")
    parser.add_argument("--apply", action="store_true", help="удалить найденное (без флага — только показать)")
    args = parser.parse_args(argv)
    if args.days < 1:
        print("Срок меньше суток не принимается.", file=sys.stderr)
        return 2
    root = Path(args.root)
    if not root.is_dir() or root.is_symlink():
        print("Корень чистки недоступен.", file=sys.stderr)
        return 2
    try:
        live = live_run_ids()
    except (OSError, subprocess.SubprocessError):
        print("Не удалось проверить живые контейнеры: ничего не удаляется.", file=sys.stderr)
        return 2
    candidates = find_candidates(root, days=args.days, live=live)
    total = sum(c.bytes for c in candidates)
    for item in candidates:
        print(f"{item.run_id}  {item.bytes / 1024 / 1024:.1f} МиБ  {item.age_days:.0f} дн.")
    print(f"Найдено папок: {len(candidates)}, {total / 1024 / 1024:.1f} МиБ (старше {args.days:g} дн.).")
    if not args.apply:
        print("Предпросмотр: ничего не удалено. Для удаления добавьте --apply.")
        return 0
    removed = 0
    for item in candidates:
        try:
            remove(item, root)
            removed += 1
        except (OSError, ValueError):
            print(f"Не удалено: {item.run_id}", file=sys.stderr)
    print(f"Удалено папок: {removed}.")
    return 0 if removed == len(candidates) else 1


if __name__ == "__main__":
    raise SystemExit(main())
