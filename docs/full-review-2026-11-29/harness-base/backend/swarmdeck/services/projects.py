"""Проекты-папки: CRUD, список сессий проекта. «Без проекта» — chat_sessions.project_id IS NULL."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import masking, roles
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import format_time

NAME_MAX = 120


def clean_name(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > NAME_MAX:
        raise SwarmError(ErrorCode.validation_error)
    return value.strip()


def _row(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id), "name": row.name, "author_id": str(row.author_id),
        "archived_at": format_time(row.archived_at) if row.archived_at else None,
        "created_at": format_time(row.created_at),
    }


async def list_projects(session: AsyncSession, *, include_archived: bool) -> list[dict[str, Any]]:
    rows = (await session.execute(text(
        "SELECT id, name, author_id, archived_at, created_at FROM projects "
        "WHERE (:all OR archived_at IS NULL) ORDER BY created_at DESC LIMIT 500"
    ), {"all": include_archived})).all()
    return [_row(r) for r in rows]


async def get_project(session: AsyncSession, project_id: uuid.UUID) -> dict[str, Any]:
    row = (await session.execute(text(
        "SELECT id, name, author_id, archived_at, created_at FROM projects WHERE id = :i"
    ), {"i": project_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _row(row)


async def create_project(session: AsyncSession, *, name: object, author_id: uuid.UUID) -> dict[str, Any]:
    project_id = uuid.uuid4()
    await session.execute(text(
        "INSERT INTO projects (id, name, author_id) VALUES (:i, :n, :a)"
    ), {"i": project_id, "n": clean_name(name), "a": author_id})
    await session.execute(text("INSERT INTO project_settings (project_id, updated_by) VALUES (:i, :a)"), {"i": project_id, "a": author_id})
    return await get_project(session, project_id)


async def update_project(session: AsyncSession, project_id: uuid.UUID, *, name: object | None, archived: bool | None) -> dict[str, Any]:
    await get_project(session, project_id)
    if name is not None:
        await session.execute(text("UPDATE projects SET name = :n WHERE id = :i"), {"n": clean_name(name), "i": project_id})
    if archived is not None:
        await session.execute(text(
            "UPDATE projects SET archived_at = CASE WHEN :a THEN COALESCE(archived_at, now()) ELSE NULL END WHERE id = :i"
        ), {"a": archived, "i": project_id})
    return await get_project(session, project_id)


async def delete_project(session: AsyncSession, project_id: uuid.UUID) -> None:
    """Сессии проекта не удаляются: FK ON DELETE SET NULL переводит их в «Без проекта»."""
    await get_project(session, project_id)
    await session.execute(text("DELETE FROM projects WHERE id = :i"), {"i": project_id})


async def list_sessions(session: AsyncSession, project_id: uuid.UUID | None) -> list[dict[str, Any]]:
    rows = (await session.execute(text(
        "SELECT id, title, created_by, archived_at, created_at, project_id, mode FROM chat_sessions "
        "WHERE project_id IS NOT DISTINCT FROM :p ORDER BY created_at DESC LIMIT 200"
    ), {"p": project_id})).all()
    return [{
        "id": str(r.id), "title": r.title, "author_id": str(r.created_by), "project_id": str(r.project_id) if r.project_id else None,
        "archived_at": format_time(r.archived_at) if r.archived_at else None, "created_at": format_time(r.created_at),
        "mode": r.mode,
    } for r in rows]


def status_only(items: list[dict[str, Any]], principal: uuid.UUID) -> list[dict[str, Any]]:
    """Чужие сессии показываются как статус: без заголовка."""
    if roles.enabled():
        return [i if i["author_id"] == str(principal) else {**i, "title": "", "foreign": True} for i in items]
    return items


async def create_session(session: AsyncSession, project_id: uuid.UUID, *, title: object, author_id: uuid.UUID) -> dict[str, Any]:
    await get_project(session, project_id)
    session_id = uuid.uuid4()
    await session.execute(text(
        "INSERT INTO chat_sessions (id, created_by, title, project_id) VALUES (:i, :a, :t, :p)"
    ), {"i": session_id, "a": author_id, "t": title if isinstance(title, str) else "", "p": project_id})
    return next(s for s in await list_sessions(session, project_id) if s["id"] == str(session_id))


async def require_session_author(
    session: AsyncSession, session_id: uuid.UUID, principal: uuid.UUID, action: roles.Action = roles.Action.manage,
) -> None:
    row = (await session.execute(text(
        "SELECT s.created_by, p.author_id FROM chat_sessions s LEFT JOIN projects p ON p.id = s.project_id WHERE s.id = :i"
    ), {"i": session_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    roles.require(roles.author_role(principal, row.created_by, row.author_id), action)


async def update_session(
    session: AsyncSession, session_id: uuid.UUID, *, title: object | None, archived: bool | None,
    mode: object | None = None,
) -> None:
    found = (await session.execute(text("SELECT 1 FROM chat_sessions WHERE id = :i"), {"i": session_id})).one_or_none()
    if found is None:
        raise SwarmError(ErrorCode.not_found)
    if title is not None:
        await session.execute(text("UPDATE chat_sessions SET title = :t WHERE id = :i"), {"t": clean_name(title), "i": session_id})
    if archived is not None:
        await session.execute(text(
            "UPDATE chat_sessions SET archived_at = CASE WHEN :a THEN COALESCE(archived_at, now()) ELSE NULL END WHERE id = :i"
        ), {"a": archived, "i": session_id})
    if mode is not None:
        from swarmdeck.services import session_guard

        value = session_guard.validate_mode(mode)
        await session.execute(text("UPDATE chat_sessions SET mode = :m WHERE id = :i"), {"m": value, "i": session_id})
        if value != "full_access":
            # «Всегда» относилось к прежнему режиму; в новом спросим заново.
            await session_guard.remove_grants(session, session_id)


WORKDIR_MAX = 1024
MODEL_MAX = 200


async def session_context(session: AsyncSession, session_id: uuid.UUID) -> dict[str, Any]:
    """Проект/режим/рабочая папка сессии — для границы и снапшота перед полным доступом."""
    row = (await session.execute(text(
        "SELECT s.id, s.project_id, s.mode, ps.workdir FROM chat_sessions s "
        "LEFT JOIN project_settings ps ON ps.project_id = s.project_id WHERE s.id = :i"
    ), {"i": session_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return {
        "session_id": str(row.id), "project_id": str(row.project_id) if row.project_id else None,
        "mode": row.mode, "workdir": row.workdir,
    }


def validate_workdir(value: object) -> str | None:
    if value is None or value == "":
        return None
    if (
        not isinstance(value, str) or len(value) > WORKDIR_MAX or "\x00" in value
        or not value.startswith("/") or ".." in value.split("/")
    ):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="workdir", code="invalid_path")])
    return value.rstrip("/") or "/"


def validate_model(value: object) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > MODEL_MAX or not value.isprintable():
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="default_model", code="invalid_model")])
    return value


def _settings(row: Any) -> dict[str, Any]:
    return {
        "project_id": str(row.project_id), "mask_enabled": row.mask_enabled, "mask_patterns": row.mask_patterns,
        "workdir": row.workdir, "default_model": row.default_model,
        "updated_at": format_time(row.updated_at),
    }


async def get_settings(session: AsyncSession, project_id: uuid.UUID) -> dict[str, Any]:
    row = (await session.execute(text(
        "SELECT project_id, mask_enabled, mask_patterns, workdir, default_model, updated_at "
        "FROM project_settings WHERE project_id = :i"
    ), {"i": project_id})).one_or_none()
    if row is None:
        await get_project(session, project_id)
        await session.execute(text("INSERT INTO project_settings (project_id) VALUES (:i) ON CONFLICT DO NOTHING"), {"i": project_id})
        return await get_settings(session, project_id)
    return _settings(row)


async def put_settings(
    session: AsyncSession, project_id: uuid.UUID, *, mask_enabled: bool, mask_patterns: object,
    workdir: object, default_model: object, actor_id: uuid.UUID,
) -> dict[str, Any]:
    patterns = masking.validate_patterns(mask_patterns)
    path, model = validate_workdir(workdir), validate_model(default_model)
    await get_settings(session, project_id)
    await session.execute(text(
        "UPDATE project_settings SET mask_enabled = :m, mask_patterns = CAST(:p AS jsonb), workdir = :w, "
        "default_model = :d, updated_by = :u, updated_at = now() WHERE project_id = :i"
    ), {"m": mask_enabled, "p": json.dumps(patterns), "w": path, "d": model, "u": actor_id, "i": project_id})
    return await get_settings(session, project_id)


async def display_patterns(session: AsyncSession, project_id: uuid.UUID | None) -> list[str]:
    """Шаблоны для проекции: пусто, если маскировка выключена или проекта нет."""
    if project_id is None:
        return []
    row = (await session.execute(text(
        "SELECT mask_enabled, mask_patterns FROM project_settings WHERE project_id = :i"
    ), {"i": project_id})).one_or_none()
    return list(row.mask_patterns) if row is not None and row.mask_enabled else []
