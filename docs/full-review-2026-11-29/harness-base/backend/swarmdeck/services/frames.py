"""B2/B9: кадры браузерных задач. WebP 75 %, не выше 720 пикселей по высоте, повтор почти того же экрана не пишется."""

from __future__ import annotations

import io
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from PIL import Image
from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from swarmdeck.core.models.core import Task
from swarmdeck.core.models.royal import TaskFrame
from swarmdeck.services import tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import decode_cursor, encode_cursor

MAX_HEIGHT = 720
QUALITY = 75
RETENTION = timedelta(days=7)
SAME_BITS = 3  # расстояние Хэмминга по 64-битному хэшу, при котором экран считается прежним
MAX_PIXELS = 40_000_000


def ahash(img: Image.Image) -> int:
    small = img.convert("L").resize((8, 8))
    px = list(small.getdata())
    mean = sum(px) / 64
    value = 0
    for p in px:
        value = (value << 1) | (1 if p >= mean else 0)
    return value - (1 << 64) if value >= 1 << 63 else value  # BigInteger знаковый


def encode(png: bytes) -> tuple[bytes, int, int, int]:
    """Любое изображение → (webp, ширина, высота, хэш). Битые и гигантские картинки отвергаются ValueError."""
    try:
        img = Image.open(io.BytesIO(png))
        if img.width * img.height > MAX_PIXELS:
            raise ValueError("image too large")
        img.load()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("not an image") from exc
    h = ahash(img)
    if img.height > MAX_HEIGHT:
        img = img.resize((max(1, round(img.width * MAX_HEIGHT / img.height)), MAX_HEIGHT))
    out = io.BytesIO()
    img.convert("RGB").save(out, "WEBP", quality=QUALITY)
    return out.getvalue(), img.width, img.height, h


def _distance(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


async def capture(session: AsyncSession, task_id: uuid.UUID, png: bytes) -> uuid.UUID | None:
    """Сохраняет кадр, если экран изменился; возвращает id или None (повтор или не картинка)."""
    try:
        webp, w, h, digest = encode(png)
    except ValueError:
        return None
    # Serialize the sole frame producer until COMMIT. clock_timestamp alone is
    # not commit ordered: a slow transaction could otherwise appear behind a cursor.
    if await session.scalar(select(Task.id).where(Task.id == task_id).with_for_update()) is None:
        raise SwarmError(ErrorCode.not_found)
    last = (await session.execute(
        select(TaskFrame.ahash, TaskFrame.created_at).where(TaskFrame.task_id == task_id)
        .order_by(TaskFrame.created_at.desc(), TaskFrame.id.desc()).limit(1)
    )).one_or_none()
    if last is not None and _distance(last.ahash, digest) <= SAME_BITS:
        return None
    stamp = await session.scalar(select(func.clock_timestamp()))
    if last is not None:
        stamp = max(stamp, last.created_at + timedelta(microseconds=1))
    row = TaskFrame(id=uuid.uuid4(), task_id=task_id, ahash=digest, width=w, height=h, webp=webp, created_at=stamp)
    session.add(row)
    await session.flush()
    return row.id


@dataclass(frozen=True)
class FramePage:
    items: list[dict[str, Any]]
    next_cursor: str | None
    has_more: bool


def _frame_cursor(task_id: uuid.UUID, stamp: datetime, frame_id: uuid.UUID) -> str:
    return encode_cursor(json.dumps([1, str(task_id), stamp.isoformat(), str(frame_id)], separators=(",", ":")).encode())


async def read_page(session: AsyncSession, task_id: uuid.UUID, *, owner_id: uuid.UUID,
                    after: str | None = None, limit: int = 200) -> FramePage:
    await tasks.require_owner(session, task_id, owner_id)
    if type(limit) is not int or not 1 <= limit <= 500:
        raise SwarmError(ErrorCode.validation_error)
    # Wait for an in-flight capture before deciding that a terminal page is empty.
    await session.execute(select(Task.id).where(Task.id == task_id).with_for_update(read=True))
    await tasks.require_owner(session, task_id, owner_id)
    stmt = select(TaskFrame.id, TaskFrame.width, TaskFrame.height, TaskFrame.created_at).where(TaskFrame.task_id == task_id)
    if after is not None:
        try:
            version, task, at, fid = json.loads(decode_cursor(after))
            if type(version) is not int or version != 1 or uuid.UUID(task) != task_id:
                raise ValueError("cursor")
            stamp, ident = datetime.fromisoformat(at), uuid.UUID(fid)
            if stamp.tzinfo is None:
                raise ValueError("cursor")
        except (ValueError, TypeError, AttributeError, UnicodeError, RecursionError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        anchor = await session.scalar(select(TaskFrame.id).where(
            TaskFrame.task_id == task_id, TaskFrame.id == ident, TaskFrame.created_at == stamp))
        if anchor is None:
            raise SwarmError(ErrorCode.cursor_expired)
        stmt = stmt.where(tuple_(TaskFrame.created_at, TaskFrame.id) > tuple_(stamp, ident))
    rows = (await session.execute(stmt.order_by(TaskFrame.created_at, TaskFrame.id).limit(limit + 1))).all()
    items = [{"frame_id": str(r.id), "width": r.width, "height": r.height, "at": r.created_at.isoformat(),
              "cursor": _frame_cursor(task_id, r.created_at, r.id)} for r in rows[:limit]]
    return FramePage(items, items[-1]["cursor"] if items else after, len(rows) > limit)


async def list_frames(session: AsyncSession, task_id: uuid.UUID, limit: int = 200, *, owner_id: uuid.UUID) -> list[dict[str, Any]]:
    """Compatibility helper; public paginated reads use read_page and expose has_more."""
    return (await read_page(session, task_id, owner_id=owner_id, limit=limit)).items


async def get_frame(session: AsyncSession, frame_id: uuid.UUID, *, owner_id: uuid.UUID) -> bytes | None:
    root = aliased(Task)
    return await session.scalar(
        select(TaskFrame.webp).join(Task, Task.id == TaskFrame.task_id).join(root, root.id == Task.root_id)
        .where(TaskFrame.id == frame_id, root.created_by == owner_id)
    )


async def purge_old(session: AsyncSession, limit: int = 500) -> int:
    ids = (await session.scalars(select(TaskFrame.id).where(TaskFrame.created_at < func.now() - RETENTION).limit(limit))).all()
    if not ids:
        return 0
    await session.execute(delete(TaskFrame).where(TaskFrame.id.in_(ids)))
    return len(ids)
