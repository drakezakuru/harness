"""Общие помощники сервисов: скрытие ошибок БД, разбор идентификаторов, время БД.

Вынесены из `tasks.py`, чтобы сервисы ресурсов и готовности могли вызываться из задач без циклического импорта.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import wraps

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import ID, Revision, rev_to_int

_ID_ADAPTER = TypeAdapter(ID)
_REVISION_ADAPTER = TypeAdapter(Revision)


def database_errors[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Hide database internals and fail closed when authority cannot be read."""

    @wraps(fn)
    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await fn(*args, **kwargs)
        except SwarmError:
            raise
        except IntegrityError as exc:
            raise SwarmError(ErrorCode.state_conflict) from exc
        except SQLAlchemyError as exc:
            raise SwarmError(ErrorCode.authority_unavailable) from exc

    return wrapped


def invalid() -> SwarmError:
    return SwarmError(ErrorCode.validation_error)


def uuid_of(value: uuid.UUID | str) -> uuid.UUID:
    try:
        if isinstance(value, uuid.UUID):
            return value
        return uuid.UUID(_ID_ADAPTER.validate_python(value))
    except (ValidationError, ValueError, TypeError) as exc:
        raise invalid() from exc


def revision_of(value: str) -> int:
    try:
        return rev_to_int(_REVISION_ADAPTER.validate_python(value))
    except (ValidationError, ValueError, TypeError) as exc:
        raise invalid() from exc


async def db_now(session: AsyncSession) -> datetime:
    now = await session.scalar(select(func.clock_timestamp()))
    if now is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    return now


async def load_singleton[T](session: AsyncSession, model: type[T], *, lock: str | None = None) -> T:
    """Строка-одиночка (id=1) с актуальным состоянием; `lock`: None | "share" | "update". Нет строки — fail closed."""
    stmt = select(model).where(model.id == 1).execution_options(populate_existing=True)  # type: ignore[attr-defined]
    if lock == "update":
        stmt = stmt.with_for_update()
    elif lock == "share":
        stmt = stmt.with_for_update(read=True)
    row = await session.scalar(stmt)
    if row is None:
        raise SwarmError(ErrorCode.authority_unavailable)
    return row
