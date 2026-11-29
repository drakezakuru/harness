"""Доказательство итога вызова модели: ошибка провайдера или отказ до отправки.

Тело ответа (до 8 КиБ, без секретов) или причина отказа сохраняются артефактом `owner_private`, а запись evidence с производителем
`gateway` ссылается на него. На эту запись указывает `outcome_evidence_id` операции. Решение владельца 2026-10-11 (вопрос 1А)."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.secrets import redact_text
from swarmdeck.core.db import transaction
from swarmdeck.core.models.findings import EvidenceRow
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.wire.c10_findings import EvidenceProducer, ObservationStatus, SourceKind

log = logging.getLogger("swarmdeck.gateway.evidence")

MAX_BODY_BYTES = 8 * 1024
_MARK = "\n…[обрезано]"


def render_evidence(
    *, operation_id: uuid.UUID, host: str | None, status: int | None, reason: str | None, body: bytes | None
) -> tuple[bytes, bool]:
    """Текст доказательства: заголовок с фактами и урезанное тело без секретов; второй элемент — вырезался ли секрет."""
    head = [f"operation: {operation_id}", f"host: {host or 'unknown'}"]
    if status is not None:
        head.append(f"http_status: {status}")
    if reason:
        head.append(f"reason: {reason}")
    redacted = False
    text = ""
    if body:
        text, kinds = redact_text(body[: MAX_BODY_BYTES * 2].decode("utf-8", errors="replace"))
        redacted = bool(kinds)
    out = "\n".join(head) + ("\n\n" + text if text else "")
    raw = out.encode("utf-8")
    if len(raw) > MAX_BODY_BYTES:
        raw = raw[: MAX_BODY_BYTES - len(_MARK.encode())].decode("utf-8", errors="ignore").encode("utf-8") + _MARK.encode()
    return raw, redacted


class EvidenceRecorder:
    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], storage: ArtifactStorage, *, owner_id: uuid.UUID, producer_id: uuid.UUID
    ) -> None:
        self._sm, self._storage, self._owner, self._producer = sessionmaker, storage, owner_id, producer_id

    async def record(
        self, *, operation_id: uuid.UUID, host: str | None, status: int | None, reason: str | None, body: bytes | None, sent: bool
    ) -> uuid.UUID | None:
        """Id записи evidence или None, если сохранить не удалось (вызывающий решает, чем заменить: расчёт не должен зависеть от диска)."""
        try:
            content, redacted = render_evidence(operation_id=operation_id, host=host, status=status, reason=reason, body=body)
            async with self._sm() as session:
                artifact = await put_artifact(
                    session, self._storage, owner_id=self._owner, created_by=self._producer, content=content,
                    mime_type="text/plain", emit_event=False,
                )
                await session.commit()
            async with transaction(self._sm) as session:
                row = EvidenceRow(
                    evidence_id=uuid.uuid4(), operation_id=operation_id, artifact_id=uuid.UUID(artifact.artifact_id),
                    producer=EvidenceProducer.gateway.value, url=f"https://{host}" if host else None, source_kind=SourceKind.unknown.value,
                    observation_status=(ObservationStatus.available if sent else ObservationStatus.unavailable).value,
                    observed_at=datetime.now(UTC), content_digest=artifact.content_digest, classification=artifact.classification,
                    credentials_redacted=redacted,
                )
                session.add(row)
            return row.evidence_id
        except Exception as exc:  # noqa: BLE001 — сбой хранения не должен блокировать расчёт попытки
            log.warning("доказательство итога вызова не сохранено (%s)", type(exc).__name__, exc_info=True)
            return None
