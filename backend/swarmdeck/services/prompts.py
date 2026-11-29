"""AGENT-03: версии промптов (common / role / subrole), указатель текущей, bundle'ы для pin запуска.

Версия неизменяема и хранит digest и автора. Правка владельца и откат создают НОВУЮ версию (откат копирует содержимое выбранной,
история не переписывается). Конкурентные правки сериализует CAS по `revision` указателя: проигравший получает
`stale_revision`, а не вторую версию с тем же номером. Запуск закрепляется за bundle'ом (набор версий + policy_revision):
bundle неизменяем, смена указателя его не меняет, resume использует тот же bundle.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import assert_no_secrets
from swarmdeck.core.models.prompts import PromptBundleRow, PromptPointerRow, PromptVersionRow
from swarmdeck.services import events
from swarmdeck.services.capabilities import SUBROLES
from swarmdeck.services.common import database_errors, db_now, uuid_of
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard
from swarmdeck.wire.prompts import PromptBundle, PromptKind, PromptPointer, PromptVersion
from swarmdeck.wire.types import format_time, int_to_rev, rev_to_int

MAX_CONTENT = 65536
POINTER_NAMESPACE = uuid.UUID("5c1f7d64-0a6e-4f0b-9d3a-7a3a1f2b9e01")
SEED_DIR = Path(__file__).resolve().parent.parent / "agents" / "prompts"
_SEPARATOR = "\n\n---\n\n"


def pointer_id(kind: str, name: str) -> uuid.UUID:
    """Стабильный id указателя: на нём строится событие реестра `prompt.changed`."""
    return uuid.uuid5(POINTER_NAMESPACE, f"{kind}:{name}")


def target(kind: PromptKind | str, name: str) -> tuple[str, str]:
    """Допустимые цели правки: `common/common`, `role/<роль>`, `subrole/<роль>:<подроль>`; прочее — validation_error."""
    try:
        kind_value = PromptKind(kind).value
    except ValueError:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="kind", code="unknown")]) from None
    ok = False
    if kind_value == "common":
        ok = name == "common"
    elif kind_value == "role":
        ok = name in SUBROLES
    else:
        role, _, sub = name.partition(":")
        ok = sub in SUBROLES.get(role, frozenset())
    if not ok:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="name", code="unknown")])
    return kind_value, name


def _digest(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _check_content(content: str) -> str:
    if not isinstance(content, str) or not content.strip() or len(content) > MAX_CONTENT or "\x00" in content:
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="content", code="size_or_empty")])
    try:
        assert_no_secrets(content)  # ключи в промпте недопустимы (→ п. B1, B6)
    except GuardViolation as exc:
        raise error_from_guard(exc) from None
    return content


def _version_dto(row: PromptVersionRow) -> PromptVersion:
    return PromptVersion(
        version_id=str(row.version_id), kind=PromptKind(row.kind), name=row.name, version_no=row.version_no,
        content_digest=row.content_digest, author_id=str(row.author_id), note=row.note,
        rollback_of=None if row.rollback_of is None else str(row.rollback_of), created_at=format_time(row.created_at),
    )


def _bundle_dto(row: PromptBundleRow) -> PromptBundle:
    return PromptBundle(
        bundle_id=str(row.bundle_id), revision=int_to_rev(row.revision), common_version_id=str(row.common_version_id),
        role_version_id=str(row.role_version_id),
        subrole_version_id=None if row.subrole_version_id is None else str(row.subrole_version_id),
        content_digest=row.content_digest, policy_revision=int_to_rev(row.policy_revision),
    )


async def _emit(session: AsyncSession, pointer: PromptPointerRow) -> None:
    await events.emit(
        session,
        events.DomainEvent(
            event_type="prompt.published", entity_type="prompt_pointer", entity_id=pointer.pointer_id,
            entity_revision=pointer.revision, correlation_id=uuid.uuid4(),
            payload={"kind": pointer.kind, "name": pointer.name},
        ),
    )


async def _append(
    session: AsyncSession, kind: str, name: str, content: str, author: uuid.UUID, note: str | None, rollback_of: uuid.UUID | None,
    expected_revision: str | None,
) -> tuple[PromptPointerRow, PromptVersionRow]:
    """Новая версия + сдвиг указателя под блокировкой указателя; первая версия цели — `expected_revision=None`."""
    # указателя ещё нет — блокировать нечего: две первые публикации одной цели иначе обе начали бы с версии 1
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"prompt:{kind}:{name}", 0))))
    pointer = await session.scalar(
        select(PromptPointerRow).where(PromptPointerRow.kind == kind, PromptPointerRow.name == name)
        .with_for_update().execution_options(populate_existing=True)
    )
    if pointer is None:
        if expected_revision is not None:
            raise SwarmError(ErrorCode.not_found)
        number = 1
    else:
        if expected_revision is None or rev_to_int(expected_revision) != pointer.revision:
            raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(pointer.revision))
        number = (await session.scalar(
            select(func.max(PromptVersionRow.version_no)).where(PromptVersionRow.kind == kind, PromptVersionRow.name == name)
        )) + 1
    version = PromptVersionRow(
        version_id=uuid.uuid4(), kind=kind, name=name, version_no=number, content=content, content_digest=_digest(content),
        author_id=author, note=note, rollback_of=rollback_of, created_at=await db_now(session),
    )
    session.add(version)
    await session.flush()
    if pointer is None:
        pointer = PromptPointerRow(pointer_id=pointer_id(kind, name), kind=kind, name=name, version_id=version.version_id, revision=1)
        session.add(pointer)
    else:
        pointer.version_id, pointer.revision = version.version_id, pointer.revision + 1
        pointer.updated_at = await db_now(session)
    await session.flush()
    await _emit(session, pointer)
    return pointer, version


@database_errors
async def publish(
    session: AsyncSession, *, kind: PromptKind | str, name: str, content: str, author_id: uuid.UUID | str,
    expected_revision: str | None, note: str | None = None,
) -> PromptPointer:
    kind_value, name = target(kind, name)
    text = _check_content(content)
    if note is not None and len(note) > 500:
        raise SwarmError(ErrorCode.validation_error)
    pointer, version = await _append(session, kind_value, name, text, uuid_of(author_id), note, None, expected_revision)
    return PromptPointer(
        pointer_id=str(pointer.pointer_id), kind=PromptKind(kind_value), name=name, revision=int_to_rev(pointer.revision),
        version=_version_dto(version),
    )


@database_errors
async def rollback(
    session: AsyncSession, *, kind: PromptKind | str, name: str, version_id: uuid.UUID | str, author_id: uuid.UUID | str,
    expected_revision: str,
) -> PromptPointer:
    """Откат = новая версия с содержимым выбранной; история и bundle'ы работающих задач не меняются."""
    kind_value, name = target(kind, name)
    old = await session.get(PromptVersionRow, uuid_of(version_id))
    if old is None or (old.kind, old.name) != (kind_value, name):
        raise SwarmError(ErrorCode.not_found)
    pointer, version = await _append(
        session, kind_value, name, _check_content(old.content), uuid_of(author_id), f"откат к версии {old.version_no}", old.version_id,
        expected_revision,
    )
    return PromptPointer(
        pointer_id=str(pointer.pointer_id), kind=PromptKind(kind_value), name=name, revision=int_to_rev(pointer.revision),
        version=_version_dto(version),
    )


@database_errors
async def current(session: AsyncSession, *, kind: PromptKind | str, name: str) -> PromptPointer:
    kind_value, name = target(kind, name)
    pointer = await session.scalar(
        select(PromptPointerRow).where(PromptPointerRow.kind == kind_value, PromptPointerRow.name == name)
        .execution_options(populate_existing=True)
    )
    if pointer is None:
        raise SwarmError(ErrorCode.not_found)
    version = await session.get(PromptVersionRow, pointer.version_id)
    assert version is not None
    return PromptPointer(
        pointer_id=str(pointer.pointer_id), kind=PromptKind(kind_value), name=name, revision=int_to_rev(pointer.revision),
        version=_version_dto(version),
    )


@database_errors
async def history(session: AsyncSession, *, kind: PromptKind | str, name: str, limit: int = 50) -> list[PromptVersion]:
    kind_value, name = target(kind, name)
    if not 1 <= limit <= 200:
        raise SwarmError(ErrorCode.validation_error)
    rows = await session.scalars(
        select(PromptVersionRow).where(PromptVersionRow.kind == kind_value, PromptVersionRow.name == name)
        .order_by(PromptVersionRow.version_no.desc()).limit(limit)
    )
    return [_version_dto(row) for row in rows]


@database_errors
async def version_content(session: AsyncSession, version_id: uuid.UUID | str) -> str:
    row = await session.get(PromptVersionRow, uuid_of(version_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return row.content


async def _pointer_version(session: AsyncSession, kind: str, name: str) -> PromptVersionRow:
    pointer = await session.scalar(
        select(PromptPointerRow).where(PromptPointerRow.kind == kind, PromptPointerRow.name == name)
        .execution_options(populate_existing=True)
    )
    if pointer is None:
        raise SwarmError(ErrorCode.not_found)  # промпт не опубликован: запускать нечем
    version = await session.get(PromptVersionRow, pointer.version_id)
    assert version is not None
    return version


@database_errors
async def resolve_bundle(
    session: AsyncSession, *, role: str, subrole: str | None = None, policy_revision: int = 1
) -> PromptBundle:
    """Bundle из текущих указателей (common + role [+ subrole]); тот же набор версий — тот же bundle (идемпотентно)."""
    _, role_name = target("role", role)
    sub_name = None if subrole is None else target("subrole", f"{role}:{subrole}")[1]
    common = await _pointer_version(session, "common", "common")
    role_version = await _pointer_version(session, "role", role_name)
    sub_version = None if sub_name is None else await _pointer_version(session, "subrole", sub_name)
    parts = [common.content_digest, role_version.content_digest, sub_version.content_digest if sub_version else "-"]
    digest = _digest("|".join([*parts, str(policy_revision)]))
    row = PromptBundleRow(
        bundle_id=uuid.uuid4(), revision=1, common_version_id=common.version_id, role_version_id=role_version.version_id,
        subrole_version_id=None if sub_version is None else sub_version.version_id, content_digest=digest,
        policy_revision=policy_revision,
    )
    await session.execute(pg_insert(PromptBundleRow).values(
        bundle_id=row.bundle_id, revision=1, common_version_id=row.common_version_id, role_version_id=row.role_version_id,
        subrole_version_id=row.subrole_version_id, content_digest=digest, policy_revision=policy_revision,
    ).on_conflict_do_nothing())
    stored = await session.scalar(
        select(PromptBundleRow).where(
            PromptBundleRow.common_version_id == common.version_id, PromptBundleRow.role_version_id == role_version.version_id,
            PromptBundleRow.subrole_version_id.is_(None) if sub_version is None
            else PromptBundleRow.subrole_version_id == sub_version.version_id,
            PromptBundleRow.policy_revision == policy_revision,
        )
    )
    assert stored is not None
    return _bundle_dto(stored)


@database_errors
async def get_bundle(session: AsyncSession, bundle_id: uuid.UUID | str) -> PromptBundle:
    row = await session.get(PromptBundleRow, uuid_of(bundle_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _bundle_dto(row)


@database_errors
async def render_bundle(session: AsyncSession, bundle_id: uuid.UUID | str) -> str:
    """Текст для модели: версии из bundle (не «самые новые»), в порядке common → role → subrole."""
    row = await session.get(PromptBundleRow, uuid_of(bundle_id))
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    ids: Sequence[uuid.UUID | None] = (row.common_version_id, row.role_version_id, row.subrole_version_id)
    texts = [await version_content(session, version_id) for version_id in ids if version_id is not None]
    return _SEPARATOR.join(texts)


@database_errors
async def seed_defaults(session: AsyncSession, *, author_id: uuid.UUID | str) -> list[str]:
    """Стартовые версии из `agents/prompts/*.md` для целей без версий; существующие не трогаются. Возвращает созданные цели."""
    created: list[str] = []
    for path in sorted(SEED_DIR.glob("*.md")):
        kind, _, name = path.stem.partition("__")  # common__common, role__coder, subrole__coder:implementation
        try:
            kind_value, name = target(kind, name.replace("--", ":"))
        except SwarmError:
            continue
        exists = await session.scalar(
            select(PromptPointerRow.pointer_id).where(PromptPointerRow.kind == kind_value, PromptPointerRow.name == name)
        )
        if exists is None:
            await _append(session, kind_value, name, _check_content(path.read_text("utf-8")), uuid_of(author_id), "стартовая версия", None, None)
            created.append(f"{kind_value}/{name}")
    return created
