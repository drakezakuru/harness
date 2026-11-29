"""Вход владельца: пароль argon2id, cookie-сессии, CSRF, блокировка по клиенту (09 «Вход»).

Токен сессии — случайный, в БД только sha256. CSRF-токен — HMAC от токена сессии серверным ключом (без хранения).
Блок: 5 неверных паролей за 15 минут с одного клиента → 30 минут отказа (даже при верном пароле).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.owner_auth import (
    LoginAttemptRow,
    OwnerCredentialRow,
    OwnerSessionRow,
    TelegramLoginRow,
)
from swarmdeck.services.common import database_errors
from swarmdeck.wire.errors import ErrorCode, SwarmError

MIN_PASSWORD = 8  # решение владельца 2026-10-21: 10 было произвольным порогом, 8 — минимум
MAX_PASSWORD = 256
FAIL_LIMIT = 5
FAIL_WINDOW = timedelta(minutes=15)
BLOCK_FOR = timedelta(minutes=30)
REMEMBER_TTL = timedelta(days=30)
REMEMBER_MAX = timedelta(days=90)  # абсолютный срок «запомнить меня»: активность продлевает окно, но не дольше этого от входа
SESSION_TTL = timedelta(hours=12)
TOUCH_EVERY = timedelta(minutes=1)
MAX_CONCURRENT_LOGINS = 2  # Argon2 тяжёлый: одновременно не больше двух проверок на процесс
MAX_WAITING_LOGINS = 16  # очередь длиннее — сразу отказ, чтобы поток попыток не занял все соединения с БД
AUTH_HISTORY_KEEP = timedelta(days=7)  # попытки входа и закончившиеся сессии хранятся неделю: окно блокировки — 45 минут
TELEGRAM_REPLAY_TTL = timedelta(days=2)  # дольше срока годности подписи (сутки)
_HASHER = PasswordHasher()
_DUMMY_HASH = _HASHER.hash("dummy-password-for-timing")


@dataclass(frozen=True)
class IssuedSession:
    token: str
    csrf_token: str
    expires_at: datetime
    remember: bool


@dataclass(frozen=True)
class SessionInfo:
    owner_id: uuid.UUID
    expires_at: datetime
    remember: bool = False


def hash_token(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


async def login_blocked(session: AsyncSession, client_key: str, now: datetime) -> bool:
    rows = (
        await session.execute(
            select(LoginAttemptRow.at, LoginAttemptRow.succeeded)
            .where(LoginAttemptRow.client_key == client_key, LoginAttemptRow.at > now - FAIL_WINDOW - BLOCK_FOR)
            .order_by(LoginAttemptRow.at)
        )
    ).all()
    failures: list[datetime] = []
    block_start: datetime | None = None
    for at, ok in rows:
        if ok:
            failures.clear()
            block_start = None
            continue
        failures.append(at)
        if len(failures) >= FAIL_LIMIT and at - failures[-FAIL_LIMIT] <= FAIL_WINDOW:
            block_start = at
    return block_start is not None and now < block_start + BLOCK_FOR


class OwnerSessions:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], *, owner_id: uuid.UUID, csrf_key: bytes
    ) -> None:
        if len(csrf_key) < 32:
            raise ValueError("csrf_key")
        self.sessionmaker, self.owner_id, self._csrf_key = sessionmaker, owner_id, csrf_key
        self.csrf_key = csrf_key
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_LOGINS)
        self._queued = 0

    def csrf_for(self, token: str) -> str:
        return hmac.new(self._csrf_key, token.encode("utf-8"), hashlib.sha256).hexdigest()

    def csrf_valid(self, token: str, presented: str | None) -> bool:
        # сравнение байтов: строка с не-ASCII символами давала TypeError (503 вместо отказа)
        return presented is not None and hmac.compare_digest(self.csrf_for(token).encode(), presented.encode("utf-8", errors="replace"))

    @database_errors
    async def set_password(self, session: AsyncSession, password: str) -> None:
        """Смена пароля гасит все сессии."""
        if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
            raise SwarmError(ErrorCode.validation_error)
        digest = await asyncio.to_thread(_HASHER.hash, password)
        row = await session.get(OwnerCredentialRow, self.owner_id, with_for_update=True)
        if row is None:
            session.add(OwnerCredentialRow(owner_id=self.owner_id, password_hash=digest))
        else:
            row.password_hash, row.revision, row.updated_at = digest, row.revision + 1, func.now()
        await session.flush()
        await self._revoke_all(session)

    async def _revoke_all(self, session: AsyncSession) -> int:
        result = await session.execute(
            update(OwnerSessionRow)
            .where(OwnerSessionRow.owner_id == self.owner_id, OwnerSessionRow.revoked_at.is_(None))
            .values(revoked_at=func.now())
        )
        return result.rowcount or 0

    async def _blocked(self, session: AsyncSession, client_key: str, now: datetime) -> bool:
        return await login_blocked(session, client_key, now)

    async def _admit(self) -> None:
        """Место в очереди проверок пароля; переполнение — отказ без обращения к БД."""
        if self._queued >= MAX_WAITING_LOGINS:
            raise SwarmError(ErrorCode.rate_limited, retry_after_ms=1000)
        self._queued += 1
        try:
            await self._slots.acquire()
        finally:
            self._queued -= 1

    @staticmethod
    async def _serialize(session: AsyncSession, client_key: str) -> None:
        """Попытки одного клиента идут строго по очереди: параллельный залп не проходит предварительную проверку блокировки одновременно."""
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"owner-login:{client_key}"})

    @database_errors
    async def login(self, password: str, *, client_key: str, remember: bool) -> IssuedSession:
        if not isinstance(password, str) or not 1 <= len(password) <= MAX_PASSWORD:
            raise SwarmError(ErrorCode.unauthenticated)
        await self._admit()
        try:
            return await self._login(password, client_key=client_key, remember=remember)
        finally:
            self._slots.release()

    async def _login(self, password: str, *, client_key: str, remember: bool) -> IssuedSession:
        async with transaction(self.sessionmaker) as session:
            await self._serialize(session, client_key)
            now = await session.scalar(select(func.clock_timestamp()))
            if await self._blocked(session, client_key, now):
                raise SwarmError(ErrorCode.rate_limited, retry_after_ms=int(BLOCK_FOR.total_seconds() * 1000))
            row = await session.get(OwnerCredentialRow, self.owner_id)
            stored = row.password_hash if row is not None else _DUMMY_HASH
            try:
                good = await asyncio.to_thread(_HASHER.verify, stored, password) and row is not None
            except (VerificationError, InvalidHashError):
                good = False
            if good:  # пароль могли сменить, пока шла проверка: сессия со старым паролем не выдаётся
                current = await session.scalar(
                    select(OwnerCredentialRow.revision).where(OwnerCredentialRow.owner_id == self.owner_id).with_for_update(read=True)
                )
                good = current == row.revision
            session.add(LoginAttemptRow(attempt_id=uuid.uuid4(), client_key=client_key, succeeded=good, at=now))
            if not good:
                issued = None
            else:
                issued = self._issue(session, now, remember)
        if issued is None:
            raise SwarmError(ErrorCode.unauthenticated)  # отказ фиксируется отдельной транзакцией выше
        return issued

    @database_errors
    async def login_trusted(self, *, client_key: str, remember: bool, fingerprint: str | None = None) -> IssuedSession:
        """Вход после внешней проверки личности (Telegram): пароль не нужен, блокировка по клиенту действует; один и тот же подписанный
        набор данных принимается один раз (отпечаток запоминается), повтор — отказ и учитывается как неудачная попытка.
        Без отпечатка (собственный клиент бота внутри процесса: подписанных данных, которые можно перехватить, нет) повтор не проверяется."""
        async with transaction(self.sessionmaker) as session:
            await self._serialize(session, client_key)
            now = await session.scalar(select(func.clock_timestamp()))
            if await self._blocked(session, client_key, now):
                raise SwarmError(ErrorCode.rate_limited, retry_after_ms=int(BLOCK_FOR.total_seconds() * 1000))
            fresh = fingerprint is None or (
                await session.execute(
                    pg_insert(TelegramLoginRow).values(fingerprint=fingerprint).on_conflict_do_nothing().returning(TelegramLoginRow.fingerprint)
                )
            ).first() is not None
            session.add(LoginAttemptRow(attempt_id=uuid.uuid4(), client_key=client_key, succeeded=fresh, at=now))
            await session.execute(delete(TelegramLoginRow).where(TelegramLoginRow.seen_at < now - TELEGRAM_REPLAY_TTL))
            issued = self._issue(session, now, remember) if fresh else None
        if issued is None:
            raise SwarmError(ErrorCode.unauthenticated)
        return issued

    @database_errors
    async def record_failed_login(self, *, client_key: str) -> None:
        """Неверная подпись Telegram-входа считается неудачной попыткой этого клиента (как неверный пароль)."""
        async with transaction(self.sessionmaker) as session:
            await self._serialize(session, client_key)
            now = await session.scalar(select(func.clock_timestamp()))
            if await self._blocked(session, client_key, now):
                raise SwarmError(ErrorCode.rate_limited, retry_after_ms=int(BLOCK_FOR.total_seconds() * 1000))
            session.add(LoginAttemptRow(attempt_id=uuid.uuid4(), client_key=client_key, succeeded=False, at=now))

    def _issue(self, session: AsyncSession, now: datetime, remember: bool) -> IssuedSession:
        token = secrets.token_urlsafe(32)
        expires_at = now + (REMEMBER_TTL if remember else SESSION_TTL)
        session.add(
            OwnerSessionRow(
                session_id=uuid.uuid4(), owner_id=self.owner_id, token_hash=hash_token(token),
                remember=remember, created_at=now, last_seen_at=now, expires_at=expires_at,
            )
        )
        return IssuedSession(token, self.csrf_for(token), expires_at, remember)

    @database_errors
    async def authenticate(self, token: str) -> SessionInfo:
        """Возвращает владельца и срок; remember-сессия продлевается (не чаще раза в минуту), обычная живёт ≤ 12 ч."""
        async with transaction(self.sessionmaker) as session:
            now = await session.scalar(select(func.clock_timestamp()))
            row = await session.scalar(
                select(OwnerSessionRow).where(OwnerSessionRow.token_hash == hash_token(token)).with_for_update()
            )
            if row is None or row.revoked_at is not None or row.expires_at <= now or row.owner_id != self.owner_id:
                raise SwarmError(ErrorCode.unauthenticated)
            if row.remember and now - row.last_seen_at >= TOUCH_EVERY:
                row.last_seen_at, row.expires_at = now, min(now + REMEMBER_TTL, row.created_at + REMEMBER_MAX)
            return SessionInfo(row.owner_id, row.expires_at, row.remember)

    @database_errors
    async def logout(self, token: str) -> None:
        async with transaction(self.sessionmaker) as session:
            await session.execute(
                update(OwnerSessionRow)
                .where(OwnerSessionRow.token_hash == hash_token(token), OwnerSessionRow.revoked_at.is_(None))
                .values(revoked_at=func.now())
            )

    @database_errors
    async def logout_everywhere(self) -> int:
        async with transaction(self.sessionmaker) as session:
            return await self._revoke_all(session)


async def purge_auth_history(session: AsyncSession, *, limit: int = 1000) -> int:
    """Срок хранения (роль retention): попытки входа и сессии, закончившиеся или отозванные раньше недели. Пачкой, число удалённых."""
    from swarmdeck.core.models.owner_auth import LoginAttemptRow, OwnerSessionRow

    cutoff = (await session.scalar(select(func.clock_timestamp()))) - AUTH_HISTORY_KEEP
    attempts = (await session.execute(
        delete(LoginAttemptRow).where(LoginAttemptRow.attempt_id.in_(
            select(LoginAttemptRow.attempt_id).where(LoginAttemptRow.at < cutoff).limit(limit)
        ))
    )).rowcount
    sessions = (await session.execute(
        delete(OwnerSessionRow).where(OwnerSessionRow.session_id.in_(
            select(OwnerSessionRow.session_id).where(
                (OwnerSessionRow.expires_at < cutoff) | (OwnerSessionRow.revoked_at < cutoff)
            ).limit(limit)
        ))
    )).rowcount
    return int(attempts or 0) + int(sessions or 0)
