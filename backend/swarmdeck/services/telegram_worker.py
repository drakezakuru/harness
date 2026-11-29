"""Injectable Telegram broker workers. Network calls run outside database transactions."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select

from dontdo.guards import telegram as guards
from dontdo.guards.base import GuardViolation
from swarmdeck.core.db import transaction
from swarmdeck.core.models.telegram import TelegramEffect, TelegramRegistry
from swarmdeck.services import approvals, stop
from swarmdeck.services import telegram as service
from swarmdeck.wire.c15_system import AckState
from swarmdeck.wire.errors import ErrorCode, SwarmError, error_from_guard


class BotTransport(Protocol):
    """Trusted broker resolves a credential reference internally; no secrets in agent DTOs."""

    async def call(
        self, credential_id: uuid.UUID, method: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...
    async def aclose(self) -> None: ...


class TelegramRejected(Exception):
    """Transport has a definitive API rejection, not an ambiguous timeout."""


def classify_api_response(status_code: int, result) -> dict:
    """Ответ Bot API → результат, окончательный отказ или неизвестный исход.

    Окончательным отказом считается только полноценный конверт Bot API (`ok:false` с кодом и описанием):
    настоящий отказ приходит с HTTP 400 и всё равно содержит конверт. Пустой или чужой JSON
    (посредник, 502, обрезанный ответ) — не отказ Telegram, а неизвестный исход: повторять вслепую нельзя.
    """
    if isinstance(result, dict) and result.get("ok") is False:
        error = result.get("error_code")
        description = result.get("description")
        if type(error) is int and isinstance(description, str) and description:
            raise TelegramRejected()
        raise SwarmError(ErrorCode.operation_unknown)
    if status_code >= 400 or not isinstance(result, dict) or result.get("ok") is not True:
        raise SwarmError(ErrorCode.operation_unknown)
    data = result.get("result")
    return data if isinstance(data, dict) else {"result": data}


@dataclass(frozen=True)
class BrokerConfig:
    external_sending: bool = False
    poll_seconds: float = 0.5
    send_timeout_seconds: float = 30.0


class TelegramWorker:
    def __init__(
        self, sessionmaker, transport: BotTransport, config: BrokerConfig = BrokerConfig()
    ):
        self.sessionmaker = sessionmaker
        self.transport = transport
        self.config = config
        self.holder_id = uuid.uuid4()
        self.active: dict[uuid.UUID, asyncio.Task] = {}
        self.closing = False
        self.credential_locks: dict[uuid.UUID, asyncio.Lock] = {}

    async def start(self):
        async with transaction(self.sessionmaker) as session:
            await service.control(session)
            # Any previously dispatched effect is ambiguous, never re-enqueued on restart.
            rows = list(
                await session.scalars(
                    select(TelegramEffect)
                    .where(TelegramEffect.state == "dispatched")
                    .with_for_update()
                )
            )
            for row in rows:
                row.state = "unknown"
                row.revision += 1
            await stop.configure_participant(
                session, "telegram_broker", configured=True, required=True
            )
        self.closing = False

    async def tick(self):
        if self.closing:
            return
        async with transaction(self.sessionmaker) as session:
            snapshot = await stop.get_system_snapshot(session)
        barrier = snapshot.stop_barrier
        if barrier:
            for child in getattr(self, "managed_children", ()):
                await child.aclose()
            for task in list(self.active.values()):
                task.cancel()
            if self.active:
                await asyncio.gather(*list(self.active.values()), return_exceptions=True)
            async with transaction(self.sessionmaker) as session:
                await service.control(session)
                rows = list(
                    await session.scalars(
                        select(TelegramEffect)
                        .where(TelegramEffect.state == "dispatched")
                        .with_for_update()
                    )
                )
                for row in rows:
                    row.state = "unknown"
                    row.revision += 1
                await stop.acknowledge(
                    session,
                    participant="telegram_broker",
                    barrier_id=uuid.UUID(barrier.barrier_id),
                    stop_epoch=int(barrier.stop_epoch),
                    state=AckState.stopped,
                    pending_refs=[],
                )
            return
        if not self.config.external_sending or snapshot.paused:
            return
        async with transaction(self.sessionmaker) as session:
            ctl = await service.control(session, dispatch=True)
            now = await service.clock(session)
            rows = list(
                await session.scalars(
                    select(TelegramEffect)
                    .where(
                        TelegramEffect.state == "queued",
                        TelegramEffect.scheduled_at <= now,
                        TelegramEffect.stop_epoch == ctl.stop_epoch,
                        TelegramEffect.restore_epoch == ctl.restore_epoch,
                    )
                    .order_by(TelegramEffect.scheduled_at)
                    .limit(10)
                )
            )
            ids = [r.id for r in rows]
        for id in ids:
            if id not in self.active:
                task = asyncio.create_task(self.dispatch(id))
                self.active[id] = task
                task.add_done_callback(lambda t, id=id: self.active.pop(id, None))

    async def dispatch(self, id):
        async with transaction(self.sessionmaker) as session:
            row = await session.get(TelegramEffect, id)
            bot = await session.get(TelegramRegistry, row.bot_id) if row else None
            credential_id = bot.credential_id if bot else None
        if credential_id is None:
            return
        lock = self.credential_locks.setdefault(credential_id, asyncio.Lock())
        async with lock:
            await self._dispatch_locked(id)

    async def _dispatch_locked(self, id):
        try:
            async with transaction(self.sessionmaker) as session:
                ctl = await service.control(session, dispatch=True)
                row = await session.get(
                    TelegramEffect, id, with_for_update=True, populate_existing=True
                )
                if row is None or row.state != "queued":
                    return
                if row.stop_epoch != ctl.stop_epoch or row.restore_epoch != ctl.restore_epoch:
                    raise SwarmError(ErrorCode.stale_run)
                if row.scheduled_at > await service.clock(session):
                    return
                bot, _, _ = await service.route(
                    session,
                    row.owner_id,
                    row.bot_id,
                    row.target_id,
                    uuid.UUID(row.binding["topic_id"]) if row.binding.get("topic_id") else None,
                    enabled=True,
                )
                if bot.credential_id is None:
                    raise SwarmError(ErrorCode.dependency_unavailable)
                credential_id = bot.credential_id
                from swarmdeck.core.models.credentials import CredentialRow

                credential = await session.get(CredentialRow, credential_id, with_for_update=True)
                if (
                    credential is None
                    or not credential.manual_enabled
                    or credential.secret_ciphertext is None
                    or credential.health in {"dead", "exhausted"}
                    or (
                        credential.expires_at
                        and credential.expires_at <= await service.clock(session)
                    )
                ):
                    raise SwarmError(ErrorCode.dependency_unavailable)
                lease = await service.acquire_broker(session, credential_id, self.holder_id)
                await service.require_broker(session, credential_id, self.holder_id, lease.epoch)
                current = await service.current_effect(session, row)
                try:
                    guards.require_dispatch(
                        external_enabled=self.config.external_sending,
                        approved=row.approval_id is not None,
                        current=current,
                    )
                except GuardViolation as exc:
                    raise error_from_guard(exc) from None
                await approvals.consume(
                    session,
                    owner_id=row.owner_id,
                    approval_id=row.approval_id,
                    target=service.action_target(row),
                    operation_id=row.id,
                )
                row.state = "dispatched"
                row.broker_epoch = lease.epoch
                row.revision += 1
                payload = row.payload.copy()
                method = payload.pop("method")
                await service.emit(session, row, "telegram.effect_dispatched")
            # Durable dispatch boundary precedes the external effect. Timeout/cancellation => unknown.
            try:
                result = await asyncio.wait_for(
                    self.transport.call(credential_id, method, payload),
                    timeout=self.config.send_timeout_seconds,
                )
                service.checked(result)
                remote_id = result.get("message_id") or result.get("message_thread_id")
                await self.finish(id, "sent", str(remote_id) if remote_id is not None else None)
            except TelegramRejected:
                await self.finish(id, "failed")
            except BaseException:
                await asyncio.shield(self.finish(id, "unknown"))
                raise
        except SwarmError:
            # Pre-dispatch refusals leave the queue visible, not sent and not silently retried externally.
            return
        except Exception:
            # State has already been settled conservatively; never log raw transport errors.
            return

    async def finish(self, id, state, remote_id=None):
        async with transaction(self.sessionmaker) as session:
            await service.control(session)
            row = await session.get(
                TelegramEffect, id, with_for_update=True, populate_existing=True
            )
            if row and row.state == "dispatched":
                row.state, row.remote_message_id = state, remote_id
                row.revision += 1
                await service.emit(session, row, "telegram.effect_settled")

    async def run(self):
        await self.start()
        try:
            while not self.closing:
                await self.tick()
                await asyncio.sleep(self.config.poll_seconds)
        finally:
            await self.aclose()

    async def aclose(self):
        self.closing = True
        for task in list(self.active.values()):
            task.cancel()
        await asyncio.gather(*list(self.active.values()), return_exceptions=True)
        await self.transport.aclose()


class EncryptedBotTransport:
    """Optional HTTP Bot API transport, with runtime-only credential decryption and no URL logging."""

    def __init__(self, sessionmaker, keys, *, client):
        self.sessionmaker, self.keys, self.client = sessionmaker, keys, client

    async def call(self, credential_id, method, payload):
        import re

        from swarmdeck.core.models.credentials import CredentialRow
        from swarmdeck.services.credentials import _audit, _decrypt_row

        async with transaction(self.sessionmaker) as session:
            row = await session.get(CredentialRow, credential_id)
            if row is None or row.zone != "owner" or not row.manual_enabled:
                raise SwarmError(ErrorCode.forbidden)
            value = _decrypt_row(row, self.keys)
            _audit(
                session,
                row,
                actor_id="telegram_broker",
                action="secret_read",
                context_kind="service",
            )
        try:
            token = value.reveal_bytes().decode()
            if not re.fullmatch(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,100}", token):
                raise SwarmError(ErrorCode.validation_error)
            # The injected client must disable request URL logging. Exception objects never escape.
            try:
                response = await self.client.post(
                    "https://api.telegram.org/bot" + token + "/" + method, json=payload
                )
                status_code = getattr(response, "status_code", 200)
                result = response.json()
            except SwarmError:
                raise
            except Exception:
                raise SwarmError(ErrorCode.operation_unknown) from None
            return classify_api_response(status_code, result)
        finally:
            value.clear()

    async def aclose(self):
        await self.client.aclose()
