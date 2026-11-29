"""Шаг 3b: снапшоты папки проекта перед полным доступом (10/7 дней).

Полный доступ даёт агенту право менять файлы проекта. Перед переключением режима
делаем `pre_operation`-снапшот рабочей папки (7 дней), а `snapshot`-категория
хранит суточные копии (10 дней). Сроки и чистка — `snapshot_retention.SnapshotStore`.

Хранилище вне рабочей папки проекта: `/srv/swarmdeck/data/project-snapshots/<project_id>/`.
Снапшот не блокирует смену режима, если рабочая папка не задана (сессия без проекта);
ошибка копирования (нет места/нет доступа) — явный отказ, режим не переключается.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from swarmdeck.services.snapshot_retention import Snapshot, SnapshotStore

DEFAULT_ROOT = "/srv/swarmdeck/data/project-snapshots"


def snapshots_root() -> Path:
    return Path(os.environ.get("SWARMDECK_PROJECT_SNAPSHOTS_DIR", DEFAULT_ROOT))


def store_for(project_id: uuid.UUID | None, *, root: Path | None = None) -> SnapshotStore:
    base = (root or snapshots_root()) / (str(project_id) if project_id else "no-project")
    return SnapshotStore(base)


def snapshot_before_full_access(
    workspace: str | os.PathLike[str] | None, *, project_id: uuid.UUID | None, root: Path | None = None,
) -> Snapshot | None:
    """Снапшот рабочей папки перед полным доступом; None — папки нет, копировать нечего."""
    if workspace is None:
        return None
    path = Path(workspace)
    if not path.exists() or not path.is_dir():
        return None
    store = store_for(project_id, root=root)
    snap = store.create(kind="pre_operation", source=path)
    store.prune()
    return snap


def prune_all(*, root: Path | None = None) -> list[str]:
    """Чистка всех проектных хранилищ (для таймера/CLI): удаляет просроченное по 10/7."""
    base = root or snapshots_root()
    removed: list[str] = []
    if not base.is_dir():
        return removed
    for child in sorted(base.iterdir()):
        if not child.is_dir():
            continue
        try:
            removed.extend(f"{child.name}/{item}" for item in SnapshotStore(child).prune())
        except OSError:
            continue
    return removed


__all__ = ["DEFAULT_ROOT", "prune_all", "snapshot_before_full_access", "snapshots_root", "store_for"]


if __name__ == "__main__":  # таймер: python -m swarmdeck.services.project_snapshots
    removed = prune_all()
    print(f"project snapshots pruned: {len(removed)}")
    for item in removed:
        print(item)
