"""Validated, atomic access to the configured sandbox CLI chain file."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.agents.adapters.registry import forbid_generic_programs, parse_chain
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.wire.errors import ErrorCode, SwarmError

ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/sandbox-chain")
ENTITY_TYPE = "sandbox_chain"


def configured_path() -> Path:
    raw = os.environ.get("SWARMDECK_SANDBOX_CHAIN_FILE", "").strip()
    if not raw:
        raise SwarmError(ErrorCode.dependency_unavailable, "SWARMDECK_SANDBOX_CHAIN_FILE не задан.")
    return Path(raw)


def _validate(chain: Any) -> dict[str, Any]:
    if not isinstance(chain, dict):
        raise SwarmError(ErrorCode.validation_error)
    parse_chain(chain)
    return chain


def read_chain(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise SwarmError(ErrorCode.dependency_unavailable, "Файл цепочки CLI недоступен или содержит некорректный JSON.") from None
    return _validate(value)


def _write_temp(directory: Path, prefix: str, contents: bytes, mode: int) -> Path:
    descriptor, raw_path = tempfile.mkstemp(prefix=prefix, dir=directory)
    path = Path(raw_path)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        path.unlink(missing_ok=True)
        raise
    return path


def write_chain(path: Path, chain: Any) -> dict[str, Any]:
    validated = _validate(chain)
    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or not metadata.st_mode & 0o222 or not os.access(path, os.W_OK):
            raise PermissionError
        original = path.read_bytes()
        mode = stat.S_IMODE(metadata.st_mode)
        encoded = (json.dumps(validated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        backup = path.with_name(path.name + ".bak")
        backup_temp: Path | None = None
        main_temp: Path | None = None
        try:
            backup_temp = _write_temp(path.parent, f".{backup.name}.", original, mode)
            main_temp = _write_temp(path.parent, f".{path.name}.", encoded, mode)
            os.replace(backup_temp, backup)
            os.replace(main_temp, path)
            directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if backup_temp is not None:
                backup_temp.unlink(missing_ok=True)
            if main_temp is not None:
                main_temp.unlink(missing_ok=True)
        return validated
    except PermissionError:
        raise SwarmError(ErrorCode.dependency_unavailable, "Файл цепочки CLI или его каталог недоступны для записи; настройки не изменены.") from None
    except OSError:
        raise SwarmError(ErrorCode.dependency_unavailable, "Не удалось безопасно обновить файл цепочки CLI; настройки не изменены.") from None


async def current_revision(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            text(
                "SELECT COALESCE(max((payload->>'revision')::bigint), 1) "
                "FROM roy_audit_log "
                "WHERE payload->>'entity_type' = :entity_type "
                "AND payload->>'entity_id' = :entity_id"
            ),
            {"entity_type": ENTITY_TYPE, "entity_id": str(ENTITY_ID)},
        )
    )


async def update_chain(
    session: AsyncSession,
    chain: Any,
    *,
    expected_revision: int,
    actor_id: uuid.UUID,
) -> tuple[dict[str, Any], int, bool]:
    path = configured_path()
    before = read_chain(path)
    revision = await current_revision(session)
    if expected_revision != revision:
        from swarmdeck.wire.types import int_to_rev

        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(revision))
    validated = _validate(chain)
    forbid_generic_programs(parse_chain(validated))
    if validated == before:
        return before, revision, False

    # Serialize concurrent panel writes without introducing a settings-table migration.
    await session.execute(text("SELECT pg_advisory_xact_lock(782347109223)"))
    revision = await current_revision(session)
    if expected_revision != revision:
        from swarmdeck.wire.types import int_to_rev

        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(revision))
    before = read_chain(path)
    if validated == before:
        return before, revision, False
    write_chain(path, validated)
    # транзакция может не дойти до commit (сбой аудита или COMMIT): файл не должен остаться изменённым без ревизии и записи аудита
    event.listen(session.sync_session, "after_rollback", lambda _session: write_chain(path, before), once=True)
    def fingerprint(value: dict[str, Any]) -> str:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="sandbox_chain.changed",
        entity_type=ENTITY_TYPE,
        entity_id=ENTITY_ID,
        before={"sha256": fingerprint(before)},
        after={"sha256": fingerprint(validated)},
        revision=revision + 1,
    )
    return validated, revision + 1, True
