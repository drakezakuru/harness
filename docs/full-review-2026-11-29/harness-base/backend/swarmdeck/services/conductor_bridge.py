"""Вызов модели Главного через OpenAI-совместимый мост (loopback). Ключ не нужен: мост подставляет свой.

Модель и запасные модели владелец выбирает в панели (`conductor_settings`), затем идут мосты из env.
Fallback допустим только при доказанной неотправке или явном отказе; неясный исход останавливает чат.
Этот транспорт сам не создаёт durable operation и не выполняет учёт стоимости.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import ConductorSettings
from swarmdeck.services.conductor import ChatFn
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

log = logging.getLogger("swarmdeck.conductor")

MAX_FALLBACK_MODELS = 5
Loader = Callable[[], Awaitable[tuple[str | None, list[str]]]]


def parse_fallbacks(raw: str) -> list[tuple[str, str]]:
    """`url|model,url|model` → список пар; пустые и битые записи пропускаются."""
    out = []
    for part in raw.split(","):
        url, _, model = part.strip().partition("|")
        if url.startswith("http") and model:
            out.append((url, model))
    return out


def valid_model(name: Any) -> bool:
    return isinstance(name, str) and 0 < len(name) <= 120 and all(c.isalnum() or c in "._:/@-" for c in name)


def _chat_failure(reason: str, *, unknown: bool) -> SwarmError:
    """Fixed reason codes only; no upstream body, URL, credentials or invented operation ID."""
    return SwarmError(
        ErrorCode.operation_unknown if unknown else ErrorCode.dependency_unavailable,
        retryable=not unknown,
        field_errors=[FieldError(field="chat", code=reason)],
    )


def bridge_chat(
    base_url: str, model: str, *, fallbacks: list[tuple[str, str]] | None = None, api_key: str = "bridge",
    loader: Loader | None = None, timeout: float = 120.0, max_tokens: int = 2000,
) -> ChatFn:
    async def targets() -> list[tuple[str, str]]:
        primary, extra = model, []
        if loader is not None:
            try:
                chosen, extra = await loader()
                primary = chosen or model
            except Exception:  # noqa: BLE001 — сбой БД: работаем на значениях из env
                extra = []
        names = [primary, *[m for m in extra if m != primary]]
        return [*((base_url, n) for n in names), *(fallbacks or [])]

    async def chat(messages: list[dict[str, str]]) -> str:
        reason = "no_targets"
        for url, name in await targets():
            async with httpx.AsyncClient(timeout=timeout) as client:
                try:
                    resp = await client.post(
                        url.rstrip("/") + "/chat/completions", json={"model": name, "messages": messages, "max_tokens": max_tokens},
                        headers={"Authorization": f"Bearer {api_key}"},
                    )
                except (httpx.ConnectError, httpx.PoolTimeout):
                    # No HTTP request was sent by this client. Do not generalize to
                    # ConnectTimeout (proxy chains), WriteTimeout or ReadTimeout.
                    reason = "connection_not_dispatched"
                    log.warning("conductor fallback: %s", reason)
                    continue
                except httpx.HTTPError:
                    raise _chat_failure("transport_outcome_unknown", unknown=True) from None

            # Explicit request rejection only. 408 and all 5xx (including proxy
            # timeouts) cannot prove the generation was not accepted upstream.
            if resp.status_code in {401, 403, 404, 422, 429}:
                reason = f"provider_rejected_http_{resp.status_code}"
                log.warning("conductor fallback: %s", reason)
                continue
            if not 200 <= resp.status_code < 300:
                raise _chat_failure("http_outcome_unknown", unknown=True) from None
            try:
                content = resp.json()["choices"][0]["message"]["content"]
                if not isinstance(content, str):
                    raise ValueError("expected text response")
            except (KeyError, IndexError, TypeError, ValueError):
                # A successful but malformed response may already be billed.
                raise _chat_failure("response_outcome_unknown", unknown=True) from None
            return content
        raise _chat_failure(reason, unknown=False) from None

    return chat


def settings_loader(sessionmaker: async_sessionmaker[AsyncSession]) -> Loader:
    async def load() -> tuple[str | None, list[str]]:
        async with transaction(sessionmaker) as session:
            return await get_settings(session)

    return load


async def get_settings(session: AsyncSession) -> tuple[str | None, list[str]]:
    row = await session.scalar(select(ConductorSettings).where(ConductorSettings.id == 1))
    if row is None:
        return None, []
    return row.model, [m for m in (row.fallback_models or []) if valid_model(m)]


def settings_revision(row: ConductorSettings) -> int:
    """Persisted microsecond version; integer arithmetic preserves the wire revision exactly."""
    from datetime import UTC, datetime

    delta = row.updated_at - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


async def set_settings(
    session: AsyncSession, model: str | None, fallbacks: list[str], *,
    expected_revision: str | None = None,
) -> tuple[str | None, list[str]]:
    from datetime import UTC, datetime, timedelta

    if (model is not None and not valid_model(model)) or len(fallbacks) > MAX_FALLBACK_MODELS or not all(valid_model(m) for m in fallbacks):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="model", code="invalid")])
    row = await session.scalar(
        select(ConductorSettings).where(ConductorSettings.id == 1).with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    if expected_revision is not None and expected_revision != str(settings_revision(row)):
        raise SwarmError(ErrorCode.stale_revision, current_revision=str(settings_revision(row)))
    row.model, row.fallback_models = model, list(dict.fromkeys(fallbacks))
    # Advance even on legacy/no-op writes: equal values are not proof of command execution.
    row.updated_at = max(datetime.now(UTC), row.updated_at + timedelta(microseconds=1))
    await session.flush()
    return row.model, row.fallback_models


async def list_bridge_models(base_url: str, api_key: str) -> list[str]:  # noqa: ASYNC109
    """Имена моделей, которые отдаёт мост (`GET /models`); недоступный мост → пустой список."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(base_url.rstrip("/") + "/models", headers={"Authorization": f"Bearer {api_key}"})
            resp.raise_for_status()
            return sorted({str(m["id"]) for m in resp.json().get("data", []) if isinstance(m, dict) and valid_model(m.get("id"))})
    except (httpx.HTTPError, ValueError, KeyError, AttributeError):
        return []
