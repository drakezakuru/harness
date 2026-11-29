"""B9: патч агента — записать, показать владельцу, принять или отклонить.

Принятие — только отметка «этот diff годится» под согласием C05 `patch_accept` на точный digest. Патч нигде не применяется
и не выкладывается: выкладка — отдельное согласие `deploy` и не здесь (→ п. B41, A19).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.patches import assert_patch_allowed
from swarmdeck.core.models.patches import PatchRow
from swarmdeck.services import approvals, patch_check
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.types import int_to_rev

SUMMARY_LIMIT = 512


def _invalid(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def parse_diff(diff: str) -> list[dict[str, Any]]:
    """Файлы и число добавленных/удалённых строк из unified diff (`diff -ruN`, `git diff`); границы hunk — по счётчикам `@@`."""
    files: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    old_path: str | None = None
    old_left = new_left = 0
    for line in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                new_left -= 1
                current["additions"] += 1  # type: ignore[index]
            elif line.startswith("-"):
                old_left -= 1
                current["deletions"] += 1  # type: ignore[index]
            elif line.startswith("\\"):
                pass
            else:
                old_left -= 1
                new_left -= 1
            continue
        if line.startswith("--- "):
            old_path = _path(line[4:])
        elif line.startswith("+++ "):
            new_path = _path(line[4:])
            path = new_path if new_path != "/dev/null" else old_path
            if path is None or path == "/dev/null":
                raise _invalid("diff")
            current = {"path": path, "additions": 0, "deletions": 0}
            files.append(current)
        elif (hunk := _HUNK.match(line)) is not None:
            if current is None:
                raise _invalid("diff")
            old_left = int(hunk.group(1) if hunk.group(1) is not None else 1)
            new_left = int(hunk.group(2) if hunk.group(2) is not None else 1)
    if not files:
        raise _invalid("diff")
    return files


def _path(raw: str) -> str:
    raw = raw.split("\t", 1)[0].strip()
    if raw == "/dev/null":
        return raw
    if raw.startswith(("a/", "b/")):
        return raw[2:]
    return raw


def _view(row: PatchRow, *, with_diff: bool) -> dict[str, Any]:
    data = {
        "patch_id": str(row.patch_id),
        "task_id": str(row.task_id) if row.task_id else None,
        "run_id": str(row.run_id) if row.run_id else None,
        "base_label": row.base_label,
        "summary": row.summary,
        "digest": row.digest,
        "files": row.files,
        "additions": row.additions,
        "deletions": row.deletions,
        "state": row.state,
        "revision": int_to_rev(row.revision),
        "created_at": row.created_at.isoformat().replace("+00:00", "Z"),
        "decided_at": row.decided_at.isoformat().replace("+00:00", "Z") if row.decided_at else None,
    }
    if with_diff:
        data["diff"] = row.diff_text
    return data


async def propose_patch(
    session: AsyncSession,
    *,
    diff: str,
    base_label: str,
    summary: str,
    task_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Сохраняет предложенный патч; тот же diff на той же базе возвращает прежнюю запись."""
    summary = summary.strip()
    base_label = base_label.strip()
    if not summary or len(summary) > SUMMARY_LIMIT:
        raise _invalid("summary")
    if not base_label or len(base_label) > 128:
        raise _invalid("base_label")
    files = parse_diff(diff)
    try:
        header_paths = {path for item in patch_check.parse_files(diff) for path in (item.old_path, item.new_path) if path != "/dev/null"}
        assert_patch_allowed(diff, sorted(header_paths | {item["path"] for item in files}))  # и старая, и новая сторона каждого файла
    except GuardViolation as violation:
        raise error_from_guard(violation) from violation
    digest = "sha256:" + hashlib.sha256(diff.encode("utf-8")).hexdigest()
    values = {
        "patch_id": uuid.uuid4(), "task_id": task_id, "run_id": run_id, "base_label": base_label, "summary": summary,
        "diff_text": diff, "digest": digest, "files": files,
        "additions": sum(item["additions"] for item in files), "deletions": sum(item["deletions"] for item in files),
    }
    stmt = (
        pg_insert(PatchRow).values(**values)
        .on_conflict_do_nothing(index_elements=[PatchRow.digest, PatchRow.base_label])
        .returning(PatchRow.patch_id)
    )
    patch_id = (await session.execute(stmt)).scalar_one_or_none()
    if patch_id is None:
        patch_id = (await session.execute(
            select(PatchRow.patch_id).where(PatchRow.digest == digest, PatchRow.base_label == base_label)
        )).scalar_one()
    return await get_patch(session, patch_id, with_diff=False)


async def list_patches(session: AsyncSession, *, limit: int = 20) -> list[dict[str, Any]]:
    rows = await session.scalars(select(PatchRow).order_by(PatchRow.created_at.desc(), PatchRow.patch_id).limit(limit))
    return [_view(row, with_diff=False) for row in rows]


async def get_patch(
    session: AsyncSession, patch_id: uuid.UUID, *, with_diff: bool = True, seeds_root: Path | None = None
) -> dict[str, Any]:
    row = await session.get(PatchRow, patch_id, populate_existing=True)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    view = _view(row, with_diff=with_diff)
    if with_diff:
        view["base_check"] = patch_check.check_against_seed(row.diff_text, row.base_label, seeds_root)
    return view


async def decide_patch(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    patch_id: uuid.UUID,
    accept: bool,
    expected_revision: int,
    operation_id: uuid.UUID,
    seeds_root: Path | None = None,
) -> dict[str, Any]:
    """Решение владельца. Принятие расходует согласие `patch_accept` на этот digest; deploy оно не создаёт и не запускает."""
    row = (await session.execute(select(PatchRow).where(PatchRow.patch_id == patch_id).with_for_update())).scalar_one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if row.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(row.revision))
    if row.state != "proposed":
        raise SwarmError(ErrorCode.state_conflict)
    if accept and patch_check.check_against_seed(row.diff_text, row.base_label, seeds_root)["state"] == "conflict":
        raise SwarmError(ErrorCode.state_conflict)  # заготовка изменилась после работы кодера: нужен свежий патч
    if accept:
        target = approvals.ActionTarget(
            ApprovalKind.patch_accept, row.patch_id, row.revision,
            approvals.hash_action(ApprovalKind.patch_accept, row.patch_id, row.revision, {"digest": row.digest, "base": row.base_label}),
        )
        approval = await approvals.create_approval(session, owner_id=owner_id, target=target, approved=True)
        await approvals.consume(session, owner_id=owner_id, approval_id=approval.approval_id, target=target, operation_id=operation_id)
        row.approval_id = approval.approval_id
    row.state = "accepted" if accept else "rejected"
    row.revision += 1
    row.decided_at = func.now()
    await session.flush()
    return await get_patch(session, patch_id, with_diff=False)
