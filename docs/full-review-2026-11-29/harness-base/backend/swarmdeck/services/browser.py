"""C13: брокер сессий браузера с fencing, C04 квитанциями и очищенными observation."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import browser as browser_guard
from dontdo.guards import network as network_guard
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import redact_text
from swarmdeck.api.auth import AuthContext
from swarmdeck.browser.renderer import RawObservation, Renderer, RendererRefused
from swarmdeck.browser.transitions import transition
from swarmdeck.core.db import transaction
from swarmdeck.core.models.browser import BrowserOperationRow, BrowserPageRow, BrowserSessionRow
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt, SystemControl, Task
from swarmdeck.gateway.safe_fetch import Resolver
from swarmdeck.services import events, leases, operations, resources
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.services.common import db_now
from swarmdeck.wire.c08_outbox import EntityType, EventType
from swarmdeck.wire.c09_feed import InvalidationReason
from swarmdeck.wire.c12_resource import ResourceLeaseState
from swarmdeck.wire.c13_browser import (
    BrowserLease,
    BrowserMode,
    BrowserObservation,
    BrowserOperationKind,
    BrowserState,
    HandoffRequest,
    HandoffReturn,
    SessionOpen,
    SessionOperation,
)
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.enums import OperationKind, OperationSafety, Sent
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard
from swarmdeck.wire.types import format_time, int_to_rev, parse_time, rev_to_int

log = logging.getLogger("swarmdeck.browser")

_POLICY_VERSION = "browser-policy-1"
_MAX_TEXT_CHARS = 100_000
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_RENDER_TIMEOUT = 30.0  # секунд на одну операцию рендерера: зависший вызов не держит сессию и ресурсы бессрочно


def browser_context_cap() -> int:
    """Потолок одновременных контекстов. Прошлой ночью десять задач разом съели пул и насытили его на часы."""
    raw = os.environ.get("SWARMDECK_BROWSER_MAX_CONTEXTS", "").strip()
    try:
        value = int(raw) if raw else _settings().browser_max_contexts
    except ValueError:
        value = 2
    return max(1, min(value, 16))


def _settings():
    from swarmdeck.services import autopilot_settings

    return autopilot_settings.load()


def browser_request() -> dict[str, int]:
    """Ресурсы одного контекста: из настроек панели, а не жёстко в коде (у серверов разная мощность)."""
    settings = _settings()
    return {
        "ram_bytes": settings.browser_ram_mb * 1024 * 1024,
        "cpu_millicores": settings.browser_cpu_millicores,
        "pids": settings.browser_pids,
        "disk_bytes": 0,
        "inodes": 0,
    }


def browser_limits() -> dict[str, int]:
    settings = _settings()
    return {
        "max_text_chars": settings.browser_max_text_chars,
        "max_artifact_bytes": settings.browser_max_artifact_mb * 1024 * 1024,
        "render_timeout": settings.browser_navigation_timeout_s,
        "settle_ms": settings.browser_settle_ms,
    }


def _hash(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def _lease(row: BrowserSessionRow) -> BrowserLease:
    return BrowserLease(
        session_id=str(row.session_id),
        task_id=str(row.task_id),
        run_id=str(row.run_id),
        lease_epoch=int_to_rev(row.lease_epoch),
        resource_lease_ref=None if row.resource_lease_id is None else str(row.resource_lease_id),
        revision=int_to_rev(row.revision),
        state=BrowserState(row.state),
        mode=BrowserMode(row.mode),
        expires_at=format_time(row.expires_at),
        policy_version=row.policy_version,
    )


def _forbidden() -> SwarmError:
    return SwarmError(ErrorCode.forbidden)


async def _release_lease(session: AsyncSession, lease_id: uuid.UUID, *, ack_id: uuid.UUID) -> None:
    """Подтвердить освобождение аренды контекста. Уже `released` — цель достигнута чужим ack
    (actuator/reap подтвердил отсутствие после конца запуска): это не конфликт для закрытия сессии."""
    lease = await resources.begin_release(session, lease_id)
    if lease.state is ResourceLeaseState.released:
        return
    await resources.confirm_released(session, lease_id, ack_id=ack_id, absence_confirmed=True)


def _clean_text(
    value: str | None, secrets: tuple[str, ...] = (), max_chars: int = _MAX_TEXT_CHARS
) -> tuple[str | None, list[str]]:
    if value is None:
        return None, []
    cleaned = value
    input_redacted = False
    for secret in secrets:
        if secret:
            input_redacted = input_redacted or secret in cleaned
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned, kinds = redact_text(cleaned)
    limitations: list[str] = []
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars]
        limitations.append("text_truncated")
    if kinds:
        limitations.append("credentials_redacted")
    if input_redacted:
        limitations.append("sensitive_input_redacted")
    return cleaned, limitations


class BrowserService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        renderer: Renderer,
        resolver: Resolver,
        storage: ArtifactStorage,
        producer_id: uuid.UUID,
        allowed_ports: tuple[int, ...] = (80, 443),
    ) -> None:
        self._sessionmaker = sessionmaker
        self._renderer = renderer
        self._resolver = resolver
        self._storage = storage
        self._producer_id = producer_id
        self._allowed_ports = allowed_ports
        self._typed_values: dict[uuid.UUID, set[str]] = {}

    async def _validate_url(self, url: str) -> None:
        try:
            await browser_guard.validate_url(url, self._resolver, allowed_ports=self._allowed_ports)
        except GuardViolation as violation:
            raise error_from_guard(violation) from None

    async def _auth_run(self, session: AsyncSession, auth: AuthContext, token: str, *, network: bool) -> Any:
        if auth.run_id is None:
            raise _forbidden()
        run = await leases.authenticate_run(
            session, run_id=auth.run_id, run_token=token, require_network_ready=network
        )
        if auth.task_id is not None and str(auth.task_id) != run.task_id:
            raise _forbidden()
        return run

    @staticmethod
    def _check_agent_operation(
        row: BrowserSessionRow, run: Any, kind: BrowserOperationKind, expected_revision: str
    ) -> None:
        if row.lease_epoch != rev_to_int(run.run_epoch) or row.expires_at <= datetime.now(UTC):
            raise SwarmError(ErrorCode.stale_run)
        capability = "browser.act" if kind in (BrowserOperationKind.click, BrowserOperationKind.type) else "browser.read"
        if capability not in run.capabilities:
            raise _forbidden()
        if row.mode == BrowserMode.observe.value and capability == "browser.act":
            raise _forbidden()
        if row.state != BrowserState.active_agent.value:
            if row.state == BrowserState.lost.value:
                raise SwarmError(
                    ErrorCode.dependency_unavailable,
                    "Renderer недоступен; ограничение: renderer_lost.",
                )
            raise SwarmError(ErrorCode.system_paused)
        if row.revision != rev_to_int(expected_revision):
            raise SwarmError(ErrorCode.stale_revision)

    async def _paused(self, session: AsyncSession) -> bool:
        control = await session.get(SystemControl, 1)
        return bool(control and control.paused)

    async def _emit(self, session: AsyncSession, row: BrowserSessionRow) -> None:
        await events.emit(
            session,
            events.DomainEvent(
                event_type=EventType.browser_changed.value,
                entity_type=EntityType.browser_session.value,
                entity_id=row.session_id,
                entity_revision=row.revision,
                correlation_id=uuid.uuid4(),
                task_id=row.task_id,
                run_id=row.run_id,
                payload={"invalidate": True, "reason": InvalidationReason.changed.value},
            ),
        )

    async def open_session(
        self,
        *,
        auth: AuthContext,
        run_token: str,
        command_id: uuid.UUID,
        request: SessionOpen,
    ) -> BrowserLease:
        try:
            mode = BrowserMode(request.mode)
        except ValueError as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        capability = "browser.read" if mode is BrowserMode.observe else "browser.act"
        open_hash = _hash(request.model_dump(mode="json"))
        session_id = uuid.uuid4()
        now = datetime.now(UTC)
        async with transaction(self._sessionmaker) as db:
            if await self._paused(db):
                raise SwarmError(ErrorCode.system_paused)
            run = await self._auth_run(db, auth, run_token, network=True)
            if capability not in run.capabilities:
                raise _forbidden()
            existing = await db.scalar(
                select(BrowserSessionRow).where(
                    BrowserSessionRow.run_id == uuid.UUID(run.run_id),
                    BrowserSessionRow.open_command_id == command_id,
                )
            )
            if existing is not None:
                if existing.open_arguments_hash != open_hash:
                    raise SwarmError(ErrorCode.state_conflict)
                return _lease(existing)
            live = await db.scalar(
                select(BrowserSessionRow).where(
                    BrowserSessionRow.run_id == uuid.UUID(run.run_id),
                    BrowserSessionRow.state.not_in((BrowserState.lost.value, BrowserState.closing.value, BrowserState.closed.value)),
                )
            )
            if live is not None:
                raise SwarmError(ErrorCode.state_conflict)
            owner_id = await db.scalar(select(Task.created_by).where(Task.id == uuid.UUID(run.task_id)))
            if owner_id is None:
                raise SwarmError(ErrorCode.not_found)
            live_contexts = await db.scalar(
                select(func.count()).select_from(BrowserSessionRow).where(
                    BrowserSessionRow.state.not_in((BrowserState.lost.value, BrowserState.closing.value, BrowserState.closed.value))
                )
            )
            if int(live_contexts or 0) >= browser_context_cap():
                raise SwarmError(ErrorCode.resource_wait)
            resource_lease = await resources.reserve(
                db,
                kind="browser_context",
                request=browser_request(),
                task_id=uuid.UUID(run.task_id),
                run_id=uuid.UUID(run.run_id),
            )
            await db.flush()
            expires_at = min(
                now + timedelta(seconds=request.ttl_seconds),
                parse_time(resource_lease.expires_at),
                parse_time(run.lease_expires_at),
            )
            row = BrowserSessionRow(
                session_id=session_id,
                task_id=uuid.UUID(run.task_id),
                run_id=uuid.UUID(run.run_id),
                open_command_id=command_id,
                open_arguments_hash=open_hash,
                lease_epoch=rev_to_int(run.run_epoch),
                revision=1,
                state=BrowserState.allocating.value,
                mode=mode.value,
                purpose=request.purpose,
                resource_lease_id=uuid.UUID(resource_lease.resource_lease_id),
                policy_version=_POLICY_VERSION,
                expires_at=expires_at,
            )
            db.add(row)

        try:
            handle = await self._renderer.open_context(mode=mode.value)
        except Exception as exc:
            await self._finish_allocating_failure(session_id)
            raise SwarmError(ErrorCode.dependency_unavailable) from exc

        try:
            async with transaction(self._sessionmaker) as db:
                row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
                if row is None:
                    raise SwarmError(ErrorCode.state_conflict)
                await resources.activate(
                    db,
                    row.resource_lease_id,
                    expected_revision="1",
                    physical_ref=f"browser-context:{session_id}",
                )
                transition(row.state, BrowserState.active_agent)
                row.renderer_handle = handle
                row.state = BrowserState.active_agent.value
                row.revision += 1
                await self._emit(db, row)
                return _lease(row)
        except BaseException:
            # контекст уже открыт, а в БД о нём ничего нет: без закрытия он остался бы бесхозным (lease мог истечь)
            with contextlib.suppress(Exception):
                await asyncio.shield(self._renderer.close_context(handle))
            with contextlib.suppress(Exception):
                await asyncio.shield(self._finish_allocating_failure(session_id))
            raise

    async def _finish_allocating_failure(self, session_id: uuid.UUID) -> None:
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            if row is None:
                return
            if row.resource_lease_id is not None:
                await _release_lease(
                    db,
                    row.resource_lease_id,
                    ack_id=uuid.uuid5(uuid.NAMESPACE_URL, f"browser-open-failed:{session_id}"),
                )
            transition(row.state, BrowserState.lost)
            row.state = BrowserState.lost.value
            row.revision += 1
            row.updated_at = func.now()
            await self._emit(db, row)

    async def _scoped_row(
        self,
        session: AsyncSession,
        session_id: uuid.UUID,
        run_id: uuid.UUID,
        task_id: uuid.UUID,
        *,
        lock: bool = False,
    ) -> BrowserSessionRow:
        query = select(BrowserSessionRow).where(BrowserSessionRow.session_id == session_id)
        if lock:
            query = query.with_for_update()
        row = await session.scalar(query)
        if row is None or row.run_id != run_id or row.task_id != task_id:
            raise _forbidden()
        return row

    async def get_status(self, *, run_token: str, session_id: uuid.UUID) -> BrowserLease:
        async with transaction(self._sessionmaker) as db:
            run_id, task_id = await leases.identify_token(db, run_token)
            row = await self._scoped_row(db, session_id, run_id, task_id)
            return _lease(row)

    async def operate(
        self,
        *,
        auth: AuthContext,
        run_token: str,
        session_id: uuid.UUID,
        command_id: uuid.UUID,
        expected_revision: str,
        operation: SessionOperation,
    ) -> BrowserObservation:
        kind = BrowserOperationKind(operation.kind)
        args = operation.args.model_dump(mode="json")
        args_hash = _hash({"kind": kind.value, "page_ref": operation.page_ref, "args": args})
        if kind is BrowserOperationKind.close:
            async with transaction(self._sessionmaker) as db:
                run_id, task_id = await leases.identify_token(db, run_token)
                row = await self._scoped_row(db, session_id, run_id, task_id, lock=True)
                previous = await db.scalar(
                    select(BrowserOperationRow).where(
                        BrowserOperationRow.session_id == session_id,
                        BrowserOperationRow.command_id == command_id,
                    )
                )
                if previous is not None:
                    if previous.arguments_hash != args_hash:
                        raise SwarmError(ErrorCode.state_conflict)
                    return await self._replay(db, previous)
                if row.revision != rev_to_int(expected_revision):
                    raise SwarmError(ErrorCode.stale_revision)
            await self.close_session(auth=auth, run_token=run_token, session_id=session_id)
            async with transaction(self._sessionmaker) as db:
                run_id, task_id = await leases.identify_token(db, run_token)
                row = await self._scoped_row(db, session_id, run_id, task_id, lock=True)
                saved = await db.scalar(  # параллельный close с тем же command_id уже записал результат: отдаём его же
                    select(BrowserOperationRow).where(
                        BrowserOperationRow.session_id == session_id, BrowserOperationRow.command_id == command_id
                    )
                )
                if saved is not None:
                    return await self._replay(db, saved)
                observation = await self._observation(db, row, None, row.revision, [])
                db.add(
                    BrowserOperationRow(
                        operation_id=uuid.uuid4(),
                        session_id=session_id,
                        command_id=command_id,
                        kind=kind.value,
                        arguments_hash=args_hash,
                        state="succeeded",
                        result=observation.model_dump(mode="json"),
                        session_revision_after=row.revision,
                    )
                )
                return observation
        page_id = None if operation.page_ref is None else uuid.UUID(operation.page_ref)
        async with transaction(self._sessionmaker) as db:
            if await self._paused(db):
                raise SwarmError(ErrorCode.system_paused)
            run = await self._auth_run(db, auth, run_token, network=True)
            row = await self._scoped_row(db, session_id, uuid.UUID(run.run_id), uuid.UUID(run.task_id), lock=True)
            previous = await db.scalar(
                select(BrowserOperationRow).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.command_id == command_id,
                )
            )
            if previous is not None:
                if previous.arguments_hash != args_hash:
                    raise SwarmError(ErrorCode.state_conflict)
                return await self._replay(db, previous)
            self._check_agent_operation(row, run, kind, expected_revision)
            await self._assert_no_inflight(db, session_id)
            page = await self._resolve_page(db, row, page_id, kind)
            if kind is BrowserOperationKind.type and args.get("secret_ref") is not None:
                raise SwarmError(ErrorCode.dependency_unavailable)
            if kind is BrowserOperationKind.type:
                try:
                    browser_guard.reject_sensitive_input(args.get("text"))
                except GuardViolation as violation:
                    raise error_from_guard(violation) from None
            if kind in (BrowserOperationKind.click, BrowserOperationKind.type, BrowserOperationKind.download):
                if page is None or row.renderer_handle is None:
                    raise SwarmError(ErrorCode.state_conflict)
            internal_handle = row.renderer_handle
            page_handle = None if page is None else page.renderer_page_handle

        if kind is BrowserOperationKind.navigate:
            await self._validate_url(args["url"])
        elif kind in (BrowserOperationKind.click, BrowserOperationKind.type):
            assert internal_handle is not None
            try:
                preflight = await self._renderer.inspect(
                    internal_handle,
                    page_handle=page_handle or "",
                    locator=operation.args.locator,  # type: ignore[attr-defined]
                )
            except RendererRefused as exc:  # нет элемента или страницы: чистый отказ до диспетча, повторить можно с другим локатором
                raise SwarmError(ErrorCode.validation_error, "Элемент не найден.") from exc
            except Exception as exc:
                raise SwarmError(ErrorCode.dependency_unavailable) from exc
            try:
                browser_guard.classify_interaction(
                    kind.value, form_kind=preflight.form_kind, input_type=preflight.input_type
                )
            except GuardViolation as violation:
                raise error_from_guard(violation) from None

        async with transaction(self._sessionmaker) as db:
            if await self._paused(db):
                raise SwarmError(ErrorCode.system_paused)
            run = await self._auth_run(db, auth, run_token, network=True)
            row = await self._scoped_row(db, session_id, uuid.UUID(run.run_id), uuid.UUID(run.task_id), lock=True)
            previous = await db.scalar(
                select(BrowserOperationRow).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.command_id == command_id,
                )
            )
            if previous is not None:
                if previous.arguments_hash != args_hash:
                    raise SwarmError(ErrorCode.state_conflict)
                return await self._replay(db, previous)
            self._check_agent_operation(row, run, kind, expected_revision)
            await self._assert_no_inflight(db, session_id)
            page = await self._resolve_page(db, row, page_id, kind)
            if row.renderer_handle != internal_handle or (page is None and page_handle is not None) or (
                page is not None and page.renderer_page_handle != page_handle
            ):
                raise SwarmError(ErrorCode.stale_revision)
            if row.renderer_handle is None:
                raise SwarmError(ErrorCode.dependency_unavailable)
            logical_key = f"browser:{session_id}:{command_id}"
            prepared = await operations.prepare(
                db,
                kind=OperationKind.browser_action,
                safety=(OperationSafety.nonrepeatable if kind in (BrowserOperationKind.click, BrowserOperationKind.type) else OperationSafety.read_only),
                logical_action_key=logical_key,
                arguments_hash=args_hash,
                task_id=row.task_id,
                origin_run_id=row.run_id,
                source_revision=row.revision,
            )
            db.add(
                BrowserOperationRow(
                    operation_id=uuid.uuid4(),
                    session_id=session_id,
                    command_id=command_id,
                    kind=kind.value,
                    arguments_hash=args_hash,
                    state="prepared",
                    external_operation_id=prepared.operation.operation_id,
                )
            )
            row.revision += 1
            row.updated_at = func.now()
            await self._emit(db, row)
            await db.flush()

        try:
            await self._dispatch(run_token, auth, prepared)
        except Exception as exc:
            await self._finish_not_dispatched(session_id, command_id, prepared)
            raise exc
        try:
            if kind is BrowserOperationKind.type and args.get("text"):
                self._typed_values.setdefault(session_id, set()).add(args["text"])
            async with transaction(self._sessionmaker) as db:
                op_row = await db.scalar(select(BrowserOperationRow).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.command_id == command_id,
                ).with_for_update())
                if op_row is not None:
                    op_row.state = "dispatched"
            raw = await asyncio.wait_for(self._render(kind, operation, internal_handle, page_handle), _RENDER_TIMEOUT)
            if raw is None:
                raw = RawObservation()
            for redirected in raw.redirects:
                await self._validate_url(redirected)
            if raw.final_url is not None:
                await self._validate_url(raw.final_url)
            if len(raw.new_pages) > 16:
                raise SwarmError(ErrorCode.payload_too_large)
            for child in raw.new_pages:
                for redirected in child.redirects:
                    await self._validate_url(redirected)
                await self._validate_url(child.final_url)
            typed_secret = args.get("text") if kind is BrowserOperationKind.type else None
            artifact_ref = await self._artifact(auth, raw, kind)
            async with transaction(self._sessionmaker) as db:
                row = await self._scoped_row(db, session_id, uuid.UUID(str(auth.run_id)), uuid.UUID(str(auth.task_id)), lock=True)
                op_row = await db.scalar(select(BrowserOperationRow).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.command_id == command_id,
                ).with_for_update())
                assert op_row is not None
                page = await self._resolve_page(db, row, page_id, kind)
                if kind is BrowserOperationKind.navigate:
                    page = BrowserPageRow(
                        page_ref=uuid.uuid4(),
                        session_id=session_id,
                        final_url=network_guard.safe_audit_url(raw.final_url or args["url"]),
                        renderer_page_handle=raw.page_handle,
                    )
                    db.add(page)
                elif page is not None:
                    if raw.final_url is not None:
                        page.final_url = network_guard.safe_audit_url(raw.final_url)
                    if raw.page_handle is not None:
                        page.renderer_page_handle = raw.page_handle
                link_refs: list[str] = []
                for child in raw.new_pages:
                    child_page_id = uuid.uuid4()
                    db.add(
                        BrowserPageRow(
                            page_ref=child_page_id,
                            session_id=session_id,
                            final_url=network_guard.safe_audit_url(child.final_url),
                            renderer_page_handle=child.handle,
                        )
                    )
                    link_refs.append(str(child_page_id))
                row.revision += 1
                row.updated_at = func.now()
                observation = await self._observation(
                    db, row, page, row.revision, [artifact_ref] if artifact_ref else [],
                    raw=raw,
                    secrets=tuple(self._typed_values.get(session_id, ()))
                    + (() if typed_secret is None else (typed_secret,)),
                    max_chars=int(args.get("max_chars", browser_limits()["max_text_chars"])),
                    link_refs=link_refs,
                )
                op_row.state = "succeeded"
                op_row.result = observation.model_dump(mode="json")
                op_row.session_revision_after = row.revision
                attempt_id = await self._attempt_id(db, prepared.operation.operation_id)
                await operations.finalize_success(db, attempt_id, result_artifact_id=None if artifact_ref is None else uuid.UUID(artifact_ref))
                await self._emit(db, row)
                return observation
        except SwarmError as exc:
            if exc.code is ErrorCode.forbidden and kind not in (
                BrowserOperationKind.click,
                BrowserOperationKind.type,
            ):
                await self._finish_guard_denied(session_id, command_id, prepared)
                raise
            await self._finish_unknown(session_id, command_id, prepared)
            raise SwarmError(ErrorCode.operation_unknown, operation_id=str(prepared.operation.operation_id)) from exc
        except Exception as exc:
            await self._finish_unknown(session_id, command_id, prepared)
            raise SwarmError(ErrorCode.operation_unknown, operation_id=str(prepared.operation.operation_id)) from exc

    async def _finish_not_dispatched(
        self, session_id: uuid.UUID, command_id: uuid.UUID, prepared: operations.Prepared
    ) -> None:
        async with transaction(self._sessionmaker) as db:
            attempt_id = await self._attempt_id(db, prepared.operation.operation_id)
            external = await db.get(ExternalOperation, prepared.operation.operation_id, with_for_update=True)
            if external is not None and external.state == "dispatched":
                await operations.mark_unknown(db, attempt_id, reason="browser dispatch outcome unknown")
                state = "unknown"
                result = {"status": "unknown", "limitations": ["renderer_outcome_unknown"]}
            else:
                await operations.finalize_failure(db, attempt_id, evidence_id=uuid.uuid4(), sent=Sent.no)
                state = "failed"
                result = {"status": "failed", "limitations": ["not_dispatched"]}
            row = await db.scalar(
                select(BrowserOperationRow)
                .where(BrowserOperationRow.session_id == session_id, BrowserOperationRow.command_id == command_id)
                .with_for_update()
            )
            if row is not None:
                row.state = state
                row.result = result

    async def _finish_unknown(
        self, session_id: uuid.UUID, command_id: uuid.UUID, prepared: operations.Prepared
    ) -> None:
        async with transaction(self._sessionmaker) as db:
            attempt_id = await self._attempt_id(db, prepared.operation.operation_id)
            await operations.mark_unknown(db, attempt_id, reason="browser outcome unknown")
            row = await db.scalar(
                select(BrowserOperationRow)
                .where(BrowserOperationRow.session_id == session_id, BrowserOperationRow.command_id == command_id)
                .with_for_update()
            )
            if row is not None:
                row.state = "unknown"
                row.result = {"status": "unknown", "limitations": ["renderer_outcome_unknown"]}

    async def _finish_guard_denied(
        self, session_id: uuid.UUID, command_id: uuid.UUID, prepared: operations.Prepared
    ) -> None:
        async with transaction(self._sessionmaker) as db:
            attempt_id = await self._attempt_id(db, prepared.operation.operation_id)
            await operations.finalize_failure(db, attempt_id, evidence_id=uuid.uuid4(), sent=Sent.yes)
            row = await db.scalar(
                select(BrowserOperationRow)
                .where(BrowserOperationRow.session_id == session_id, BrowserOperationRow.command_id == command_id)
                .with_for_update()
            )
            if row is not None:
                row.state = "failed"
                row.result = {"status": "failed", "limitations": ["target_denied"]}

    async def _dispatch(self, run_token: str, auth: AuthContext, prepared: operations.Prepared) -> None:
        async with transaction(self._sessionmaker) as db:
            if await self._paused(db):
                raise SwarmError(ErrorCode.system_paused)
            await self._auth_run(db, auth, run_token, network=True)
            await operations.dispatch(db, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision)

    async def _attempt_id(self, session: AsyncSession, operation_id: uuid.UUID) -> uuid.UUID:
        attempt_id = await session.scalar(
            select(OperationAttempt.attempt_id)
            .where(OperationAttempt.operation_id == operation_id)
            .order_by(OperationAttempt.attempt_no.desc())
        )
        if attempt_id is None:
            raise SwarmError(ErrorCode.state_conflict)
        return attempt_id

    async def _resolve_page(
        self, session: AsyncSession, row: BrowserSessionRow, page_id: uuid.UUID | None, kind: BrowserOperationKind
    ) -> BrowserPageRow | None:
        if page_id is not None:
            page = await session.get(BrowserPageRow, page_id)
            if page is None or page.session_id != row.session_id:
                raise _forbidden()
            return page
        if kind is BrowserOperationKind.navigate:
            return None
        return await session.scalar(
            select(BrowserPageRow)
            .where(BrowserPageRow.session_id == row.session_id, BrowserPageRow.closed_at.is_(None))
            .order_by(BrowserPageRow.opened_at.desc())
            .limit(1)
        )

    async def _assert_no_inflight(self, session: AsyncSession, session_id: uuid.UUID) -> None:
        pending = await session.scalar(
            select(BrowserOperationRow)
            .where(
                BrowserOperationRow.session_id == session_id,
                BrowserOperationRow.state.in_(("prepared", "dispatched", "unknown")),
            )
            .order_by(BrowserOperationRow.created_at)
            .limit(1)
        )
        if pending is not None:
            raise SwarmError(
                ErrorCode.operation_unknown,
                operation_id=None if pending.external_operation_id is None else str(pending.external_operation_id),
            )

    async def _render(
        self, kind: BrowserOperationKind, operation: SessionOperation, handle: str, page_handle: str | None
    ) -> RawObservation:
        args = operation.args

        async def approve(url: str) -> None:
            await self._validate_url(url)

        match kind:
            case BrowserOperationKind.navigate:
                return await self._renderer.navigate(handle, page_handle=page_handle, url=args.url, approve_redirect=approve)  # type: ignore[attr-defined]
            case BrowserOperationKind.click:
                return await self._renderer.click(
                    handle,
                    page_handle=page_handle or "",
                    locator=args.locator,
                    approve_redirect=approve,
                )  # type: ignore[attr-defined]
            case BrowserOperationKind.type:
                return await self._renderer.type_text(
                    handle,
                    page_handle=page_handle or "",
                    locator=args.locator,
                    text=args.text,
                    approve_redirect=approve,
                )  # type: ignore[attr-defined]
            case BrowserOperationKind.extract:
                return await self._renderer.extract(handle, page_handle=page_handle, max_chars=args.max_chars)  # type: ignore[attr-defined]
            case BrowserOperationKind.screenshot:
                return await self._renderer.screenshot(handle, page_handle=page_handle, max_bytes=browser_limits()["max_artifact_bytes"])  # type: ignore[attr-defined]
            case BrowserOperationKind.download:
                return await self._renderer.download(
                    handle, page_handle=page_handle or "", locator=args.locator, approve_redirect=approve,
                    max_bytes=browser_limits()["max_artifact_bytes"],
                )  # type: ignore[attr-defined]
            case _:
                raise SwarmError(ErrorCode.validation_error)

    async def _artifact(self, auth: AuthContext, raw: RawObservation, kind: BrowserOperationKind) -> str | None:
        if kind not in (BrowserOperationKind.screenshot, BrowserOperationKind.download):
            return None
        if raw.artifact is None:
            return None
        if len(raw.artifact) > _MAX_ARTIFACT_BYTES:
            raise SwarmError(ErrorCode.payload_too_large)
        if auth.task_id is None:
            raise _forbidden()
        async with transaction(self._sessionmaker) as db:
            owner_id = await db.scalar(select(Task.created_by).where(Task.id == auth.task_id))
        if owner_id is None:
            raise SwarmError(ErrorCode.not_found)
        async with self._sessionmaker() as db:
            artifact = await put_artifact(
                db,
                self._storage,
                owner_id=owner_id,
                created_by=self._producer_id,
                task_id=auth.task_id,
                content=raw.artifact,
                mime_type=raw.mime_type or ("image/png" if kind is BrowserOperationKind.screenshot else "application/octet-stream"),
                classification=ArtifactClassification.owner_private,
            )
            await db.commit()
        if kind is BrowserOperationKind.screenshot:
            try:  # кадр для ленты задачи: сбой не должен ломать сам скриншот
                from swarmdeck.services import frames

                async with transaction(self._sessionmaker) as db:
                    await frames.capture(db, auth.task_id, raw.artifact)
            except Exception:  # noqa: BLE001
                logging.getLogger("swarmdeck.browser").warning("frames.capture не удался для задачи %s", auth.task_id, exc_info=True)
        return artifact.artifact_id

    async def _observation(
        self,
        db: AsyncSession,
        row: BrowserSessionRow,
        page: BrowserPageRow | None,
        revision: int,
        artifacts: list[str],
        *,
        raw: RawObservation | None = None,
        secrets: tuple[str, ...] = (),
        limitations: list[str] | None = None,
        max_chars: int = _MAX_TEXT_CHARS,
        link_refs: list[str] | None = None,
    ) -> BrowserObservation:
        text, redaction_limits = _clean_text(None if raw is None else raw.text, secrets, max_chars)
        final_url = None if page is None else page.final_url
        if raw is not None and raw.final_url is not None:
            final_url = network_guard.safe_audit_url(raw.final_url)
        all_limits = list(limitations or ()) + redaction_limits
        return BrowserObservation(
            session_id=str(row.session_id),
            revision=int_to_rev(revision),
            page_ref=None if page is None else str(page.page_ref),
            final_url=final_url,
            observed_at=format_time(datetime.now(UTC)),
            text=text,
            link_refs=link_refs or [],
            artifact_refs=artifacts,
            evidence_ref=None,
            limitations=all_limits,
        )

    async def _replay(self, session: AsyncSession, row: BrowserOperationRow) -> BrowserObservation:
        if row.state == "succeeded" and row.result is not None:
            return BrowserObservation.model_validate(row.result)
        if row.state in ("prepared", "unknown", "dispatched"):
            raise SwarmError(
                ErrorCode.operation_unknown,
                operation_id=None if row.external_operation_id is None else str(row.external_operation_id),
            )
        if row.state == "failed":
            raise SwarmError(ErrorCode.dependency_unavailable)
        raise SwarmError(ErrorCode.state_conflict)

    async def close_session(self, *, auth: AuthContext | None = None, run_token: str | None = None, session_id: uuid.UUID) -> BrowserLease:
        async with transaction(self._sessionmaker) as db:
            if auth is not None and run_token is not None:
                run_id, task_id = await leases.identify_token(db, run_token)
                if auth.run_id is not None and auth.run_id != run_id:
                    raise _forbidden()
            elif auth is None:
                raise _forbidden()
            else:
                raise _forbidden()
            row = await self._scoped_row(db, session_id, run_id, task_id, lock=True)
            if row.state == BrowserState.closed.value:
                return _lease(row)
            if row.state != BrowserState.closing.value:
                transition(row.state, BrowserState.closing)
                row.state = BrowserState.closing.value
                row.revision += 1
            handle = row.renderer_handle
            lease_id = row.resource_lease_id
            if handle is not None:  # всё закрытие — под блокировкой строки: параллельный close ждёт и видит `closed`
                try:
                    await asyncio.wait_for(self._renderer.close_context(handle), _RENDER_TIMEOUT)
                except Exception as exc:
                    raise SwarmError(ErrorCode.dependency_unavailable) from exc
            if lease_id is not None:
                await _release_lease(
                    db,
                    lease_id,
                    ack_id=uuid.uuid5(uuid.NAMESPACE_URL, f"browser-session-close:{session_id}"),
                )
            transition(row.state, BrowserState.closed)
            row.state = BrowserState.closed.value
            row.renderer_handle = None
            row.closed_at = datetime.now(UTC)
            row.updated_at = func.now()
            row.revision += 1
            await self._emit(db, row)
            self._typed_values.pop(session_id, None)
            return _lease(row)

    async def request_handoff(
        self, *, auth: AuthContext, session_id: uuid.UUID, request: HandoffRequest
    ) -> BrowserLease:
        if not auth.is_owner or auth.owner_id is None:
            raise _forbidden()
        async with transaction(self._sessionmaker) as db:
            row = await db.scalar(select(BrowserSessionRow).where(BrowserSessionRow.session_id == session_id).with_for_update())
            if row is None:
                raise _forbidden()
            owner = await db.scalar(select(Task.created_by).where(Task.id == row.task_id))
            if owner != auth.owner_id:
                raise _forbidden()
            if row.revision != rev_to_int(request.expected_revision):
                raise SwarmError(ErrorCode.stale_revision)
            if await self._paused(db):  # при СТОП/паузе агентскую сессию владельцу не передают
                raise SwarmError(ErrorCode.system_paused)
            transition(row.state, BrowserState.handoff_pending)
            row.state = BrowserState.handoff_pending.value
            row.revision += 1
            row.handoff_ref = uuid.uuid4()
            note, _ = _clean_text(request.owner_note)
            row.owner_note = note
            transition(row.state, BrowserState.active_owner)
            row.state = BrowserState.active_owner.value
            row.revision += 1
            row.updated_at = func.now()
            await self._emit(db, row)
            return _lease(row)

    async def return_from_handoff(
        self, *, auth: AuthContext, session_id: uuid.UUID, request: HandoffReturn
    ) -> BrowserObservation:
        if not auth.is_owner or auth.owner_id is None:
            raise _forbidden()
        async with transaction(self._sessionmaker) as db:
            row = await db.scalar(select(BrowserSessionRow).where(BrowserSessionRow.session_id == session_id).with_for_update())
            if row is None:
                raise _forbidden()
            owner = await db.scalar(select(Task.created_by).where(Task.id == row.task_id))
            if owner != auth.owner_id:
                raise _forbidden()
            if row.revision != rev_to_int(request.expected_revision):
                raise SwarmError(ErrorCode.stale_revision)
            if await self._paused(db):
                raise SwarmError(ErrorCode.system_paused)
            if row.expires_at <= await db_now(db):  # истёкшую сессию не возобновляют: её уберёт sweep
                raise SwarmError(ErrorCode.state_conflict)
            unknown = await db.scalar(
                select(BrowserOperationRow.operation_id).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.state.in_(("prepared", "unknown", "dispatched")),
                ).limit(1)
            )
            if unknown is not None:
                raise SwarmError(ErrorCode.operation_unknown)
            if row.state == BrowserState.active_owner.value:
                transition(row.state, BrowserState.resume_pending)
                row.state = BrowserState.resume_pending.value
                row.revision += 1
            elif row.state != BrowserState.resume_pending.value:
                raise SwarmError(ErrorCode.state_conflict)
            handle = row.renderer_handle
            page = await self._resolve_page(db, row, None, BrowserOperationKind.extract)
        try:
            raw = await self._renderer.extract(handle or "", page_handle=None if page is None else page.renderer_page_handle, max_chars=20_000)
            for redirected in raw.redirects:
                await self._validate_url(redirected)
            if raw.final_url is not None:
                await self._validate_url(raw.final_url)
        except Exception as exc:
            revision = await self._restore_owner_handoff(session_id)
            raise SwarmError(ErrorCode.dependency_unavailable, current_revision=revision) from exc
        paused = False
        revision: str | None = None
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            assert row is not None
            if await self._paused(db):
                transition(row.state, BrowserState.active_owner)
                row.state = BrowserState.active_owner.value
                row.revision += 1
                row.updated_at = func.now()
                revision = int_to_rev(row.revision)
                paused = True
                await self._emit(db, row)
            else:
                transition(row.state, BrowserState.active_agent)
                row.state = BrowserState.active_agent.value
                row.revision += 1
                observation = await self._observation(
                    db,
                    row,
                    page,
                    row.revision,
                    [],
                    raw=raw,
                    secrets=tuple(self._typed_values.get(session_id, ())),
                )
                await self._emit(db, row)
                return observation
        if paused:
            raise SwarmError(ErrorCode.system_paused, current_revision=revision)
        raise SwarmError(ErrorCode.state_conflict)

    async def _restore_owner_handoff(self, session_id: uuid.UUID) -> str | None:
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            if row is None or row.state != BrowserState.resume_pending.value:
                return None
            transition(row.state, BrowserState.active_owner)
            row.state = BrowserState.active_owner.value
            row.revision += 1
            row.updated_at = func.now()
            await self._emit(db, row)
            return int_to_rev(row.revision)

    async def mark_renderer_lost(self, session_id: uuid.UUID) -> BrowserObservation:
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            if row is None:
                raise SwarmError(ErrorCode.not_found)
            result = await db.execute(
                select(BrowserOperationRow).where(
                    BrowserOperationRow.session_id == session_id,
                    BrowserOperationRow.state.in_(("prepared", "dispatched")),
                ).with_for_update()
            )
            for operation in result.scalars():
                operation_state = "unknown"
                operation_result = {"status": "unknown", "limitations": ["renderer_lost"]}
                if operation.external_operation_id is not None:
                    attempt_id = await self._attempt_id(db, operation.external_operation_id)
                    external = await db.get(
                        ExternalOperation, operation.external_operation_id, with_for_update=True
                    )
                    if external is not None and external.state == "dispatched":
                        await operations.mark_unknown(db, attempt_id, reason="browser renderer lost")
                    elif external is not None and external.state == "prepared":
                        await operations.finalize_failure(
                            db, attempt_id, evidence_id=uuid.uuid4(), sent=Sent.no
                        )
                        operation_state = "failed"
                        operation_result = {"status": "failed", "limitations": ["not_dispatched", "renderer_lost"]}
                operation.state = operation_state
                operation.result = operation_result
            if row.state not in (BrowserState.lost.value, BrowserState.closed.value):
                transition(row.state, BrowserState.lost)
                row.state = BrowserState.lost.value
                row.revision += 1
                row.updated_at = func.now()
                await self._emit(db, row)
            # рендерер потерян: контекст недостижим и не восстановим (раннер закрывает контексты оборвавшегося
            # соединения, мёртвый Chrome забирает их с собой) — аренда не должна держать пул до конца запуска
            if row.resource_lease_id is not None:
                await _release_lease(
                    db,
                    row.resource_lease_id,
                    ack_id=uuid.uuid5(uuid.NAMESPACE_URL, f"browser-renderer-lost:{session_id}"),
                )
            self._typed_values.pop(session_id, None)
            return await self._observation(db, row, None, row.revision, [], limitations=["renderer_lost"])

    async def sweep_expired(self) -> int:
        """Закрытие просроченных сессий. `closing` тоже выбирается: прошлая неудача закрытия (раннер был
        недоступен) не ловушка — каждый проход повторяет попытку, пока отсутствие контекста не доказано."""
        async with transaction(self._sessionmaker) as db:
            ids = list((await db.scalars(
                select(BrowserSessionRow.session_id).where(
                    BrowserSessionRow.expires_at <= func.now(),
                    BrowserSessionRow.state != BrowserState.closed.value,
                )
            )).all())
        completed = 0
        for session_id in ids:
            try:
                closed = await self._close_internal(session_id)
            except Exception:  # noqa: BLE001 — одна битая сессия не должна останавливать закрытие остальных
                log.error("свип браузерных сессий: не удалось закрыть %s", session_id, exc_info=True)
                continue
            completed += int(closed)
        return completed

    async def _close_internal(self, session_id: uuid.UUID) -> bool:
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            if row is None or row.state == BrowserState.closed.value:
                return False
            if row.state != BrowserState.closing.value:
                transition(row.state, BrowserState.closing)
                row.state = BrowserState.closing.value
                row.revision += 1
            handle, lease_id = row.renderer_handle, row.resource_lease_id
        if handle is not None:
            try:
                await asyncio.wait_for(self._renderer.close_context(handle), _RENDER_TIMEOUT)
            except Exception:
                return False  # состояние `closing` остаётся: следующий проход свипа повторит
        async with transaction(self._sessionmaker) as db:
            row = await db.get(BrowserSessionRow, session_id, with_for_update=True)
            assert row is not None
            if row.state == BrowserState.closed.value:
                return True  # параллельное закрытие успело раньше: цель достигнута
            if lease_id is not None:
                await _release_lease(
                    db, lease_id, ack_id=uuid.uuid5(uuid.NAMESPACE_URL, f"browser-session-close:{session_id}")
                )
            transition(row.state, BrowserState.closed)
            row.state = BrowserState.closed.value
            row.renderer_handle = None
            row.closed_at = datetime.now(UTC)
            row.revision += 1
            await self._emit(db, row)
            self._typed_values.pop(session_id, None)
            return True

    async def start(self) -> None:
        from swarmdeck.browser.stop_participant import BrowserStopParticipant

        await BrowserStopParticipant(self._sessionmaker).start()

    async def tick_stop(self) -> Any:
        from swarmdeck.browser.stop_participant import BrowserStopParticipant

        return await BrowserStopParticipant(self._sessionmaker).tick()
