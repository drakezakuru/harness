"""Bounded media generation with injectable provider, C06 admission and private artifacts."""

from __future__ import annotations

import asyncio
import base64
import io
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from PIL import Image, ImageDraw

from dontdo.guards import telegram as guards
from dontdo.guards.base import GuardViolation
from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.telegram import TelegramMediaJob
from swarmdeck.services import artifacts
from swarmdeck.services import telegram as service
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard

MAX_MEDIA_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class MediaResult:
    content: bytes
    mime_type: str


class MediaProvider(Protocol):
    async def quote(self, kind: str, prompt: str) -> Decimal | None: ...
    async def generate(self, kind: str, prompt: str) -> MediaResult: ...


class MediaAdmission(Protocol):
    """Production implementation reserves/settles through central C06/C07, not a private counter."""

    async def reserve(self, job_id: uuid.UUID, task_id: uuid.UUID, bound: Decimal) -> uuid.UUID: ...
    async def dispatched(self, reservation_id: uuid.UUID) -> None: ...
    async def settle(self, reservation_id: uuid.UUID, *, unknown: bool) -> None: ...
    async def abandon(self, reservation_id: uuid.UUID) -> None: ...


class CentralMediaAdmission:
    """Concrete C06/C07 adapter. Unknown consumption retains the full central reservation."""

    def __init__(self, sessionmaker, evidence_recorder):
        self.sessionmaker = sessionmaker
        self.evidence_recorder = evidence_recorder

    async def reserve(self, job_id, task_id, bound):
        from swarmdeck.services import paid_calls
        from swarmdeck.wire.enums import OperationKind, OperationSafety

        async with transaction(self.sessionmaker) as session:
            admission = await paid_calls.admit(
                session,
                kind=OperationKind.media_generation,
                safety=OperationSafety.nonrepeatable,
                logical_action_key="telegram-media:" + str(job_id),
                arguments_hash=service.digest({"job_id": str(job_id)}),
                upper_bound_usd=bound,
                source_revision=1,
                price_revision=1,
                task_id=task_id,
            )
            if admission.reservation is None:
                raise SwarmError(ErrorCode.operation_unknown)
            return uuid.UUID(admission.reservation.reservation_id)

    async def dispatched(self, reservation_id):
        from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
        from swarmdeck.services import paid_calls

        async with transaction(self.sessionmaker) as session:
            reservation = await session.get(BudgetReservation, reservation_id)
            if reservation is None:
                raise SwarmError(ErrorCode.not_found)
            attempt = await session.get(OperationAttempt, reservation.attempt_id)
            operation = await session.get(ExternalOperation, attempt.operation_id)
            await paid_calls.dispatch(
                session, attempt.attempt_id, expected_revision=operation.revision
            )

    async def settle(self, reservation_id, *, unknown):
        from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
        from swarmdeck.services import paid_calls

        async with transaction(self.sessionmaker) as session:
            reservation = await session.get(BudgetReservation, reservation_id)
            attempt = await session.get(OperationAttempt, reservation.attempt_id)
            operation = await session.get(ExternalOperation, attempt.operation_id)
            operation_id, attempt_id, task_id = (
                operation.operation_id,
                attempt.attempt_id,
                operation.task_id,
            )
        evidence_id = None
        if not unknown:
            evidence_id = await self.evidence_recorder.record(
                operation_id=operation_id,
                host=None,
                status=200,
                reason="media_generated",
                body=None,
                sent=True,
            )
        usage = paid_calls.usage_draft(
            operation_id=operation_id,
            task_id=task_id,
            service="telegram_media",
            kind="other",
            outcome="unknown" if unknown else "success",
            sent="unknown" if unknown else "yes",
            cost_usd=None,
            paid=True,
        )
        async with transaction(self.sessionmaker) as session:
            if unknown or evidence_id is None:
                unknown_usage = type(usage).model_validate(
                    {**usage.model_dump(), "outcome": "unknown", "sent": "unknown"}
                )
                await paid_calls.settle_unknown(
                    session,
                    attempt_id,
                    reason="media_outcome_unknown",
                    usage=unknown_usage,
                    event_key="telegram-media-final:" + str(attempt_id),
                )
            else:
                await paid_calls.settle_success(
                    session,
                    attempt_id,
                    usage=usage,
                    evidence_id=evidence_id,
                    event_key="telegram-media-final:" + str(attempt_id),
                )

    async def abandon(self, reservation_id):
        """Отказ ДО вызова провайдера: резерв освобождается с доказательством неотправки.

        Без этого пути отказ во второй проверке прав оставлял бы удержанный резерв навсегда
        (→ п. B29), хотя провайдер даже не вызывался.
        """
        from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
        from swarmdeck.services import paid_calls

        async with transaction(self.sessionmaker) as session:
            reservation = await session.get(BudgetReservation, reservation_id)
            if reservation is None or reservation.state != "held":
                return
            attempt = await session.get(OperationAttempt, reservation.attempt_id)
            operation = await session.get(ExternalOperation, attempt.operation_id)
            operation_id, attempt_id, task_id = (
                operation.operation_id,
                attempt.attempt_id,
                operation.task_id,
            )
        evidence_id = await self.evidence_recorder.record(
            operation_id=operation_id,
            host=None,
            status=None,
            reason="media_not_dispatched",
            body=None,
            sent=False,
        )
        if evidence_id is None:
            # Доказательство не сохранилось — оставляем резерв как есть, а не выдаём ложную неотправку.
            return
        usage = paid_calls.usage_draft(
            operation_id=operation_id,
            task_id=task_id,
            service="telegram_media",
            kind="other",
            outcome="cancelled",
            sent="no",
            cost_usd=None,
            paid=True,
        )
        async with transaction(self.sessionmaker) as session:
            await paid_calls.abandon_unsent(
                session,
                attempt_id,
                evidence_id=evidence_id,
                usage=usage,
                event_key="telegram-media-abandon:" + str(attempt_id),
            )


class MediaWorker:
    def __init__(self, sessionmaker, providers, admission: MediaAdmission, storage):
        self.sessionmaker, self.providers, self.admission, self.storage = (
            sessionmaker,
            providers,
            admission,
            storage,
        )
        self.active: set[asyncio.Task] = set()

    async def run_job(self, owner_id, job_id):
        task = asyncio.current_task()
        self.active.add(task)
        try:
            return await self._run_job(owner_id, job_id)
        finally:
            self.active.discard(task)

    async def aclose(self):
        current = asyncio.current_task()
        pending = [task for task in self.active if task is not current]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def _run_job(self, owner_id, job_id):
        async with transaction(self.sessionmaker) as session:
            ctl = await service.control(session, dispatch=True)
            job = await service.owned(session, TelegramMediaJob, job_id, owner_id, lock=True)
            if (
                job.state != "queued"
                or job.stop_epoch != ctl.stop_epoch
                or job.restore_epoch != ctl.restore_epoch
            ):
                raise SwarmError(ErrorCode.state_conflict)
            await service.authorize_task(
                session, owner_id, job.task_id, job.bot_id, job.target_id, "media",
                run_id=job.origin_run_id,
            )
            provider = self.providers.get(job.provider)
            if provider is None:
                raise SwarmError(ErrorCode.dependency_unavailable)
            kind, prompt, task_id = job.kind, job.prompt, job.task_id
        bound = await provider.quote(kind, prompt)
        try:
            guards.require_media_budget(known_price=bound is not None, reserved=True)
        except GuardViolation as exc:
            raise error_from_guard(exc) from None
        if not isinstance(bound, Decimal) or not bound.is_finite() or bound < 0:
            raise SwarmError(ErrorCode.budget_unknown)
        reservation_id = await self.admission.reserve(job_id, task_id, bound)
        try:
            async with transaction(self.sessionmaker) as session:
                ctl = await service.control(session, dispatch=True)
                job = await service.owned(session, TelegramMediaJob, job_id, owner_id, lock=True)
                await service.authorize_task(
                    session, owner_id, task_id, job.bot_id, job.target_id, "media", run_id=job.origin_run_id
                )
                if (
                    job.state != "queued"
                    or job.stop_epoch != ctl.stop_epoch
                    or job.restore_epoch != ctl.restore_epoch
                ):
                    raise SwarmError(ErrorCode.state_conflict)
                from swarmdeck.core.models.core import ExternalOperation, OperationAttempt

                reservation = await session.get(BudgetReservation, reservation_id)
                attempt = (
                    await session.get(OperationAttempt, reservation.attempt_id)
                    if reservation
                    else None
                )
                operation = (
                    await session.get(ExternalOperation, attempt.operation_id) if attempt else None
                )
                if bound > 0 and (
                    reservation is None
                    or operation is None
                    or operation.task_id != task_id
                    or reservation.state != "held"
                    or reservation.upper_bound_usd < bound
                ):
                    raise SwarmError(ErrorCode.budget_exceeded)
                job.state = "dispatched"
                job.budget_reservation_id = reservation_id
                job.revision += 1
        except BaseException:
            # Провайдер ещё не вызывался: резерв обязан быть освобождён с доказательством неотправки.
            await self.admission.abandon(reservation_id)
            raise
        try:
            await self.admission.dispatched(reservation_id)
            result = await provider.generate(kind, prompt)
            if (
                not isinstance(result.content, bytes)
                or not 0 < len(result.content) <= MAX_MEDIA_BYTES
            ):
                raise SwarmError(ErrorCode.payload_too_large)
            if result.mime_type not in {
                "image/png",
                "image/jpeg",
                "video/mp4",
                "audio/mpeg",
                "audio/ogg",
            }:
                raise SwarmError(ErrorCode.unsupported_feature)
            if kind in {"avatar", "emoji"}:
                result = MediaResult(
                    square_png(result.content, 100 if kind == "emoji" else 512), "image/png"
                )
            # Artifact put opens its own transaction and checks storage/secret boundaries.
            async with self.sessionmaker() as session:
                artifact = await artifacts.put_artifact(
                    session,
                    self.storage,
                    owner_id=owner_id,
                    created_by=owner_id,
                    task_id=task_id,
                    content=result.content,
                    mime_type=result.mime_type,
                )
                await session.commit()
            await self.admission.settle(reservation_id, unknown=False)
            async with transaction(self.sessionmaker) as session:
                job = await service.owned(session, TelegramMediaJob, job_id, owner_id, lock=True)
                job.state = "ready"
                job.artifact_id = uuid.UUID(artifact.artifact_id)
                job.revision += 1
                await service.emit(session, job, "telegram.media_ready")
            return artifact
        except BaseException:
            await self.admission.settle(reservation_id, unknown=True)
            async with transaction(self.sessionmaker) as session:
                job = await service.owned(session, TelegramMediaJob, job_id, owner_id, lock=True)
                job.state = "unknown"
                job.revision += 1
            raise


class MuseMediaProvider:
    """Owner-configured bridge client owns authentication. No arbitrary URL fetches from provider output."""

    PATHS = {
        "image": "/images/generations",
        "avatar": "/images/generations",
        "emoji": "/images/generations",
        "video": "/videos/generations",
        "voice": "/audio/speech",
    }

    def __init__(self, client, prices):
        self.client, self.prices = client, prices

    async def quote(self, kind, prompt):
        return self.prices.get(kind)

    async def generate(self, kind, prompt):
        path = self.PATHS[kind]
        body = (
            {"input": prompt, "json": True}
            if kind == "voice"
            else {"prompt": prompt, "clips": 1}
            if kind == "video"
            else {"prompt": prompt, "n": 1}
        )
        try:
            response = await self.client.post(path, json=body)
            response.raise_for_status()
            data = response.json()["data"][0]["b64_json"]
            if not isinstance(data, str) or len(data) > MAX_MEDIA_BYTES * 2:
                raise ValueError()
            content = base64.b64decode(data, validate=True)
        except Exception:
            raise SwarmError(ErrorCode.dependency_unavailable) from None
        return MediaResult(
            content, {"video": "video/mp4", "voice": "audio/mpeg"}.get(kind, "image/png")
        )


def square_png(content: bytes, size=512) -> bytes:
    if len(content) > MAX_MEDIA_BYTES or not 1 <= size <= 1024:
        raise SwarmError(ErrorCode.payload_too_large)
    with Image.open(io.BytesIO(content)) as image:
        if image.width * image.height > 16_000_000:
            raise SwarmError(ErrorCode.payload_too_large)
        image.load()
        image = image.convert("RGBA")
        edge = min(image.size)
        x, y = (image.width - edge) // 2, (image.height - edge) // 2
        image = image.crop((x, y, x + edge, y + edge)).resize(
            (size, size), Image.Resampling.LANCZOS
        )
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()


def render_emoji(name: str, *, size=100, color="#86efac") -> bytes:
    """Local deterministic developer icon rendering adapted from make_emoji_pack concepts."""
    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    lo, hi = size // 5, 4 * size // 5
    width = max(2, size // 18)
    if name == "terminal":
        draw.rounded_rectangle((lo, lo, hi, hi), radius=size // 10, outline=color, width=width)
        draw.line((lo + 10, lo + 15, lo + 22, lo + 25, lo + 10, lo + 35), fill=color, width=width)
        draw.line((lo + 30, lo + 35, hi - 10, lo + 35), fill=color, width=width)
    elif name in {"check", "cross"}:
        if name == "check":
            draw.line((lo, size // 2, size * 2 // 5, hi, hi, lo), fill=color, width=width)
        else:
            draw.line((lo, lo, hi, hi), fill=color, width=width)
            draw.line((hi, lo, lo, hi), fill=color, width=width)
    elif name in {"braces", "slash"}:
        draw.text((size // 3, size // 3), "{}" if name == "braces" else "/", fill=color)
    else:
        raise SwarmError(ErrorCode.unsupported_feature)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
