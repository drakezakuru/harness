"""Приглашённые и наблюдатели: приглашения, вход по паролю, доступ к сессиям чата (решения владельца 2026-11-03).

Приглашает владелец или автор сессии; приглашённый дальше не приглашает. Отзыв доступа гасит cookie-сессии
участника, история остаётся. Наблюдатель — только чтение всех сессий, с маскировкой проекта.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.owner_auth import LoginAttemptRow
from swarmdeck.services import roles
from swarmdeck.services.owner_sessions import (
    BLOCK_FOR,
    MAX_PASSWORD,
    MIN_PASSWORD,
    hash_token,
    login_blocked,
)
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import format_time

INVITATION_TTL = timedelta(days=7)
SESSION_TTL = timedelta(hours=12)
LOGIN_PATTERN = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
_HASHER = PasswordHasher()
_DUMMY_HASH = _HASHER.hash("dummy-password-for-timing")


@dataclass(frozen=True)
class Member:
    id: uuid.UUID
    login: str
    observer: bool


@dataclass(frozen=True)
class IssuedMemberSession:
    token: str
    csrf_token: str
    expires_at: datetime


def _invalid(field: str, code: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def clean_credentials(login: object, password: object) -> tuple[str, str]:
    if not isinstance(login, str) or not LOGIN_PATTERN.match(login):
        raise _invalid("login", "invalid")
    if not isinstance(password, str) or not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise _invalid("password", "invalid")
    return login, password


async def _verify(stored: str | None, password: str) -> bool:
    try:
        return bool(await asyncio.to_thread(_HASHER.verify, stored or _DUMMY_HASH, password)) and stored is not None
    except (VerificationError, InvalidHashError):
        return False


async def create_invitation(
    session: AsyncSession, *, session_id: uuid.UUID | None, inviter_id: uuid.UUID,
) -> dict[str, Any]:
    token = secrets.token_urlsafe(32)
    invitation_id = uuid.uuid4()
    expires_at = (await session.execute(text("SELECT clock_timestamp() + :ttl"), {"ttl": INVITATION_TTL})).scalar_one()
    await session.execute(text(
        "INSERT INTO member_invitations (id, token_hash, session_id, access, inviter_id, expires_at) "
        "VALUES (:i, :h, :s, :a, :u, :e)"
    ), {
        "i": invitation_id, "h": hash_token(token), "s": session_id, "a": "write" if session_id else "observe",
        "u": inviter_id, "e": expires_at,
    })
    return {
        "id": str(invitation_id), "token": token, "access": "write" if session_id else "observe",
        "session_id": str(session_id) if session_id else None, "expires_at": format_time(expires_at),
    }


async def revoke_invitation(session: AsyncSession, invitation_id: uuid.UUID, *, session_id: uuid.UUID | None) -> None:
    result = await session.execute(text(
        "UPDATE member_invitations SET revoked_at = now() WHERE id = :i AND session_id IS NOT DISTINCT FROM :s "
        "AND revoked_at IS NULL AND accepted_at IS NULL"
    ), {"i": invitation_id, "s": session_id})
    if result.rowcount != 1:
        raise SwarmError(ErrorCode.not_found)


async def accept_invitation(session: AsyncSession, *, token: str, login: str, password: str) -> Member:
    """Новый логин создаётся с паролем; существующий принимает приглашение только при верном пароле."""
    row = (await session.execute(text(
        "SELECT id, session_id, access, inviter_id FROM member_invitations WHERE token_hash = :h "
        "AND revoked_at IS NULL AND accepted_at IS NULL AND expires_at > clock_timestamp() FOR UPDATE"
    ), {"h": hash_token(token)})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    existing = (await session.execute(text(
        "SELECT id, password_hash, observer, disabled_at FROM members WHERE login = :l FOR UPDATE"
    ), {"l": login})).one_or_none()
    if existing is None:
        member_id = uuid.uuid4()
        digest = await asyncio.to_thread(_HASHER.hash, password)
        await session.execute(text(
            "INSERT INTO members (id, login, password_hash, observer, created_by) VALUES (:i, :l, :p, :o, :c)"
        ), {"i": member_id, "l": login, "p": digest, "o": row.access == "observe", "c": row.inviter_id})
        observer = row.access == "observe"
    else:
        if existing.disabled_at is not None or not await _verify(existing.password_hash, password):
            raise SwarmError(ErrorCode.unauthenticated)
        member_id, observer = existing.id, existing.observer or row.access == "observe"
        if observer and not existing.observer:
            await session.execute(text("UPDATE members SET observer = true WHERE id = :i"), {"i": member_id})
    if row.session_id is not None:
        await session.execute(text(
            "INSERT INTO member_grants (member_id, session_id, invited_by) VALUES (:m, :s, :u) "
            "ON CONFLICT (member_id, session_id) DO UPDATE SET revoked_at = NULL, invited_by = EXCLUDED.invited_by"
        ), {"m": member_id, "s": row.session_id, "u": row.inviter_id})
    await session.execute(text(
        "UPDATE member_invitations SET accepted_by = :m, accepted_at = now() WHERE id = :i"
    ), {"m": member_id, "i": row.id})
    return Member(member_id, login, observer)


async def list_members(session: AsyncSession, session_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (await session.execute(text(
        "SELECT m.id, m.login, g.invited_by, g.created_at FROM member_grants g JOIN members m ON m.id = g.member_id "
        "WHERE g.session_id = :s AND g.revoked_at IS NULL AND m.disabled_at IS NULL ORDER BY g.created_at"
    ), {"s": session_id})).all()
    return [{"member_id": str(r.id), "login": r.login, "invited_by": str(r.invited_by), "created_at": format_time(r.created_at)} for r in rows]


async def _revoke_logins(session: AsyncSession, member_id: uuid.UUID) -> None:
    await session.execute(text(
        "UPDATE member_login_sessions SET revoked_at = now() WHERE member_id = :m AND revoked_at IS NULL"
    ), {"m": member_id})


async def revoke_access(session: AsyncSession, *, session_id: uuid.UUID, member_id: uuid.UUID) -> None:
    result = await session.execute(text(
        "UPDATE member_grants SET revoked_at = now() WHERE member_id = :m AND session_id = :s AND revoked_at IS NULL"
    ), {"m": member_id, "s": session_id})
    if result.rowcount != 1:
        raise SwarmError(ErrorCode.not_found)
    await _revoke_logins(session, member_id)


async def disable_member(session: AsyncSession, member_id: uuid.UUID) -> None:
    result = await session.execute(text(
        "UPDATE members SET disabled_at = COALESCE(disabled_at, now()) WHERE id = :m"
    ), {"m": member_id})
    if result.rowcount != 1:
        raise SwarmError(ErrorCode.not_found)
    await _revoke_logins(session, member_id)


async def granted_sessions(session: AsyncSession, member: Member) -> list[dict[str, Any]]:
    """Сессии участника: наблюдатель видит все, приглашённый — только свои доступы."""
    rows = (await session.execute(text(
        "SELECT s.id, s.title, s.project_id, s.archived_at, s.created_at FROM chat_sessions s "
        "WHERE :obs OR s.id IN (SELECT session_id FROM member_grants WHERE member_id = :m AND revoked_at IS NULL) "
        "ORDER BY s.created_at DESC LIMIT 200"
    ), {"obs": member.observer, "m": member.id})).all()
    return [{
        "id": str(r.id), "title": r.title, "project_id": str(r.project_id) if r.project_id else None,
        "archived_at": format_time(r.archived_at) if r.archived_at else None, "created_at": format_time(r.created_at),
        "role": roles.Role.observer.value if member.observer else roles.Role.invited.value,
    } for r in rows]


async def role_in_session(session: AsyncSession, member: Member, session_id: uuid.UUID) -> roles.Role:
    granted = (await session.execute(text(
        "SELECT 1 FROM member_grants WHERE member_id = :m AND session_id = :s AND revoked_at IS NULL"
    ), {"m": member.id, "s": session_id})).first() is not None
    if granted:
        return roles.Role.invited
    return roles.Role.observer if member.observer else roles.Role.other


async def session_project(session: AsyncSession, session_id: uuid.UUID) -> uuid.UUID | None:
    row = (await session.execute(text("SELECT project_id FROM chat_sessions WHERE id = :s"), {"s": session_id})).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row.project_id


async def session_tasks(session: AsyncSession, session_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (await session.execute(text(
        "SELECT t.id, t.role, t.state, t.updated_at FROM tasks t JOIN swarm_plans p ON p.root_task_id = t.root_id "
        "WHERE p.session_id = :s ORDER BY t.updated_at DESC LIMIT 200"
    ), {"s": session_id})).all()
    return [{"task_id": str(r.id), "role": r.role, "state": r.state, "updated_at": format_time(r.updated_at)} for r in rows]


async def task_session(session: AsyncSession, member: Member, task_id: uuid.UUID) -> tuple[uuid.UUID, roles.Role] | None:
    """Чат-сессия, через которую участник видит задачу (приглашённый приоритетнее наблюдателя)."""
    rows = (await session.execute(text(
        "SELECT p.session_id, EXISTS (SELECT 1 FROM member_grants g WHERE g.member_id = :m AND g.session_id = p.session_id "
        "AND g.revoked_at IS NULL) AS granted FROM tasks t JOIN swarm_plans p ON p.root_task_id = t.root_id "
        "WHERE t.id = :t AND p.session_id IS NOT NULL ORDER BY 2 DESC"
    ), {"m": member.id, "t": task_id})).all()
    for row in rows:
        if row.granted:
            return row.session_id, roles.Role.invited
        if member.observer:
            return row.session_id, roles.Role.observer
    return None


async def visible_projects(session: AsyncSession, member: Member) -> set[uuid.UUID] | None:
    """Проекты истории решений: None — все (наблюдатель)."""
    if member.observer:
        return None
    rows = (await session.execute(text(
        "SELECT DISTINCT s.project_id FROM chat_sessions s JOIN member_grants g ON g.session_id = s.id "
        "WHERE g.member_id = :m AND g.revoked_at IS NULL AND s.project_id IS NOT NULL"
    ), {"m": member.id})).all()
    return {r.project_id for r in rows}


class MemberSessions:
    """Вход участника: cookie-сессия, CSRF как у владельца, блокировка перебора по паре логин+клиент."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], *, csrf_key: bytes) -> None:
        if len(csrf_key) < 32:
            raise ValueError("csrf_key")
        self.sessionmaker, self._csrf_key = sessionmaker, csrf_key
        self._slots = asyncio.Semaphore(2)

    def csrf_for(self, token: str) -> str:
        return hmac.new(self._csrf_key, b"member:" + token.encode("utf-8"), hashlib.sha256).hexdigest()

    def csrf_valid(self, token: str, presented: str | None) -> bool:
        return presented is not None and hmac.compare_digest(self.csrf_for(token).encode(), presented.encode("utf-8", errors="replace"))

    async def login(self, login: str, password: str, *, client_key: str) -> tuple[Member, IssuedMemberSession]:
        key = f"member:{login}:{client_key}"
        async with self._slots, transaction(self.sessionmaker) as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": key})
            now = await session.scalar(text("SELECT clock_timestamp()"))
            if await login_blocked(session, key, now):
                raise SwarmError(ErrorCode.rate_limited, retry_after_ms=int(BLOCK_FOR.total_seconds() * 1000))
            row = (await session.execute(text(
                "SELECT id, password_hash, observer FROM members WHERE login = :l AND disabled_at IS NULL"
            ), {"l": login})).one_or_none()
            good = await _verify(row.password_hash if row else None, password)
            session.add(LoginAttemptRow(attempt_id=uuid.uuid4(), client_key=key, succeeded=good, at=now))
            issued = await self._issue(session, row.id, now) if good else None
        if issued is None:
            raise SwarmError(ErrorCode.unauthenticated)
        return Member(row.id, login, row.observer), issued

    async def issue_for(self, member: Member) -> IssuedMemberSession:
        async with transaction(self.sessionmaker) as session:
            now = await session.scalar(text("SELECT clock_timestamp()"))
            return await self._issue(session, member.id, now)

    async def _issue(self, session: AsyncSession, member_id: uuid.UUID, now: datetime) -> IssuedMemberSession:
        token = secrets.token_urlsafe(32)
        expires_at = now + SESSION_TTL
        await session.execute(text(
            "INSERT INTO member_login_sessions (session_id, member_id, token_hash, expires_at) VALUES (:i, :m, :h, :e)"
        ), {"i": uuid.uuid4(), "m": member_id, "h": hash_token(token), "e": expires_at})
        return IssuedMemberSession(token, self.csrf_for(token), expires_at)

    async def authenticate(self, token: str) -> Member:
        async with transaction(self.sessionmaker) as session:
            row = (await session.execute(text(
                "SELECT m.id, m.login, m.observer FROM member_login_sessions s JOIN members m ON m.id = s.member_id "
                "WHERE s.token_hash = :h AND s.revoked_at IS NULL AND s.expires_at > clock_timestamp() "
                "AND m.disabled_at IS NULL"
            ), {"h": hash_token(token)})).one_or_none()
        if row is None:
            raise SwarmError(ErrorCode.unauthenticated)
        return Member(row.id, row.login, row.observer)

    async def logout(self, token: str) -> None:
        async with transaction(self.sessionmaker) as session:
            await session.execute(text(
                "UPDATE member_login_sessions SET revoked_at = now() WHERE token_hash = :h AND revoked_at IS NULL"
            ), {"h": hash_token(token)})
