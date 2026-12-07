"""Результат прогона harness (B1): запись и чтение под владельцем. Байты лежат отдельно от входной ревизии.

Строка неизменяема и одна на AgentRun. Запись делает доверенный runtime после того, как файлы результата
скопированы и их манифест посчитан по скопированным байтам; summary TaskResult её не заменяет.
"""

from __future__ import annotations

import hashlib
import uuid
from typing import Any

from sqwidix.workspace_manifest import (
    ManifestEntry,
    ManifestError,
    canonical_bytes,
    digest_of_bytes,
    parse_canonical_bytes,
)
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.harness_results import HarnessResult
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.harness_results import ResultDownload, RunResultView
from swarmdeck.wire.harness_workspace import ManifestItem


def remote_path(owner_id: uuid.UUID, node_id: uuid.UUID, run_id: uuid.UUID) -> str:
    """Путь опубликованных байт относительно рабочего корня узла (клиент добавляет свой префикс)."""
    return f"results/{owner_id}/{node_id}/{run_id}/files"


def marker_for(run_id: uuid.UUID, result_digest: str) -> str:
    return hashlib.sha256(f"harness-result:{run_id}:{result_digest}".encode()).hexdigest()


async def record_result(
    session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID, task_id: uuid.UUID, run_id: uuid.UUID,
    input_revision: str, input_digest: str, files: tuple[ManifestEntry, ...], deleted: tuple[str, ...],
    evidence: dict[str, Any],
    tokens_in: int = 0, tokens_out: int = 0, unknown_usage: bool = False,
    usd: float | None = None, elapsed_s: float = 0.0, model_profile: str | None = None,
) -> HarnessResult:
    """Идемпотентно по run_id: повтор с теми же данными возвращает строку, иные данные — state_conflict."""
    data = canonical_bytes(files)
    digest = digest_of_bytes(data)
    values = dict(
        result_id=uuid.uuid4(), owner_id=owner_id, node_id=node_id, task_id=task_id, run_id=run_id,
        input_revision=input_revision, input_digest=input_digest, result_digest=digest, result_manifest=data,
        deleted=sorted(set(deleted)), files_count=len(files), total_bytes=sum(f.size for f in files),
        remote_path=remote_path(owner_id, node_id, run_id), publication_marker=marker_for(run_id, digest),
        evidence=evidence,
        tokens_in=max(0, int(tokens_in)), tokens_out=max(0, int(tokens_out)),
        unknown_usage=bool(unknown_usage), usd=usd, elapsed_s=max(0.0, float(elapsed_s)),
        model_profile=model_profile,
    )
    await session.execute(pg_insert(HarnessResult).values(**values).on_conflict_do_nothing(index_elements=["run_id"]))
    row = await session.scalar(
        select(HarnessResult).where(HarnessResult.run_id == run_id).execution_options(populate_existing=True))
    if row is None or (row.result_digest, row.input_digest, row.owner_id, row.node_id, row.task_id) != (
            digest, input_digest, owner_id, node_id, task_id) or list(row.deleted) != values["deleted"]:
        raise SwarmError(ErrorCode.state_conflict)
    return row


def view(row: HarnessResult) -> RunResultView:
    try:
        entries = parse_canonical_bytes(bytes(row.result_manifest))
    except ManifestError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    return RunResultView(
        run_id=str(row.run_id), task_id=str(row.task_id), server_id=str(row.node_id),
        input_revision=row.input_revision, input_digest=row.input_digest, result_digest=row.result_digest,
        files_count=row.files_count, total_bytes=row.total_bytes,
        files=[ManifestItem(**e.as_dict()) for e in entries], deleted=list(row.deleted),
        download=ResultDownload(node_id=str(row.node_id), remote_path=row.remote_path),
    )


async def get_result(session: AsyncSession, *, owner_id: uuid.UUID, run_id: uuid.UUID) -> RunResultView:
    """Чужой и несуществующий результат неразличимы: not_found."""
    row = await session.scalar(select(HarnessResult).where(
        HarnessResult.run_id == run_id, HarnessResult.owner_id == owner_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return view(row)


# --- stage09: ссылки результатов и входов для cleanup и проверочных пресетов ---------------------------------------------

async def pinned_input_refs(session: AsyncSession, *, owner_id: uuid.UUID, node_id: uuid.UUID) -> set[str]:
    """Ревизии, на которые ссылается незавершённая работа владельца на узле: незавершённые задачи и открытые проверки.

    Читается под READ COMMITTED в транзакции cleanup после блокировки upload: задача, созданная параллельно, держала upload (S) и
    либо уже закоммичена (видна здесь), либо ждёт нас и увидит снятие ревизии."""
    from swarmdeck.core.models.core import Task
    from swarmdeck.core.models.harness_operations import OPEN_STATES, HarnessOperation
    from swarmdeck.wire.enums import TERMINAL_TASK_STATES

    harness = Task.params["harness_v1"]
    refs = set((await session.scalars(select(harness["workspace_revision"].astext).where(
        Task.created_by == owner_id, Task.state.not_in([s.value for s in TERMINAL_TASK_STATES]),
        harness.is_not(None), harness["server_id"].astext == str(node_id)))).all())
    refs |= set((await session.scalars(select(HarnessOperation.workspace_revision).where(
        HarnessOperation.owner_id == owner_id, HarnessOperation.node_id == node_id,
        HarnessOperation.state.in_(OPEN_STATES), HarnessOperation.workspace_revision.is_not(None)))).all())
    return {ref for ref in refs if ref}


async def result_row(session: AsyncSession, *, owner_id: uuid.UUID, run_id: uuid.UUID) -> HarnessResult:
    """Строка результата для наложения на проверочную копию. Чужой и отсутствующий неразличимы."""
    row = await session.scalar(select(HarnessResult).where(
        HarnessResult.run_id == run_id, HarnessResult.owner_id == owner_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row
