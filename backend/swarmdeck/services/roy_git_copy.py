"""Контур git-копии задачи: ветка `job/<job_id>`, result `branch`+`diff_stat`, dirty_tree.

Тонкая обёртка над `services/roy_files.py` для воркера/завершения задачи.
Ничего не пушит, не мержит и не переключает прод-репозиторий: только worktree
копии и проверка чистоты.

Точка подключения (одна строка в `backend/swarmdeck/services/jobs.py` или в
месте завершения roy-задачи, например `services/roy_worker.py`):
    from swarmdeck.services import roy_git_copy
"""

from __future__ import annotations

import os
from typing import Any

from swarmdeck.services import roy_files

BRANCH_PREFIX_ENV = "SWARMDECK_ROY_BRANCH_PREFIX"
DEFAULT_BRANCH_PREFIX = "job"


def branch_prefix() -> str:
    """Префикс ветки задачи: env, иначе `job` (контракт задания)."""
    value = os.environ.get(BRANCH_PREFIX_ENV, "").strip()
    return value or DEFAULT_BRANCH_PREFIX


def prepare(
    repo: str | os.PathLike[str],
    job_id: str,
    *,
    base_ref: str = "HEAD",
    copy_root: str | os.PathLike[str] | None = None,
) -> roy_files.JobCopy:
    """Создаёт/переиспользует копию и ветку `job/<job_id>` (идемпотентно)."""
    return roy_files.prepare_job_copy(
        repo,
        job_id,
        base_ref=base_ref,
        copy_root=copy_root,
        branch_prefix=branch_prefix(),
    )


def result(
    copy: roy_files.JobCopy,
    *,
    outcome: str = "completed",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Payload завершения задачи: `branch` и `diff_stat` (+ base_sha, job_id)."""
    return roy_files.job_copy_result(copy, outcome=outcome, extra=extra)


def finish(copy: roy_files.JobCopy, *, outcome: str = "completed") -> dict[str, Any]:
    """Итог задачи: грязное дерево → failed/dirty_tree, иначе branch+diff_stat."""
    gate = roy_files.merge_precheck(copy)
    if gate["status"] != "ok":
        return roy_files.dirty_tree_result(copy.job_id, copy.branch)
    return result(copy, outcome=outcome)


def can_merge(copy: roy_files.JobCopy) -> bool:
    """Разрешение на мерж: False, если дерево копии грязное."""
    return roy_files.merge_precheck(copy)["status"] == "ok"


def failure(copy: roy_files.JobCopy) -> dict[str, Any]:
    """Готовый failed/dirty_tree payload с веткой задачи."""
    return roy_files.dirty_tree_result(copy.job_id, copy.branch)