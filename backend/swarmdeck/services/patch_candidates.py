"""OPS-04: кандидат релиза из принятого патча — закреплённый digest, база, список файлов и результат проверки базы.

Кандидат — запись, а не выкладка: он ничего не применяет, не создаёт согласия `deploy` и не запускает чужой код (→ п. B41, A19).
Готовый кандидат неизменяем и один на патч; заблокированный (база изменилась, не проверена или проверки не прошли) можно
подготовить заново, когда причина устранена. Проверки статические: результат наложения разбирается, но не исполняется. Изменённый diff — это другой патч с новым принятием, а не новая версия старого кандидата."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.patches import PatchCandidateRow, PatchRow
from swarmdeck.services import patch_check, patch_checks
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

BLOCK_BASE_CONFLICT = "base_conflict"
BLOCK_BASE_UNVERIFIED = "base_unverified"
BLOCK_CHECKS_FAILED = "checks_failed"


def candidate_digest(patch: PatchRow) -> str:
    """Хеш по тому, что определяет версию: база, digest diff и точный список файлов с числом строк."""
    manifest = {
        "base": patch.base_label,
        "patch": patch.digest,
        "files": sorted(({"path": f["path"], "additions": f["additions"], "deletions": f["deletions"]} for f in patch.files), key=lambda f: f["path"]),
    }
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _view(row: PatchCandidateRow) -> dict[str, Any]:
    return {
        "candidate_id": str(row.candidate_id), "patch_id": str(row.patch_id), "candidate_digest": row.candidate_digest,
        "patch_digest": row.patch_digest, "base_label": row.base_label, "files": row.files, "base_check": row.base_check,
        "state": row.state, "block_reason": row.block_reason, "checks": row.checks, "revision": int_to_rev(row.revision),
        "created_at": format_time(row.created_at), "updated_at": format_time(row.updated_at),
    }


async def get_candidate(session: AsyncSession, patch_id: uuid.UUID) -> dict[str, Any]:
    row = await session.scalar(select(PatchCandidateRow).where(PatchCandidateRow.patch_id == patch_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _view(row)


def _verdict(base_check: dict[str, Any], checks: list[dict[str, Any]]) -> tuple[str, str | None]:
    state = base_check.get("state")
    if state == "applies":
        return ("blocked", BLOCK_CHECKS_FAILED) if patch_checks.failed(checks) else ("ready", None)
    if state == "conflict":
        return "blocked", BLOCK_BASE_CONFLICT
    return "blocked", BLOCK_BASE_UNVERIFIED


async def prepare_candidate(session: AsyncSession, patch_id: uuid.UUID, *, seeds_root: Path | None = None) -> dict[str, Any]:
    """Готовит кандидата принятого патча. Повтор возвращает ту же запись; заблокированный пересматривается по текущей базе."""
    patch = (await session.execute(select(PatchRow).where(PatchRow.patch_id == patch_id).with_for_update())).scalar_one_or_none()
    if patch is None:
        raise SwarmError(ErrorCode.not_found)
    if patch.state != "accepted" or patch.approval_id is None:
        raise SwarmError(ErrorCode.state_conflict)  # кандидат — только из принятого патча; предложенный и отклонённый не годятся
    base_check = patch_check.check_against_seed(patch.diff_text, patch.base_label, seeds_root)
    checks = await asyncio.to_thread(patch_checks.run_checks, patch.diff_text, patch.base_label, seeds_root) if base_check.get("state") == "applies" else []
    state, reason = _verdict(base_check, checks)
    digest = candidate_digest(patch)
    values = {
        "candidate_id": uuid.uuid4(), "patch_id": patch.patch_id, "candidate_digest": digest, "patch_digest": patch.digest,
        "base_label": patch.base_label, "files": patch.files, "base_check": base_check, "checks": checks, "state": state, "block_reason": reason,
    }
    inserted = (
        await session.execute(
            pg_insert(PatchCandidateRow).values(**values).on_conflict_do_nothing(index_elements=[PatchCandidateRow.patch_id]).returning(PatchCandidateRow.candidate_id)
        )
    ).scalar_one_or_none()
    row = (await session.execute(select(PatchCandidateRow).where(PatchCandidateRow.patch_id == patch.patch_id).with_for_update())).scalar_one()
    changed = (row.state, row.block_reason, row.base_check, row.checks) != (state, reason, base_check, checks)
    if inserted is None and row.state == "blocked" and changed:  # готовый кандидат неизменяем; заблокированный отражает последнюю проверку
        row.state, row.block_reason, row.base_check, row.checks = state, reason, base_check, checks
        row.revision += 1
        await session.flush()
    await session.refresh(row)
    return _view(row)
