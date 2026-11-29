"""Выбранная владельцем сессия — общая для бота и панели (шаг 2b).

Панель хранит выбор в localStorage, бот — в памяти: после рестарта бота выбор
терялся, а панель про него не знала. Здесь одна строка-синглтон: бот пишет её
при открытии сессии, панель читает при входе в /chat без `?session=`.

Почему не в `owner_settings`: там `revision` охраняет PATCH настроек
уведомлений, и запись выбора из бота давала бы ложный `stale_revision`
панели (см. миграцию `0095_owner_ui_state`).
"""
from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services import chat_history


async def get_current_session(session: AsyncSession) -> uuid.UUID | None:
    row = (
        await session.execute(text("SELECT current_session_id FROM owner_ui_state WHERE singleton_id = 1"))
    ).one_or_none()
    return None if row is None else row.current_session_id


async def set_current_session(
    session: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID | None,
) -> uuid.UUID | None:
    """Сохранить выбор. Чужая/несуществующая сессия — `not_found`, как в API сессий."""
    if session_id is not None:
        await chat_history.require_session(session, owner, session_id)
    await session.execute(
        text(
            """
            INSERT INTO owner_ui_state (singleton_id, current_session_id, updated_at)
            VALUES (1, :s, now())
            ON CONFLICT (singleton_id)
            DO UPDATE SET current_session_id = EXCLUDED.current_session_id,
                          updated_at = now()
            """
        ),
        {"s": session_id},
    )
    return session_id
