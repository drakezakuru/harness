"""Синтетический источник моделей и помощники сборки шлюза для тестов: без сети и без реальных ключей."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.api.auth import AuthContext
from swarmdeck.core.db import transaction
from swarmdeck.core.models.budget import BudgetReservation
from swarmdeck.core.models.core import ExternalOperation, OperationAttempt
from swarmdeck.core.models.usage import UsageEventRow
from swarmdeck.gateway.models import ModelSpec, Secret, SourceConfig
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.testing.runs import RunHandle

SOURCE_KEY = "synthetic-source-key-not-a-real-secret"
SOURCE_ID = uuid.UUID(int=0x50)
SOURCE_URL = "https://models.invalid/v1"


def paid_spec(alias: str = "paid-m", **kw: Any) -> ModelSpec:
    values: dict[str, Any] = {
        "alias": alias,
        "upstream_model": f"up-{alias}",
        "max_output_cap": 4096,
        "default_max_output": 256,
        "input_usd_per_mtok": Decimal("2"),
        "output_usd_per_mtok": Decimal("10"),
    }
    values.update(kw)
    return ModelSpec(**values)


def free_spec(alias: str = "free-m", **kw: Any) -> ModelSpec:
    values: dict[str, Any] = {
        "alias": alias,
        "upstream_model": f"up-{alias}",
        "max_output_cap": 4096,
        "default_max_output": 256,
        "input_usd_per_mtok": Decimal(0),
        "output_usd_per_mtok": Decimal(0),
        "paid": False,
        "free_confirmed": True,
    }
    values.update(kw)
    return ModelSpec(**values)


def source_of(
    *specs: ModelSpec, name: str = "synthetic-provider", source_id: uuid.UUID = SOURCE_ID, base_url: str = SOURCE_URL
) -> SourceConfig:
    return SourceConfig(
        source_id=source_id,
        revision=3,
        price_revision=5,
        name=name,
        base_url=base_url,
        api_key=Secret(SOURCE_KEY),
        models={spec.alias: spec for spec in specs},
    )


def auth_of(run: RunHandle, *capabilities: str) -> AuthContext:
    run_id = uuid.UUID(run.run_id)
    return AuthContext(
        principal_id=run_id,
        principal_kind=PrincipalKind.run,
        task_id=uuid.UUID(run.task_id),
        run_id=run_id,
        capability_refs=capabilities,
    )


def chat_body(model: str = "paid-m", content: str = "привет", **extra: Any) -> bytes:
    data = {"model": model, "messages": [{"role": "user", "content": content}], **extra}
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def completion(tokens_in: int | None = 100, tokens_out: int | None = 20, *, model: str = "up-paid-m") -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": "cmpl-synthetic",
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ответ"}, "finish_reason": "stop"}],
    }
    if tokens_in is not None and tokens_out is not None:
        data["usage"] = {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}
    return data


def sse_line(data: dict[str, Any] | str) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return f"data: {payload}\n\n".encode()


def sse_delta(text: str, *, model: str = "up-paid-m") -> bytes:
    return sse_line({"model": model, "choices": [{"index": 0, "delta": {"content": text}}]})


def sse_usage(tokens_in: int, tokens_out: int, *, model: str = "up-paid-m") -> bytes:
    return sse_line({"model": model, "choices": [], "usage": {"prompt_tokens": tokens_in, "completion_tokens": tokens_out}})


DONE = sse_line("[DONE]")
SSE_HEADERS = {"content-type": "text/event-stream"}


Handler = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


@dataclass
class Upstream:
    """Программируемый источник: запоминает запросы и отвечает по сценарию (обычно — заменяя `handler`)."""

    handler: Handler = field(default=lambda request: httpx.Response(200, json=completion()))
    requests: list[httpx.Request] = field(default_factory=list)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self.handler(request)
        return await result if inspect.isawaitable(result) else result

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    @property
    def sent(self) -> int:
        return len(self.requests)

    def last_json(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)


async def snapshot(sessionmaker: async_sessionmaker[AsyncSession]) -> dict[str, Any]:
    """Всё, что шлюз оставил в базе: операции, попытки, резервы и события учёта (читается владельцем БД)."""
    async with transaction(sessionmaker) as session:
        return {
            "operations": list(await session.scalars(select(ExternalOperation).order_by(ExternalOperation.prepared_at))),
            "attempts": list(await session.scalars(select(OperationAttempt).order_by(OperationAttempt.started_at))),
            "reservations": list(await session.scalars(select(BudgetReservation).order_by(BudgetReservation.created_at))),
            "events": list(await session.scalars(select(UsageEventRow).order_by(UsageEventRow.observed_at))),
        }


class RawSseServer:
    """Минимальный HTTP/1.1-сервер на настоящем сокете: отдаёт заголовки SSE и первый кусок, затем ждёт, пока
    клиент закроет соединение. Нужен, чтобы проверить, что закрытие потока реально рвёт связь с источником."""

    def __init__(self, *, first: bytes = b"") -> None:
        self.first = first or sse_delta("первый")
        self.requests = 0
        self.first_sent = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.port = 0
        self._server: asyncio.AbstractServer | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    async def __aenter__(self) -> RawSseServer:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            match = re.search(rb"content-length:\s*(\d+)", head, re.IGNORECASE)
            await reader.readexactly(int(match.group(1)) if match else 0)
            self.requests += 1
            writer.write(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n")
            writer.write(b"%x\r\n" % len(self.first) + self.first + b"\r\n")
            await writer.drain()
            self.first_sent.set()
            if await reader.read(1) == b"":
                self.disconnected.set()
        except (asyncio.IncompleteReadError, ConnectionError):
            self.disconnected.set()
        finally:
            writer.close()
