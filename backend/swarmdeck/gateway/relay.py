"""Шлюз к моделям: chat completions с резервом ДО отправки, учётом и честным исходом (→ B29, B30).

Порядок каждого вызова: fencing run + допуск (намерение и резерв, одна транзакция) → fencing + dispatch
(commit до сети) → upstream ВНЕ транзакции → расчёт: успех / известная ошибка провайдера / неизвестный исход.
После первого байта клиенту fallback невозможен; закрытый клиентом поток, СТОП и обрыв источника дают
`unknown` с удержанием полной границы (ничего не «бесплатно» по умолчанию).

Расчёт всегда идёт отдельной задачей: отмена запроса не обрывает транзакцию и не порождает второй расчёт.
Поток читает собственная задача («насос»), поэтому учёт не зависит от того, закроет ли клиент генератор.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, SystemControl
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.gateway import chat, pricing
from swarmdeck.gateway.active import ActiveCall, ActiveCalls
from swarmdeck.gateway.models import ModelSpec, Secret, SourceConfig, SourceResolver
from swarmdeck.gateway.safe_fetch import PinnedRequest, Resolver, SystemResolver, pin_url
from swarmdeck.services import credentials, leases, paid_calls, provider_errors, readiness, sources
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.common import load_singleton
from swarmdeck.services.gateway_evidence import EvidenceRecorder
from swarmdeck.wire.c18_credentials import CredentialPurpose
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import decimal_to_money

log = logging.getLogger("swarmdeck.gateway")

ADAPTER = "openai_chat/1"
_ERROR_BODY_LIMIT = 64 * 1024
_RETRY_AFTER_MIN_MS = 1_000
_UNAVAILABLE = "Источник модели недоступен."


@dataclass(frozen=True)
class JsonResult:
    body: bytes
    headers: dict[str, str]
    status: int = 200


@dataclass
class StreamResult:
    iterator: AsyncGenerator[bytes, None]
    headers: dict[str, str]
    on_close: Callable[[], None]

    async def aclose(self) -> None:
        """Явное закрытие: работает и когда генератор так и не был запущен (его `finally` тогда не выполнится)."""
        self.on_close()
        with contextlib.suppress(Exception):
            await self.iterator.aclose()


ChatResult = JsonResult | StreamResult


class _Admitted:
    """Допуск текущего вызова: идентификаторы и выбранный маршрут."""

    def __init__(
        self, adm: paid_calls.Admission, source: SourceConfig, spec: ModelSpec, auth: AuthContext
    ) -> None:
        self.adm = adm
        self.source = source
        self.spec = spec
        self.auth = auth
        self.operation_id: uuid.UUID = adm.operation.operation_id
        self.attempt_id: uuid.UUID = adm.attempt.attempt_id
        self.settling = False  # расчёт уже запущен: второй (по отмене, по сбою) не нужен
        self.purpose = CredentialPurpose.task  # назначение чтения ключа: рабочий вызов агента или проверка по просьбе владельца
        self.secret: Secret | None = None  # ключ из домена ключей: читается в транзакции dispatch, в базе не хранится
        self.pin: PinnedRequest | None = None  # проверенный адрес источника; None — закрепления нет (подставной transport)
        self.user_request_count: int | None = None  # пользовательские ходы запроса; 0 — чисто синтетический/служебный вызов

    def api_key(self) -> str:
        key = self.secret or self.source.api_key
        if key is None:
            raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=str(self.operation_id))
        return key.reveal()

    def headers(self, correlation_id: str) -> dict[str, str]:
        return {
            "X-Swarm-Operation-Id": str(self.operation_id),
            "X-Swarm-Attempt-Id": str(self.attempt_id),
            "X-Correlation-Id": correlation_id,
        }


class _Stopped(Exception):
    """Ожидание источника прервано сигналом остановки (СТОП, закрытие клиентом, закрытие шлюза)."""


class _TooLarge(Exception):
    pass


@dataclass(frozen=True)
class _Closed:
    """Конец потока для читателя: `error` — поток оборван, читатель обязан получить сбой, а не тихий конец."""

    error: SwarmError | None = None


class _UpstreamRejected(SwarmError):
    """Источник ответил ошибкой (статус известен, расчёт попытки сделан): основание для перехода к следующему бесплатному источнику."""

    def __init__(self, status: int, error: SwarmError) -> None:
        super().__init__(
            error.code, error.message, retry_after_ms=error.retry_after_ms, operation_id=error.operation_id, field_errors=error.field_errors
        )
        self.status = status


def _fallback_worthy(status: int) -> bool:
    """429/402, 5xx и отказ ключа/доступа (401/403/408) — беда источника, а не запроса; 400/404/413/422 другой источник не исправит."""
    return status in (401, 402, 403, 408, 429) or status >= 500


def _provider_key(source: SourceConfig) -> str:
    """Провайдер источника: префикс `account_ref` («провайдер:метка»), иначе хост base_url.
    Квота/авторизация привязаны к провайдеру/ключу, а не к конкретному источнику."""
    ref = source.account_ref
    if ref and ":" in ref:
        return ref.split(":", 1)[0].strip().lower()
    return (urlsplit(source.base_url).hostname or "").lower()


def _provider_blocked(exc: SwarmError) -> bool:
    """Квота исчерпана или ключ не принят: остальные источники того же провайдера не пробуем."""
    return any(fe.code in ("quota_exhausted", "auth_invalid") for fe in exc.field_errors)


def _upstream_error(status: int, headers: httpx.Headers, operation_id: uuid.UUID, body: bytes | None = None) -> SwarmError:
    return _UpstreamRejected(status, _upstream_error_plain(status, headers, operation_id, body))


def _upstream_error_plain(
    status: int, headers: httpx.Headers, operation_id: uuid.UUID, body: bytes | None = None
) -> SwarmError:
    """Ответ источника → закрытый код Wire без эха тела и адреса источника.

    Квота (402/429 с маркерами квоты) отличается от короткого лимита частоты: она не
    ретраится до reset-времени (`retry_after_ms`), маркер `quota_exhausted` запрещает
    повтор внутри провайдера. Авторизация (401/403 с маркерами ключа) — маркер `auth_invalid`."""
    op = str(operation_id)
    classified = provider_errors.classify_provider_error(status, headers, body)
    if classified.error_class is provider_errors.ProviderErrorClass.quota_exhausted:
        return SwarmError(
            ErrorCode.rate_limited,
            retry_after_ms=classified.retry_after_ms,
            operation_id=op,
            field_errors=[FieldError(field="$", code="quota_exhausted")],
        )
    if classified.error_class is provider_errors.ProviderErrorClass.auth_invalid:
        return SwarmError(
            ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=op,
            field_errors=[FieldError(field="$", code="auth_invalid")],
        )
    if classified.error_class is provider_errors.ProviderErrorClass.rate_limited:
        return SwarmError(
            ErrorCode.rate_limited,
            retry_after_ms=classified.retry_after_ms if classified.retry_after_ms is not None else _RETRY_AFTER_MIN_MS,
            operation_id=op,
        )
    if classified.error_class is provider_errors.ProviderErrorClass.request_invalid:
        return SwarmError(
            ErrorCode.validation_error,
            "Источник отклонил запрос.",
            field_errors=[FieldError(field="$", code="upstream_rejected")],
            operation_id=op,
        )
    return SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=op)


def _status_outcome(status: int, headers: httpx.Headers, body: bytes | None = None) -> tuple[str, int | None]:
    """Статус источника → исход для breaker/health: квота → cooldown до reset (без reset — бэкофф с потолком),
    429 → cooldown по Retry-After, 401/403 с маркерами ключа → ключ мёртв (403 по политике/гео ключ мёртвым не объявляет),
    408 и 5xx → transient (запрос можно повторить у другого источника), остальные 4xx — источник жив."""
    classified = provider_errors.classify_provider_error(status, headers, body)
    cls = provider_errors.ProviderErrorClass
    if classified.error_class is cls.quota_exhausted:
        return "quota_exhausted", classified.retry_after_ms
    if classified.error_class is cls.rate_limited:
        return "rate_limited", classified.retry_after_ms if classified.retry_after_ms is not None else _RETRY_AFTER_MIN_MS
    if classified.error_class is cls.auth_invalid:
        return "auth_failed", None
    if classified.error_class is cls.network:
        return "transient", None
    return "reachable", None


async def _race[T](call: ActiveCall, awaitable: Awaitable[T]) -> T:
    """Ждёт `awaitable`, но уступает сигналу остановки вызова: тогда `_Stopped`, а само ожидание отменяется."""
    if call.cancel.is_set():
        if asyncio.iscoroutine(awaitable):
            awaitable.close()
        raise _Stopped
    work = asyncio.ensure_future(awaitable)
    stop = asyncio.ensure_future(call.cancel.wait())
    try:
        await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
        if work.done():
            return work.result()
        raise _Stopped
    finally:
        work.cancel()
        stop.cancel()
        await asyncio.gather(work, stop, return_exceptions=True)


async def _next(chunks: AsyncIterator[bytes]) -> bytes | None:
    try:
        return await anext(chunks)
    except StopAsyncIteration:
        return None


async def _close(response: httpx.Response) -> None:
    with contextlib.suppress(Exception):
        await response.aclose()


class Gateway:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        sources: SourceResolver,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        pin_endpoints: bool = True,
        registry: ActiveCalls | None = None,
        connect_timeout: float = 15.0,
        read_timeout: float = 120.0,
        finalize_timeout: float = 20.0,
        stall_timeout: float = 60.0,
        stream_queue_chunks: int = 16,
        max_response_bytes: int = chat.MAX_BODY_BYTES,
        max_attempts: int = 3,
        keys: CryptoKeyRing | None = None,
        evidence: EvidenceRecorder | None = None,
    ) -> None:
        self._keys = keys
        self._evidence = evidence
        self._sessionmaker = sessionmaker
        self._sources = sources
        self._transport = transport
        # Боевой путь (без подставного transport) закрепляет проверенный IP (→ B38); подставной transport обходится
        # без DNS, пока не задан resolver. `pin_endpoints=False` — только явный локальный стенд (loopback).
        if not pin_endpoints:
            resolver = None
        elif resolver is None and transport is None:
            resolver = SystemResolver()
        self._resolver = resolver
        self.registry = registry or ActiveCalls()
        self.shutting_down = False  # процесс выходит: оборванные вызовы — не сбой задач, их запуски подхватит восстановление
        self._timeout = httpx.Timeout(read_timeout, connect=connect_timeout)
        self._finalize_timeout = finalize_timeout
        self._stall_timeout = stall_timeout
        self._queue_chunks = stream_queue_chunks
        self._max_response = max_response_bytes
        self._max_attempts = max_attempts
        self._client: httpx.AsyncClient | None = None

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport, timeout=self._timeout, follow_redirects=False, trust_env=False
            )
        return self._client

    async def list_models(self, auth: AuthContext) -> list[dict[str, Any]]:
        caps = set(auth.capability_refs)
        return [
            {"id": alias, "object": "model", "owned_by": "swarmdeck"}
            for alias, spec in await self._sources.models()
            if self._allowed(caps, spec)
        ]

    @staticmethod
    def _allowed(caps: set[str], spec: ModelSpec) -> bool:
        if spec.requires_reservation:
            return "llm.paid" in caps
        return "llm.free" in caps or "llm.paid" in caps

    async def _route(
        self, alias: str, auth: AuthContext, exclude: frozenset[str] = frozenset(), *, free_only: bool = False
    ) -> tuple[SourceConfig, ModelSpec]:
        candidates = await self._sources.candidates(alias)
        if not candidates:
            # Не путать неизвестную модель с временным cooldown/пробой всех
            # источников: второе — dependency_unavailable и повтор позже,
            # а не мгновенный RunStopped для уже работающего агента.
            if await self._sources.known_alias(alias):
                raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE)
            raise SwarmError(ErrorCode.not_found)
        caps = set(auth.capability_refs)
        allowed_any = False
        for source in candidates:  # порядок задаёт resolver: бесплатные раньше платных
            if source.source_id in exclude:
                continue  # уже пробовали в этом вызове
            spec = source.models[alias]
            if not self._allowed(caps, spec):
                continue
            if free_only and spec.requires_reservation:
                continue  # переход после сбоя бесплатного источника никогда не ведёт к платному
            allowed_any = True
            if source.probe and not await self._claim_probe(source):
                continue  # пробу выиграл другой запрос: этот источник сейчас не наш
            return source, spec
        if allowed_any:
            raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE)  # все подходящие источники на cooldown/пробе
        raise SwarmError(ErrorCode.forbidden)

    async def _claim_probe(self, source: SourceConfig) -> bool:
        claim = getattr(self._sources, "claim_probe", None)
        if claim is None:
            return True  # резолвер без учёта здоровья (тесты, стенд): пробы нет
        try:
            return bool(await claim(source.source_id))
        except Exception:  # noqa: BLE001 — нет учёта здоровья: источник не пробуем, а не берём вслепую
            log.warning("шлюз: lease пробы источника %s не получен", source.source_id)
            return False

    async def _report(self, source: SourceConfig, outcome: str, retry_after_ms: int | None = None) -> None:
        """Исход вызова → здоровье источника. Учёт best-effort: сбой записи ответа клиенту не меняет."""
        report = getattr(self._sources, "report_outcome", None)
        if report is None:
            return
        try:
            await asyncio.shield(report(source.source_id, outcome, retry_after_ms))
        except Exception:  # noqa: BLE001
            log.warning("шлюз: исход вызова источника %s не записан", source.source_id)

    async def _report_call(self, ad: _Admitted, outcome: str, retry_after_ms: int | None = None) -> None:
        """Только рабочие вызовы агентов влияют на здоровье и breaker: проверка владельца маршруты не меняет."""
        if ad.purpose is CredentialPurpose.task:
            await self._report(ad.source, outcome, retry_after_ms)

    async def stop_calls(self, reason: str = "stop", *, grace_seconds: float = 10.0) -> list[uuid.UUID]:
        """Закрывает живые вызовы, ждёт их расчётов и возвращает ещё не рассчитанные operation_id (для ack СТОП)."""
        if reason == "shutdown":
            self.shutting_down = True
        self.registry.close_all(reason)
        await self.registry.wait_idle(grace_seconds)
        return self.registry.pending_refs()

    # ---- учёт ----------------------------------------------------------------------------------------

    def _usage(
        self,
        ad: _Admitted,
        *,
        outcome: str,
        sent: str,
        report: chat.UsageReport | None = None,
        cost: Decimal | None = None,
    ) -> paid_calls.UsageDraft:
        spec, source, auth = ad.spec, ad.source, ad.auth
        free = not spec.requires_reservation
        known = free or cost is not None
        limitations: list[str] = ["usage_out_of_range"] if report is not None and report.anomalous else []
        if ad.user_request_count == 0:
            # чисто синтетический/служебный вызов (tool-attachments, без пользовательских ходов):
            # расход денег учитывается как обычно, но пользовательским запросом квоты он не считается
            limitations.append("synthetic_request")
        return paid_calls.usage_draft(
            operation_id=ad.operation_id,
            service=source.name,
            account_ref=source.account_ref,
            credential_id=source.credential.credential_id if source.credential else None,
            model=spec.alias,
            outcome=outcome,
            sent=sent,
            paid=False if free else True,
            cost_usd="0" if free else (decimal_to_money(cost) if cost is not None else None),
            cost_basis="free_confirmed" if free else ("tariff_calculated" if known else "unknown"),
            tokens_in=report.tokens_in if report else None,
            tokens_out=report.tokens_out if report else None,
            task_id=auth.task_id,
            run_id=auth.run_id,
            source_id=source.source_id,
            source_revision=source.revision,
            price_revision=source.price_revision,
            reported_model=report.reported_model if report else None,
            transport_protocol="openai_chat",
            limitations=tuple(limitations),
        )

    async def _in_txn(self, work: Callable[[AsyncSession], Coroutine[Any, Any, Any]]) -> Any:
        async with asyncio.timeout(self._finalize_timeout):
            async with transaction(self._sessionmaker) as session:
                return await work(session)

    async def _settle_success(self, ad: _Admitted, report: chat.UsageReport) -> None:
        cost = None if report.anomalous else pricing.actual_cost_usd(ad.spec, report.tokens_in, report.tokens_out)
        draft = self._usage(ad, outcome="success", sent="yes", report=report, cost=cost)
        await self._in_txn(
            lambda s: paid_calls.settle_success(
                s, ad.attempt_id, usage=draft, event_key=f"final:{ad.attempt_id}"
            )
        )

    async def _settle_unknown(self, ad: _Admitted, reason: str, *, cancelled: bool) -> None:
        draft = self._usage(ad, outcome="cancelled" if cancelled else "unknown", sent="unknown")
        await self._in_txn(
            lambda s: paid_calls.settle_unknown(
                s, ad.attempt_id, reason=reason, usage=draft, event_key=f"final:{ad.attempt_id}"
            )
        )

    async def _evidence_id(
        self, ad: _Admitted, *, status: int | None, reason: str | None, body: bytes | None, sent: bool
    ) -> uuid.UUID | None:
        if self._evidence is None:
            return uuid.uuid4()  # стенд без хранилища: ссылка в никуда, как раньше
        recorded = await self._evidence.record(
            operation_id=ad.operation_id, host=urlsplit(ad.source.base_url).hostname, status=status, reason=reason, body=body, sent=sent
        )
        return recorded  # None — запись не удалась: неуспех (B30) не доказан, исход остаётся неизвестным

    async def _settle_error(self, ad: _Admitted, status: int | None = None, body: bytes | None = None) -> None:
        draft = self._usage(ad, outcome="error", sent="yes")
        evidence = await self._evidence_id(ad, status=status, reason="provider_error", body=body, sent=True)
        if evidence is None:
            await self._settle_unknown(ad, "evidence_unavailable", cancelled=False)
            return
        await self._in_txn(
            lambda s: paid_calls.settle_error(
                s, ad.attempt_id, evidence_id=evidence, usage=draft, event_key=f"final:{ad.attempt_id}"
            )
        )

    async def _abandon_unsent(self, ad: _Admitted, reason: str = "refused_before_send") -> bool:
        """Отказ ДО отправки: резерв освобождается, только если неотправка допустима состоянием (иначе остаётся)."""
        draft = self._usage(ad, outcome="error", sent="no")
        try:
            evidence = await self._evidence_id(ad, status=None, reason=reason, body=None, sent=False)
            if evidence is None:
                return False  # неотправка не доказана: резерв остаётся на месте
            await self._in_txn(
                lambda s: paid_calls.abandon_unsent(
                    s, ad.attempt_id, evidence_id=evidence, usage=draft, event_key=f"final:{ad.attempt_id}"
                )
            )
        except Exception:  # noqa: BLE001 — любой сбой освобождения оставляет резерв на месте
            return False
        return True

    def _detach(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(work)
        self.registry.track(task)
        task.add_done_callback(_log_failure)
        return task

    def _settle_detached(
        self, ad: _Admitted, call: ActiveCall, work: Coroutine[Any, Any, None]
    ) -> asyncio.Task[None]:
        """Расчёт отдельной задачей; вызов остаётся в реестре, пока расчёт не завершён (иначе он «в полёте»)."""
        ad.settling = True

        async def run() -> None:
            try:
                await work
            except BaseException:
                self.registry.mark_unsettled(call)
                raise
            finally:
                self.registry.discard(call)

        return self._detach(run())

    async def _settle(self, ad: _Admitted, call: ActiveCall, work: Coroutine[Any, Any, None]) -> None:
        await asyncio.shield(self._settle_detached(ad, call, work))

    async def _fail_unknown(
        self,
        ad: _Admitted,
        call: ActiveCall,
        reason: str,
        *,
        code: ErrorCode = ErrorCode.dependency_unavailable,
        message: str = _UNAVAILABLE,
        cancelled: bool = False,
    ) -> NoReturn:
        await self._settle(ad, call, self._settle_unknown(ad, reason, cancelled=cancelled))
        raise SwarmError(code, message, operation_id=str(ad.operation_id))

    async def _read_secret(self, session: AsyncSession, ad: _Admitted) -> Secret:
        """Секрет источника — в той же транзакции, что и dispatch: аудит чтения и разрешение отправки неразделимы.

        Любой отказ домена ключей (устаревшая ревизия, выключенный или мёртвый ключ) агенту выглядит как недоступный
        источник: причины, касающиеся ключей, наружу не выходят; следующий вызов выберет маршрут заново.
        """
        pin = ad.source.credential
        if pin is None or self._keys is None:
            raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=str(ad.operation_id))
        context = credentials.CredentialReadContext(
            actor_id="gateway",
            caller_kind="gateway",
            source_id=ad.source.source_id,
            endpoint_policy_id=pin.endpoint_policy_id,
            credential_revision=pin.credential_revision,
            secret_version=pin.secret_version,
            source_revision=ad.source.revision,
            run_id=ad.auth.run_id,
            run_epoch=ad.auth.run_epoch,
            operation_id=ad.operation_id,
            owner_controlled=ad.purpose is not CredentialPurpose.task,
            selected_owner_request=ad.purpose is not CredentialPurpose.task,
            live_environment=ad.purpose is not CredentialPurpose.task,
        )
        try:
            value = await credentials.read_secret_for_dispatch(
                session, pin.credential_id, ad.purpose, context, keys=self._keys
            )
        except SwarmError as exc:
            raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=str(ad.operation_id)) from exc
        try:
            return Secret(value.reveal_bytes().decode("utf-8"))
        finally:
            value.clear()

    # ---- основной путь ------------------------------------------------------------------------------

    async def chat(
        self,
        *,
        auth: AuthContext,
        run_token: str,
        raw_body: bytes,
        idempotency_key: uuid.UUID,
        correlation_id: str,
    ) -> ChatResult:
        """Один логический вызов. Бесплатный источник ответил ошибкой (429, 5xx, отказ ключа) — пробуем следующий бесплатный в той же
        операции, не больше `max_attempts` попыток; платный вызов и ошибка самого запроса (400/404/413/422) не повторяются,
        после первого байта ответа клиенту переходов нет (ответ уже идёт).

        Квота (`quota_exhausted`) и авторизация (`auth_invalid`) исключают из перехода **весь провайдер**:
        квота привязана к ключу/аккаунту и не ретраится до reset, а крутить ключи внутри того же
        провайдера бессмысленно. Переход возможен только на другой провайдер."""
        request = chat.parse_chat_request(raw_body)
        tried: set[str] = set()
        failure: SwarmError | None = None
        retry_of: uuid.UUID | None = None
        attempts = 0
        while True:
            try:
                source, spec = await self._route(request.model, auth, frozenset(tried), free_only=bool(tried))
            except SwarmError:
                if failure is not None:
                    raise failure from None  # источники кончились: последняя ошибка источника, а не «нет модели»
                raise
            attempts += 1
            try:
                return await self._attempt(
                    source, spec, request, auth=auth, run_token=run_token, idempotency_key=idempotency_key,
                    correlation_id=correlation_id, retry_of=retry_of,
                )
            except _UpstreamRejected as exc:
                if spec.requires_reservation or not _fallback_worthy(exc.status) or attempts >= self._max_attempts:
                    raise
                tried.add(source.source_id)
                if _provider_blocked(exc):
                    key = _provider_key(source)
                    for candidate in await self._sources.candidates(request.model):
                        if _provider_key(candidate) == key:
                            tried.add(candidate.source_id)
                failure, retry_of = exc, uuid.UUID(str(exc.operation_id))
                log.info("шлюз: источник %s ответил %d, пробуем следующий бесплатный", source.source_id, exc.status)

    async def _attempt(
        self,
        source: SourceConfig,
        spec: ModelSpec,
        request: chat.ChatRequest,
        *,
        auth: AuthContext,
        run_token: str | None,
        idempotency_key: uuid.UUID,
        correlation_id: str,
        retry_of: uuid.UUID | None,
        purpose: CredentialPurpose = CredentialPurpose.task,
        workflow_scope: str | None = None,
    ) -> ChatResult:
        max_output = request.requested_max_output or spec.default_max_output
        if max_output > spec.max_output_cap:
            raise SwarmError(
                ErrorCode.unsupported_feature,
                field_errors=[FieldError(field="max_tokens", code="above_source_cap")],
            )
        payload = chat.upstream_payload(request, upstream_model=spec.upstream_model, max_output=max_output)
        body = chat.encode(payload)
        reserve = spec.requires_reservation
        bound = pricing.upper_bound_usd(spec, input_bytes=len(body), max_output_tokens=max_output) if reserve else None
        price_known = (bound is not None) if reserve else True
        arguments_hash = chat.request_hash(
            payload, adapter=ADAPTER, source_id=str(source.source_id), source_revision=source.revision,
            alias=spec.alias,
        )

        async def gate(session: AsyncSession) -> None:
            if run_token is not None:
                await leases.authenticate_run(session, run_id=auth.run_id, run_token=run_token, require_network_ready=True)
            else:  # вызов по просьбе владельца (сверка): права — у владельца, но готовность сети (C14) обязательна и тут
                await readiness.require_ready(session)

        async def admit(session: AsyncSession) -> paid_calls.Admission:
            await gate(session)
            if retry_of is not None:  # следующая попытка той же операции: свой допуск и резерв
                revision = await session.scalar(select(ExternalOperation.revision).where(ExternalOperation.operation_id == retry_of))
                return await paid_calls.admit_retry(
                    session, retry_of, expected_revision=int(revision or 0), upper_bound_usd=bound,
                    source_revision=source.revision, price_revision=source.price_revision,
                    paid=reserve, price_known=price_known, free_confirmed=not reserve,
                )
            return await paid_calls.admit(
                session,
                kind=OperationKind.llm,
                logical_action_key=f"llm:{idempotency_key}",
                arguments_hash=arguments_hash,
                upper_bound_usd=bound,
                source_revision=source.revision,
                price_revision=source.price_revision,
                task_id=auth.task_id,
                workflow_scope=workflow_scope,
                origin_run_id=auth.run_id,
                safety=OperationSafety.read_only,
                paid=reserve,
                price_known=price_known,
                free_confirmed=not reserve,
            )

        adm = await self._in_txn(admit)
        if not adm.created and adm.attempt.state == "final" and adm.operation.state == OperationState.unknown.value and not reserve:
            # бесплатный вызов с неизвестным исходом (таймаут чтения) — чтение: повтор с тем же ключом безопасен (→ п. B30) и ничего
            # не стоит; без этого CLI-кодер (ключ — от хеша тела) падал на «исход неизвестен» после первого же таймаута
            retry_of = adm.operation.operation_id
            adm = await self._in_txn(admit)
        ad = _Admitted(adm, source, spec, auth)
        ad.purpose = purpose
        ad.user_request_count = request.user_request_count
        if not adm.created and adm.attempt.state != "prepared":
            # тот же логический вызов уже отправлен: платный запрос не повторяется
            code = (
                ErrorCode.operation_unknown
                if adm.operation.state in (OperationState.dispatched.value, OperationState.unknown.value)
                else ErrorCode.state_conflict
            )
            raise SwarmError(code, operation_id=str(ad.operation_id))

        # В реестр ДО dispatch: после commit паузы системы dispatch уже не пройдёт, а всё, что прошло раньше,
        # СТОП видит и закрывает.
        call = ActiveCall(ad.operation_id, ad.attempt_id)
        self.registry.add(call)

        async def dispatch(session: AsyncSession) -> None:
            await gate(session)
            if source.credential is not None:
                ad.secret = await self._read_secret(session, ad)
            await paid_calls.dispatch(
                session,
                ad.attempt_id,
                expected_revision=adm.operation.revision,
                paid=reserve,
                price_known=price_known,
                free_confirmed=not reserve,
            )

        try:
            ad.pin = await self._pin(ad.source)  # отказ границы — до dispatch, пока неотправка ещё доказуема
            await self._in_txn(dispatch)
        except BaseException as exc:
            # сеть не вызывалась; резерв освобождается, если состояние это допускает. Отказ SwarmError — транзакция
            # откатилась и ничего не изменила (попытку мог забрать конкурент с тем же ключом); иной сбой — исход
            # коммита неясен, и неосвобождённый резерв остаётся «в полёте» до сверки
            reason = exc.code.value if isinstance(exc, SwarmError) else type(exc).__name__  # только класс причины, без значений
            released = await asyncio.shield(self._detach(self._abandon_unsent(ad, reason)))
            if not released and not isinstance(exc, SwarmError):
                self.registry.mark_unsettled(call)
            self.registry.discard(call)
            if isinstance(exc, GuardViolation):  # причина границы наружу не выходит
                log.warning("шлюз: источник %s отклонён границей сети", ad.source.source_id)
                raise SwarmError(
                    ErrorCode.dependency_unavailable, _UNAVAILABLE, operation_id=str(ad.operation_id)
                ) from None
            raise

        try:
            return await self._send(ad, call, body, request.stream, ad.headers(correlation_id))
        except BaseException as exc:
            if not ad.settling:  # отмена запроса или сбой шлюза после dispatch: исход неизвестен
                self._settle_detached(
                    ad, call,
                    self._settle_unknown(
                        ad, f"сбой шлюза: {type(exc).__name__}", cancelled=isinstance(exc, asyncio.CancelledError)
                    ),
                )
            raise

    async def verify_call(
        self, source: SourceConfig, spec: ModelSpec, *, messages: list[dict[str, str]], max_tokens: int, owner_id: uuid.UUID, logical_key: str
    ) -> bytes:
        """Один вызов проверки по просьбе владельца: **закреплённый** источник, без маршрутизации и без fallback, с обычным допуском
        бюджета и учётом расхода. Ключ читается с назначением `verify` (только выбранные ключи владельца, зона owner). Тело ответа
        источника возвращается вызывающему как есть; решения по маршрутам из него не принимаются."""
        raw = json.dumps({"model": spec.alias, "messages": messages, "max_tokens": max_tokens, "stream": False}).encode()
        request = chat.parse_chat_request(raw)
        auth = AuthContext(
            principal_id=owner_id, principal_kind=PrincipalKind.owner, owner_id=owner_id, capability_refs=("llm.free", "llm.paid")
        )
        result = await self._attempt(
            source, spec, request, auth=auth, run_token=None, idempotency_key=uuid.uuid5(owner_id, logical_key),
            correlation_id=f"verify-{uuid.uuid4().hex[:12]}", retry_of=None, purpose=CredentialPurpose.verify,
            workflow_scope="verify",  # у операций сверки нет задачи: область — «сверка»
        )
        if not isinstance(result, JsonResult):
            raise SwarmError(ErrorCode.dependency_unavailable, _UNAVAILABLE)
        return result.body

    @staticmethod
    def _chat_url(source: SourceConfig) -> str:
        return source.base_url.rstrip("/") + "/chat/completions"

    async def check_liveness(self, source_id: uuid.UUID, *, actor_id: str) -> dict[str, str]:
        """Техническая проверка источника по просьбе владельца (C18, purpose=credential_check): `GET {base_url}/models` с ключом.
        Это живость адаптера, а не сверка модели; не поддерживает `/models` — остаётся `unverified`, а не «healthy». Нужны включённые
        владельцем ключ и источник и готовая сеть (C14). Ключ читается в транзакции с аудитом и дальше живёт только в памяти запроса."""
        async with transaction(self._sessionmaker) as session:
            if (await load_singleton(session, SystemControl)).paused:
                raise SwarmError(ErrorCode.system_paused)
            await readiness.require_ready(session)
            source = await session.get(SourceRow, source_id)
            credential = None if source is None else await session.get(CredentialRow, source.credential_id)
            if source is None or credential is None:
                raise SwarmError(ErrorCode.not_found)
            if not (source.manual_enabled and credential.manual_enabled) or self._keys is None:
                raise SwarmError(ErrorCode.forbidden, "Сначала включите ключ и источник.")
            context = credentials.CredentialReadContext(
                actor_id=actor_id, caller_kind="gateway", source_id=source.source_id, endpoint_policy_id=source.endpoint_policy_id,
                credential_revision=credential.revision, secret_version=credential.secret_version, source_revision=source.revision,
                owner_controlled=True, selected_owner_request=True, live_environment=True,
            )
            value = await credentials.read_secret_for_dispatch(
                session, credential.credential_id, CredentialPurpose.credential_check, context, keys=self._keys
            )
            try:
                api_key = value.reveal_bytes().decode("utf-8")
            finally:
                value.clear()
            base_url, credential_id = source.base_url, credential.credential_id
        call = ActiveCall(uuid.uuid4(), uuid.uuid4())  # проба видна СТОПу: он закроет её и дождётся, а не подтвердит «остановлено» раньше
        self.registry.add(call)
        try:
            availability = await self._probe_models(base_url, api_key, call)
        finally:
            self.registry.discard(call)
        async with transaction(self._sessionmaker) as session:
            checked = await credentials.record_check_result(
                session, credential_id, availability, actor_id=actor_id, method="liveness", source_id=source_id,
                owner_controlled=True, selected_owner_request=True, live_environment=True,
            )
            fresh = await session.get(SourceRow, source_id, populate_existing=True)
            assert fresh is not None
            updated = await sources.update_source_health(session, source_id, availability, expected_revision=fresh.revision, actor_id=actor_id)
        return {"availability": availability, "credential_health": checked.technical_health.value, "source_health": updated.technical_health.value}

    async def _probe_models(self, base_url: str, api_key: str, call: ActiveCall) -> str:
        """Статус `/models` → доступность для `record_check_result`. Тело ответа не читается и не сохраняется."""
        url = base_url.rstrip("/") + "/models"
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json", "Accept-Encoding": "identity"}
        response: httpx.Response | None = None
        try:
            extensions: dict[str, str] = {}
            if self._resolver is not None and not net.allowed_bridge_url(base_url):
                try:
                    async with asyncio.timeout(self._timeout.connect):
                        pin = await pin_url(url, self._resolver)
                except TimeoutError:
                    raise net.deny("DNS не ответил вовремя") from None
                url, headers["Host"], extensions = pin.url, pin.host_header, dict(pin.extensions)
            request = self._http().build_request("GET", url, headers=headers, extensions=extensions)
            response = await _race(call, self._http().send(request, stream=True))
            status = response.status_code
        except _Stopped:
            raise SwarmError(ErrorCode.system_paused) from None
        except GuardViolation:
            raise SwarmError(ErrorCode.forbidden, "Адрес источника не разрешён.") from None
        except (httpx.TransportError, TimeoutError):
            return "transient"
        finally:
            if response is not None:
                await _close(response)
        if 200 <= status < 300:
            return "healthy"
        if status == 401:
            return "dead"
        if status in (404, 405, 501):
            return "unsupported"  # у провайдера нет безопасной проверки: не объявляем рабочим
        return "transient"

    async def _pin(self, source: SourceConfig) -> PinnedRequest | None:
        """Проверка источника по DNS до dispatch; соединение потом идёт ровно на этот адрес."""
        if self._resolver is None or net.allowed_bridge_url(source.base_url):
            return None
        try:
            async with asyncio.timeout(self._timeout.connect):
                return await pin_url(self._chat_url(source), self._resolver)
        except TimeoutError:
            raise net.deny("DNS не ответил вовремя") from None

    async def _send(
        self, ad: _Admitted, call: ActiveCall, body: bytes, stream: bool, headers: dict[str, str]
    ) -> ChatResult:
        url = self._chat_url(ad.source)
        upstream_headers = {
            "Authorization": f"Bearer {ad.api_key()}",  # ключ источника; токен агента не уходит
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "Accept-Encoding": "identity",
        }
        response: httpx.Response | None = None
        try:
            extensions: dict[str, str] = {}
            if ad.pin is not None:
                url, upstream_headers["Host"], extensions = ad.pin.url, ad.pin.host_header, dict(ad.pin.extensions)
            http_request = self._http().build_request(
                "POST", url, headers=upstream_headers, content=body, extensions=extensions
            )
            response = await _race(call, self._http().send(http_request, stream=True))
            result = await self._after_headers(ad, call, response, stream, headers)
            if isinstance(result, StreamResult):
                response = None  # дальше ответом владеет насос
            return result
        except _Stopped:
            await self._fail_unknown(
                ad, call, f"остановка: {call.reason}", cancelled=True,
                code=ErrorCode.system_paused if call.reason == "stop" else ErrorCode.dependency_unavailable,
                message="Вызов остановлен." if call.reason == "stop" else _UNAVAILABLE,
            )
        except _TooLarge:
            await self._fail_unknown(
                ad, call, "ответ источника превысил предел",
                code=ErrorCode.payload_too_large, message="Ответ источника слишком большой.",
            )
        except (httpx.TransportError, TimeoutError) as exc:
            await self._report_call(ad, "transient")
            await self._fail_unknown(ad, call, f"сбой связи: {type(exc).__name__}")
        finally:
            if response is not None:
                await _close(response)

    async def _after_headers(
        self, ad: _Admitted, call: ActiveCall, response: httpx.Response, stream: bool, headers: dict[str, str]
    ) -> ChatResult:
        if not response.is_success:
            # статус уже известен: ошибка чтения тела ошибки (размер, обрыв, СТОП) исход не меняет
            error_body: bytes | None = None
            with contextlib.suppress(_Stopped, _TooLarge, httpx.TransportError, TimeoutError):
                error_body = await _race(call, self._drain(response, _ERROR_BODY_LIMIT))
            await self._settle(ad, call, self._settle_error(ad, response.status_code, error_body))
            outcome, retry_after_ms = _status_outcome(response.status_code, response.headers, error_body)
            await self._report_call(ad, outcome, retry_after_ms)
            raise _upstream_error(response.status_code, response.headers, ad.operation_id, error_body)
        if stream:
            return await self._begin_stream(ad, call, response, headers)

        raw = await _race(call, self._drain(response, self._max_response))
        try:
            report = chat.parse_usage(raw)
        except ValueError:
            await self._fail_unknown(ad, call, "ответ источника не является JSON-объектом")
        await self._settle(ad, call, self._settle_success(ad, report))
        await self._report_call(ad, "success")
        out = dict(headers)
        out["Content-Type"] = "application/json"
        return JsonResult(raw, out)

    async def _drain(self, response: httpx.Response, limit: int) -> bytes:
        out = bytearray()
        try:
            async for chunk in response.aiter_bytes():
                out += chunk
                if len(out) > limit:
                    raise _TooLarge
        finally:
            await _close(response)
        return bytes(out)

    async def _begin_stream(
        self, ad: _Admitted, call: ActiveCall, response: httpx.Response, headers: dict[str, str]
    ) -> StreamResult:
        if not response.headers.get("content-type", "").lower().startswith("text/event-stream"):
            await self._fail_unknown(ad, call, "источник ответил не потоком SSE")
        chunks = response.aiter_bytes()
        first = await _race(call, _next(chunks))
        if first is None:
            await self._fail_unknown(ad, call, "источник закрыл поток без данных")
        queue: asyncio.Queue[bytes | _Closed] = asyncio.Queue(maxsize=self._queue_chunks)
        self._detach(self._pump(ad, call, response, chunks, first, queue))
        out = dict(headers)
        out.update({"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        return StreamResult(_consume(queue, call), out, lambda: call.close("client_closed"))

    async def _pump(
        self,
        ad: _Admitted,
        call: ActiveCall,
        response: httpx.Response,
        chunks: AsyncIterator[bytes],
        first: bytes,
        queue: asyncio.Queue[bytes | _Closed],
    ) -> None:
        """Читает источник независимо от читателя и сама рассчитывает вызов: успех — только если дочитано до [DONE]."""
        scanner = chat.SseUsageScanner()
        total = 0
        failure = "поток завершён без [DONE]"
        cancelled = False
        source_failed = False  # обрыв со стороны источника (а не клиента или СТОП): считается сбоем для breaker
        try:
            piece: bytes | None = first
            while piece is not None:
                total += len(piece)
                if total > self._max_response * 8:
                    failure = "поток превысил предел"
                    break
                scanner.feed(piece)
                try:
                    async with asyncio.timeout(self._stall_timeout):
                        await _race(call, queue.put(piece))
                except TimeoutError:
                    failure, cancelled = "клиент не читает поток", True
                    break
                if scanner.done:  # [DONE] — конец ответа: удерживаемое открытым соединение и лишние байты после него не ждём и не отдаём
                    break
                piece = await _race(call, _next(chunks))
        except _Stopped:
            failure, cancelled = f"поток закрыт: {call.reason or 'остановка'}", True
        except (httpx.TransportError, TimeoutError) as exc:
            failure, source_failed = f"обрыв потока источника: {type(exc).__name__}", True
        except BaseException as exc:
            failure = f"сбой потока: {type(exc).__name__}"
            raise
        finally:
            await _close(response)
            try:
                if scanner.done:  # источник сам закончил и прислал usage: исход известен, что бы ни делал клиент
                    await self._settle(ad, call, self._settle_success(ad, scanner.report))
                    await self._report_call(ad, "success")
                else:
                    await self._settle(ad, call, self._settle_unknown(ad, failure, cancelled=cancelled))
                    if source_failed:
                        await self._report_call(ad, "transient")
            finally:
                await self._finish_stream(queue, call, ad, ok=scanner.done)

    async def _finish_stream(
        self, queue: asyncio.Queue[bytes | _Closed], call: ActiveCall, ad: _Admitted, *, ok: bool
    ) -> None:
        """Сообщает читателю конец потока; оборванный или остановленный поток — сбой, а не тихий конец."""
        if ok and call.reason is None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                async with asyncio.timeout(self._stall_timeout):
                    await queue.put(_Closed())
            return
        stopped = call.reason == "stop"
        closing = _Closed(
            SwarmError(
                ErrorCode.system_paused if stopped else ErrorCode.dependency_unavailable,
                "Вызов остановлен." if stopped else _UNAVAILABLE,
                operation_id=str(ad.operation_id),
            )
        )
        while True:  # читатель ушёл или поток сорван: ради места под сигнал конца можно отбросить самые старые куски
            try:
                queue.put_nowait(closing)
                return
            except asyncio.QueueFull:
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()


def _sse_error_event(error: SwarmError) -> bytes:
    """Протокольное завершение оборванного потока: событие ошибки без [DONE] — полным ответ принять нельзя."""
    body = {
        "error": {
            "message": error.message,
            "type": "swarmdeck_error",
            "code": error.code.value,
            "operation_id": error.operation_id,
        }
    }
    return b"data: " + json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n\n"


async def _consume(queue: asyncio.Queue[bytes | _Closed], call: ActiveCall) -> AsyncGenerator[bytes, None]:
    try:
        while True:
            item = await queue.get()
            if isinstance(item, _Closed):
                if item.error is not None:
                    yield _sse_error_event(item.error)
                return
            yield item
    finally:
        call.close("client_closed")  # читатель ушёл (или дочитал): насос больше не ждёт его


def _log_failure(task: asyncio.Task[Any]) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        log.error("фоновая задача шлюза завершилась ошибкой: %s", type(exc).__name__)
