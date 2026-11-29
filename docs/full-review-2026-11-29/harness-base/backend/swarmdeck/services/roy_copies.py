"""Копии роя: рабочие папки `/srv/work/*/` — список, размер, признак «активна» и удаление (T-19, решение владельца 3 и 18).

Сама система ничего не чистит: это только инструмент владельца в панели. Правила:
- работаем только с прямыми подкаталогами рабочего корня; имя — один сегмент без `/`, `..` и скрытых имён;
- симлинк, файл и служебные каталоги (`PROTECTED`) не удаляются никогда;
- активная копия (есть живой процесс, у которого рабочая папка или аргумент указывает внутрь неё) не удаляется;
  проверка повторяется непосредственно перед удалением, а не берётся из ранее показанного списка.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from swarmdeck.services import roy_overlay

WORK_ROOT_ENV = "SWARMDECK_WORK_ROOT"
WORK_ROOT_DEFAULT = "/srv/work"
PROTECTED = frozenset({"overseer", "roy-state", "seeds"})  # на них опирается код роя: удаление запрещено
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_MAX_SCAN = 2_000_000  # предел числа записей при подсчёте размера одной копии


class CopyError(Exception):
    """`code` — одно из: invalid_name, not_found, protected, active, confirm_mismatch, unmount_failed."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


@dataclass(frozen=True)
class Copy:
    name: str
    size_bytes: int
    modified_at: str
    active: bool
    protected: bool
    active_reason: str | None = None


def work_root() -> Path:
    return Path(os.environ.get(WORK_ROOT_ENV, "").strip() or WORK_ROOT_DEFAULT)


def valid_name(name: str) -> bool:
    return bool(_NAME.fullmatch(name)) and name not in (".", "..")


def dir_size(path: Path) -> int:
    """Сумма размеров обычных файлов внутри; симлинки не раскрываются и не считаются."""
    total, seen = 0, 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > _MAX_SCAN:
                        return total
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _inside(candidate: str, root: str) -> bool:
    candidate, root = os.path.normpath(candidate), os.path.normpath(root)
    return candidate == root or candidate.startswith(root + os.sep)


def active_processes(directory: Path, *, proc: Path = Path("/proc")) -> list[str]:
    """Живые процессы (кроме текущего), у которых cwd или аргумент командной строки лежит внутри `directory`.
    Читает /proc; недоступный процесс пропускается. Ответ — короткие описания «pid: имя» без аргументов (в них бывают секреты)."""
    root = os.path.realpath(directory)
    me = str(os.getpid())
    found: list[str] = []
    try:
        entries = list(proc.iterdir())
    except OSError:
        return found
    for entry in entries:
        if not entry.name.isdigit() or entry.name == me:
            continue
        hit = False
        try:
            hit = _inside(os.readlink(entry / "cwd"), root)
        except OSError:
            pass
        if not hit:
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                raw = b""
            hit = any(_inside(arg, root) for arg in raw.decode("utf-8", "replace").split("\0") if arg.startswith("/"))
        if hit:
            try:
                label = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                label = "?"
            found.append(f"{entry.name}: {label}")
    return found


def list_copies(root: Path | None = None, *, proc: Path = Path("/proc")) -> list[Copy]:
    base = root or work_root()
    if not base.is_dir():
        return []
    items: list[Copy] = []
    for entry in sorted(base.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_dir() or not valid_name(entry.name):
            continue
        procs = active_processes(entry, proc=proc)
        stat = entry.stat()
        items.append(Copy(
            name=entry.name,
            size_bytes=dir_size(entry),
            modified_at=datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            active=bool(procs),
            protected=entry.name in PROTECTED,
            active_reason=procs[0] if procs else None,
        ))
    return items


def resolve_deletable(name: str, root: Path | None = None, *, proc: Path = Path("/proc")) -> Path:
    """Путь копии, если её можно удалять; иначе `CopyError`. Активность проверяется здесь же, заново."""
    base = root or work_root()
    if not valid_name(name):
        raise CopyError("invalid_name")
    if name in PROTECTED:
        raise CopyError("protected")
    path = base / name
    if path.is_symlink() or not path.is_dir():
        raise CopyError("not_found")
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(base):
        raise CopyError("invalid_name")
    if active_processes(path, proc=proc):
        raise CopyError("active")
    return path


def delete_copy(name: str, confirm: str, root: Path | None = None, *, proc: Path = Path("/proc")) -> int:
    """Удаляет копию после подтверждения (`confirm` обязан совпасть с именем). Возвращает освобождённые байты.

    Overlay-каталог сначала размонтируется (L8): иначе rmtree пробил бы whiteout'ы
    против общей базы и оставил бы мусорное монтирование. Слой агента удаляется тоже.
    """
    if confirm != name:
        raise CopyError("confirm_mismatch")
    path = resolve_deletable(name, root, proc=proc)
    base = root or work_root()
    try:
        roy_overlay.detach_workspace(path, layer_root=roy_overlay.configured_layer_root(base))
    except (roy_overlay.OverlayError, OSError) as exc:
        # Не удалось снять монтирование — НЕ удаляем: rmtree пробил бы whiteout'ы против базы.
        # detach_workspace дополнительно отказывает, если точка занята чужим mount.
        raise CopyError("unmount_failed", str(exc)) from exc
    layer = roy_overlay.layer_for(path, layer_root=roy_overlay.configured_layer_root(base))
    freed = dir_size(path) + (dir_size(layer) if layer.is_dir() else 0)
    shutil.rmtree(path)
    if layer.is_dir():
        shutil.rmtree(layer)
    return freed
