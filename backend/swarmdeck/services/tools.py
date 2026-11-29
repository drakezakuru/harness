"""Инструменты агента `/tools/fetch` и `/tools/search` (Wire v0.2, C04/C17/C19): ограниченный внешний доступ только через сервер.

Каждый вызов — внешняя операция C04 (`read_only`): намерение фиксируется до отправки, повтор того же `command_id` возвращает
тот же результат без второго обращения в сеть. Права — `tools.fetch`/`tools.search` у активного run, готовность сети и СТОП
проверяются в транзакциях подготовки и отправки. Загруженное — недоверенные данные: сохраняется артефактом (C17), модель видит
усечённый текст. Сеть — только через SSRF-безопасный fetch (→ п. B38); результат поиска приходит от провайдера поиска.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from dontdo.guards.secrets import find_in_text, redact_text
from swarmdeck.api.auth import AuthContext
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation, Task
from swarmdeck.core.models.findings import EvidenceRow
from swarmdeck.gateway.safe_fetch import FetchAborted, FetchPolicy, Resolver, safe_fetch
from swarmdeck.gateway.tool_adapters import ToolInput
from swarmdeck.services import (
    findings,
    leases,
    official_domains,
    operations,
    tool_calls,
    tool_registry,
)
from swarmdeck.services.artifacts import (
    ArtifactStorage,
    get_artifact_meta,
    open_artifact,
    put_artifact,
)
from swarmdeck.services.page_text import html_to_text
from swarmdeck.wire.c10_findings import EvidenceProducer, ObservationStatus
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.enums import OperationKind, OperationSafety, OperationState, Sent
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_guard

MAX_CHARS = 100_000
MAX_SEARCH_RESULTS = 20
MAX_TOOL_RESULTS = 50  # X: до 50 постов за вызов
MAX_QUERY = 512
MAX_TOOL_OPERATIONS_PER_RUN = 100  # страховка на стороне сервера: цикл агента сам ограничен 30 шагами, а HTTP-путь внешнего runner — нет
_TEXT_TYPES = {
    "text/html": "text/html", "application/xhtml+xml": "text/html", "text/plain": "text/plain", "text/markdown": "text/markdown",
    "application/json": "application/json",
}


@dataclass(frozen=True)
class SearchItem:
    title: str
    url: str
    snippet: str


class SearchProvider(Protocol):
    async def search(self, query: str, *, language: str | None, limit: int) -> list[SearchItem]: ...


@dataclass
class ToolResult:
    operation_id: str
    artifact_ids: list[str]
    items: list[dict[str, Any]]
    limitations: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)  # реестр evidence — домен 06 (findings.record_evidence)
    replayed: bool = False

    def body(self) -> dict[str, Any]:
        return {
            "schema_version": "0.2", "status": "completed",
            "result": {
                "operation_id": self.operation_id, "artifact_ids": self.artifact_ids, "evidence_ids": self.evidence_ids,
                "items": self.items, "limitations": self.limitations,
            },
        }


_SENSITIVE_PARAM = re.compile(r"(token|secret|passw|pwd|api[-_]?key|apikey|^auth(orization)?$|^auth[-_]|signature|^sig$|session|credential|bearer|jwt)", re.IGNORECASE)


def _without_userinfo(url: str) -> str:
    """Логин, пароль и параметры-секреты (`access_token=…`, `api_key=…`) в адресе результата агенту не нужны: адрес служит только для перехода."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    changed = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc, changed = netloc.rpartition("@")[2], True
    query = parts.query
    if query:
        kept = [pair for pair in query.split("&") if not _SENSITIVE_PARAM.search(pair.partition("=")[0])]
        if len(kept) != len(query.split("&")):
            query, changed = "&".join(kept), True
    return urlunsplit(parts._replace(netloc=netloc, query=query)) if changed else url


def _hash(*parts: Any) -> str:
    return "sha256:" + hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


async def _readable(decoded: str, stored_mime: str, url: str | None) -> str:
    """Модели отдаётся видимый текст страницы, а не разметка; разбор — в потоке, чтобы большая страница не держала цикл событий."""
    if stored_mime != "text/html":
        return decoded
    return await asyncio.to_thread(html_to_text, decoded, base_url=url)


def _decode(body: bytes, content_type: str | None) -> str:
    charset = "utf-8"
    for part in (content_type or "").split(";")[1:]:
        key, _, value = part.strip().partition("=")
        if key.lower() == "charset" and value.strip():
            charset = value.strip().strip('"')
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class ToolService:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        storage: ArtifactStorage,
        producer_id: uuid.UUID,
        resolver: Resolver,
        transport=None,
        policy: FetchPolicy | None = None,
        search: SearchProvider | None = None,
        max_operations: int = MAX_TOOL_OPERATIONS_PER_RUN,
        keys: CryptoKeyRing | None = None,
        registry_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if producer_id not in storage.trusted_model_safe_producers:
            raise ValueError("producer_id должен быть доверенным производителем model_safe артефактов")
        self._sessionmaker, self._storage, self._producer = sessionmaker, storage, producer_id
        self._resolver, self._transport, self._policy, self._search = resolver, transport, policy or FetchPolicy(), search
        self._max_operations = max_operations
        self._keys, self._registry_transport = keys, registry_transport

    # ---- общий конвейер ---------------------------------------------------------------------------------------------

    async def _begin(
        self, auth: AuthContext, run_token: str, capability: str, kind: OperationKind, key: str, arguments_hash: str
    ) -> tuple[operations.Prepared, uuid.UUID]:
        async with transaction(self._sessionmaker) as session:
            run = await leases.authenticate_run(session, run_id=auth.run_id, run_token=run_token, require_network_ready=True)
            if capability not in run.capabilities:  # права — из выданного lease на сервере, а не из контекста вызывающего
                raise SwarmError(ErrorCode.forbidden)
            # счёт и запись обращения атомарны: `authenticate_run` держит блокировки дерева задачи до конца транзакции
            used = await session.scalar(
                select(func.count()).select_from(ExternalOperation).where(
                    ExternalOperation.origin_run_id == auth.run_id,
                    ExternalOperation.kind.in_((OperationKind.fetch.value, OperationKind.search.value, OperationKind.tool_call.value)),
                    ExternalOperation.logical_action_key != key,  # повтор уже выполненного вызова предел не трогает
                )
            )
            if (used or 0) >= self._max_operations:
                raise SwarmError(ErrorCode.rate_limited, "Достигнут предел обращений к сети для этого запуска.")
            prepared = await operations.prepare(
                session, kind=kind, safety=OperationSafety.read_only, logical_action_key=key, arguments_hash=arguments_hash,
                task_id=auth.task_id, origin_run_id=auth.run_id,
            )
            owner = await session.scalar(select(Task.created_by).where(Task.id == auth.task_id))
        assert owner is not None
        return prepared, owner

    async def _replay(self, prepared: operations.Prepared, *, owner: uuid.UUID, max_chars: int | None = None) -> ToolResult | None:
        """Тот же вызов уже был: готовый результат — из операции и сохранённого артефакта (текст страницы или список выдачи и
        id доказательства), чтобы потерянный ответ можно было продолжить; неясный — честный отказ, сеть не вызывается."""
        state = prepared.operation.state
        if state == OperationState.succeeded.value:
            artifact = prepared.operation.result_artifact_id
            items, evidence_ids, limitations = await self._restore(prepared.operation, owner, artifact, max_chars)
            return ToolResult(
                str(prepared.operation.operation_id), [] if artifact is None else [str(artifact)], items,
                ["повтор: результат восстановлен из сохранённого артефакта", *limitations], evidence_ids=evidence_ids, replayed=True,
            )
        if state in (OperationState.dispatched.value, OperationState.unknown.value):
            raise SwarmError(ErrorCode.operation_unknown, operation_id=str(prepared.operation.operation_id))
        if state == OperationState.failed.value:
            raise SwarmError(
                ErrorCode.dependency_unavailable, "Инструмент уже отказал для этого вызова.",
                operation_id=str(prepared.operation.operation_id),
            )
        return None

    async def _restore(
        self, operation: ExternalOperation, owner: uuid.UUID, artifact_id: uuid.UUID | None, max_chars: int | None
    ) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        """Данные повтора и признаки исходного ответа (`credentials_redacted`, `text_truncated`). Артефакт недоступен (удалён по сроку) — пустой повтор, как раньше: операция при этом остаётся успешной."""
        if artifact_id is None:
            return [], [], []
        try:
            async with transaction(self._sessionmaker) as session:
                meta = await get_artifact_meta(session, owner_id=owner, artifact_id=artifact_id)
                rows = (await session.execute(
                    select(EvidenceRow.evidence_id, EvidenceRow.url, EvidenceRow.credentials_redacted).where(
                        EvidenceRow.operation_id == operation.operation_id
                    )
                )).all()
            with open_artifact(self._storage, meta) as handle:
                data = handle.read()
        except SwarmError:
            return [], [], []
        evidence_ids = [str(row.evidence_id) for row in rows]
        if operation.kind == OperationKind.fetch.value:
            url = rows[0].url if rows else None
            page = redact_text(await _readable(data.decode("utf-8", errors="replace"), meta.mime_type, url))[0]  # и здесь: на диске мог остаться разбитый ключ
            limit = max_chars or MAX_CHARS
            limitations = [
                *(["credentials_redacted"] if any(row.credentials_redacted for row in rows) else []),
                *(["text_truncated"] if len(page) > limit else []),
            ]
            item = {"url": url, "status": None, "content_type": meta.mime_type, "text": page[:limit], "truncated": len(page) > limit}
            return [item], evidence_ids, limitations
        try:
            saved = json.loads(data)
        except ValueError:
            return [], evidence_ids, []
        items = [
            {"title": i["title"], "url": i["url"], "snippet": i["snippet"]}
            for i in (saved if isinstance(saved, list) else [])
            if isinstance(i, dict) and all(isinstance(i.get(k), str) for k in ("title", "url", "snippet"))
        ]
        return items, evidence_ids, []

    async def _dispatch(self, auth: AuthContext, run_token: str, prepared: operations.Prepared) -> None:
        async with transaction(self._sessionmaker) as session:
            await leases.authenticate_run(session, run_id=auth.run_id, run_token=run_token, require_network_ready=True)
            await operations.dispatch(session, prepared.attempt.attempt_id, expected_revision=prepared.operation.revision)

    async def _finish_ok(
        self, auth: AuthContext, owner: uuid.UUID, prepared: operations.Prepared, content: bytes, mime: str
    ) -> uuid.UUID:
        async with self._sessionmaker() as session:  # put_artifact сам открывает транзакцию метаданных
            artifact = await put_artifact(
                session, self._storage, owner_id=owner, created_by=self._producer, content=content, mime_type=mime,
                classification=ArtifactClassification.model_safe, task_id=auth.task_id,
            )
            await session.commit()
        artifact_id = uuid.UUID(artifact.artifact_id)
        async with transaction(self._sessionmaker) as session:
            await operations.finalize_success(session, prepared.attempt.attempt_id, result_artifact_id=artifact_id)
        return artifact_id

    async def _finish_failed(self, prepared: operations.Prepared) -> None:
        async with transaction(self._sessionmaker) as session:
            await operations.finalize_failure(
                session, prepared.attempt.attempt_id, evidence_id=uuid.uuid4(), sent=Sent.yes
            )

    async def _finish_unknown(self, prepared: operations.Prepared, reason: str) -> None:
        async with transaction(self._sessionmaker) as session:
            await operations.mark_unknown(session, prepared.attempt.attempt_id, reason=reason)

    # ---- fetch ------------------------------------------------------------------------------------------------------

    async def fetch(
        self, *, auth: AuthContext, run_token: str, command_id: uuid.UUID, url: str, max_chars: int
    ) -> ToolResult:
        if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= MAX_CHARS:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="max_chars", code="range")])
        try:
            net.parse_fetch_url(url, allowed_ports=self._policy.allowed_ports)  # дёшево и до записи операции
        except GuardViolation as exc:
            raise error_from_guard(exc) from None
        prepared, owner = await self._begin(
            auth, run_token, "tools.fetch", OperationKind.fetch, f"fetch:{command_id}", _hash("fetch", url, max_chars)
        )
        if (replay := await self._replay(prepared, owner=owner, max_chars=max_chars)) is not None:
            return replay
        await self._dispatch(auth, run_token, prepared)
        op_id = str(prepared.operation.operation_id)
        try:
            fetched = await safe_fetch(url, resolver=self._resolver, policy=self._policy, transport=self._transport)
        except GuardViolation as exc:
            await self._finish_failed(prepared)  # граница сети: ничего не загружено
            raise SwarmError(ErrorCode.forbidden, "Адрес не разрешён.", operation_id=op_id) from exc
        except (FetchAborted, httpx.HTTPError) as exc:  # таймаут или обрыв чужого сайта — обычный отказ чтения, а не неизвестный исход
            await self._finish_failed(prepared)
            raise SwarmError(ErrorCode.dependency_unavailable, "Источник не отдал страницу.", operation_id=op_id) from exc
        except (TimeoutError, OSError, ValueError) as exc:  # fetch — всегда GET: повтор безопасен, неизвестного исхода у чтения нет
            await self._finish_failed(prepared)
            raise SwarmError(ErrorCode.dependency_unavailable, "Загрузка не завершилась.", operation_id=op_id) from exc
        mime = (fetched.content_type or "text/plain").split(";")[0].strip().lower()
        stored_mime = _TEXT_TYPES.get(mime, "text/plain")
        decoded, secret_kinds = redact_text(_decode(fetched.body, fetched.content_type))  # ищем в сыром тексте: ключ мог лежать и в скрипте
        # ключ из страницы не сохраняется и не уходит модели: сервер режет его до артефакта и до ответа (→ п. B2, B6)
        page, visible_kinds = redact_text(await _readable(decoded, stored_mime, fetched.url))
        if visible_kinds:
            # ключ разбит разметкой (`sk-<b>…</b>`): в сыром тексте его не видно, а в читаемом он целый — хранится вырезанный читаемый
            # текст, а не разметка с разбитым ключом (даже если на странице есть и обычный ключ, который режется в сыром виде)
            stored, stored_mime = page.encode("utf-8"), "text/plain"
        else:
            stored = decoded.encode("utf-8") if secret_kinds else fetched.body
        secret_kinds = [*secret_kinds, *(kind for kind in visible_kinds if kind not in secret_kinds)]
        artifact_id = await self._finish_ok(auth, owner, prepared, stored, stored_mime)
        limitations = list(fetched.limitations)
        if secret_kinds:
            limitations.append("credentials_redacted")
        truncated = len(page) > max_chars
        if truncated:
            limitations.append("text_truncated")
        if stored_mime == "text/html" and len(page.strip()) < 400 and len(fetched.body) > 4000 and b"<script" in fetched.body.lower():
            limitations.append("js_page_suspected")  # страница собирается скриптом: по HTTP видна оболочка, а условия — в браузере
        item = {"url": fetched.url, "status": fetched.status, "content_type": fetched.content_type, "text": page[:max_chars], "truncated": truncated}
        evidence_id = await self._record_page_evidence(
            op_id, artifact_id, fetched.url, fetched.status, readable=bool(fetched.body), credentials_redacted=bool(secret_kinds)
        )
        return ToolResult(op_id, [str(artifact_id)], [item], limitations, evidence_ids=[evidence_id])

    @property
    def search_configured(self) -> bool:
        return self._search is not None

    async def _record_page_evidence(
        self, operation_id: str, artifact_id: uuid.UUID, url: str, status: int, *, readable: bool, credentials_redacted: bool = False
    ) -> str:
        """Наблюдение страницы пишет доверенный слой, а не модель. Класс источника назначает сервер по списку
        официальных доменов владельца (`official_domains`); не из списка — `unknown`, и такое доказательство карточку не подтверждает.
        «Доступно» — только если страница отдала читаемое содержимое: ответ 2xx с пустым телом (недопустимый тип, пустая страница)
        условий не подтверждает, его никто не читал."""
        async with transaction(self._sessionmaker) as session:
            evidence = await findings.record_evidence(
                session, operation_id=operation_id, artifact_id=artifact_id, producer=EvidenceProducer.fetch,
                source_kind=await official_domains.classify(session, url),
                observation_status=ObservationStatus.available if 200 <= status < 300 and readable else ObservationStatus.unavailable,
                observed_at=datetime.now(UTC), url=url[:2048], credentials_redacted=credentials_redacted,
            )
        return evidence.evidence_id

    # ---- инструменты реестра ----------------------------------------------------------------------------------------

    async def _registry_search_tool(self, auth: AuthContext) -> tool_registry.ToolDef | None:
        """Поиск владельца через реестр (Parallel), если выбран, включён и разрешён роли; иначе — SearXNG."""
        if self._keys is None:
            return None
        async with transaction(self._sessionmaker) as session:
            tool = await tool_registry.search_tool(session)
            role = await session.scalar(select(Task.role).where(Task.id == auth.task_id))
        if tool is None or role not in tool.roles:
            return None
        return tool

    async def call_tool(
        self, *, auth: AuthContext, run_token: str, command_id: uuid.UUID, tool: str, query: str, limit: int, url: str | None
    ) -> ToolResult:
        if not isinstance(query, str) or not query.strip() or len(query) > 4096:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="query", code="size_or_empty")])
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_TOOL_RESULTS:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="limit", code="range")])
        return await tool_calls.run(
            self, auth=auth, run_token=run_token, command_id=command_id, capability="tools.call", tool_name=tool, tool_id=None,
            data=ToolInput(query, limit, None, url),
        )

    # ---- search -----------------------------------------------------------------------------------------------------

    async def search(
        self, *, auth: AuthContext, run_token: str, command_id: uuid.UUID, query: str, language: str | None, limit: int
    ) -> ToolResult:
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="query", code="size_or_empty")])
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_SEARCH_RESULTS:
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="limit", code="range")])
        if language is not None and (not isinstance(language, str) or not 2 <= len(language) <= 16):
            raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="language", code="format")])
        registry = await self._registry_search_tool(auth)
        if registry is not None:
            return await tool_calls.run(
                self, auth=auth, run_token=run_token, command_id=command_id, capability="tools.search", tool_name=None,
                tool_id=registry.tool_id, data=ToolInput(query, limit, language),
            )
        if self._search is None:
            raise SwarmError(ErrorCode.dependency_unavailable)
        prepared, owner = await self._begin(
            auth, run_token, "tools.search", OperationKind.search, f"search:{command_id}", _hash("search", query, language, limit)
        )
        if (replay := await self._replay(prepared, owner=owner)) is not None:
            return replay
        await self._dispatch(auth, run_token, prepared)
        op_id = str(prepared.operation.operation_id)
        try:
            found = await self._search.search(query, language=language, limit=limit)
        except Exception:  # noqa: BLE001 — провайдер поиска недоверенный: исход неясен, детали наружу не идут
            await self._finish_failed(prepared)  # поиск — чтение: повтор безопасен, «неизвестного исхода» у него нет
            raise SwarmError(ErrorCode.dependency_unavailable, "Поиск не завершился.", operation_id=op_id) from None
        items = [
            {"title": redact_text(i.title[:300])[0], "url": _without_userinfo(i.url)[:2048], "snippet": redact_text(i.snippet[:1000])[0]}
            for i in found[:limit]
            if not find_in_text(i.url)  # адрес, в котором лежит ключ, модели не передаётся
        ]
        for item in items:  # результаты — ссылки для fetch; недопустимые адреса не передаются агенту
            try:
                net.parse_fetch_url(item["url"], allowed_ports=self._policy.allowed_ports)
            except GuardViolation:
                item["url"] = ""
        items = [i for i in items if i["url"]]
        artifact_id = await self._finish_ok(
            auth, owner, prepared, json.dumps(items, ensure_ascii=False).encode("utf-8"), "application/json"
        )
        return ToolResult(op_id, [str(artifact_id)], items, [] if found else ["no_results"])


__all__ = ["SearchItem", "SearchProvider", "ToolResult", "ToolService"]
