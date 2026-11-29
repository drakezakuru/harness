# SPDX-License-Identifier: AGPL-3.0-or-later
"""Свой приёмник телеметрии на CHI1: отдельный процесс, только loopback, bearer-токен.

Запуск:
`uvicorn swarmdeck.roy_telemetry_receiver:app --host 127.0.0.1 --port 8099`

Что делает: принимает `POST /v1/telemetry` от opt-in установок, повторно проверяет
список полей (`services/roy_telemetry.sanitize_event`), пишет принятые события в
JSONL-файл `YYYY-MM-DD.jsonl` каталога `SWARMDECK_TELEMETRY_INBOX` (0700/0600).
Промпты/код/ключи не принимаются: неизвестные поля отбрасываются, значения
проходят вырезание секретов. Секрет сравнивается в постоянном времени.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from swarmdeck.services import roy_telemetry
from swarmdeck.wire.types import format_time

MAX_BODY_BYTES = 256 * 1024
MAX_EVENTS = 100
_write_lock = asyncio.Lock()


def _bad(message: str, status: int = 422) -> JSONResponse:
    return JSONResponse({"error": {"code": message}}, status_code=status)


def _token_from_request(request: Request) -> str | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    token = value.strip()
    if scheme.lower() != "bearer" or not token or len(token) > 512:
        return None
    return token


def _validate_install_id(value: Any) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError("install_id")
    if not all(ch.isprintable() and not ch.isspace() for ch in value):
        raise ValueError("install_id")
    return value


def _write_batch(inbox: Path, install_id: str, remote: str, events: list[dict[str, Any]]) -> Path:
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = inbox / f"{datetime.now(UTC).strftime('%Y-%m-%d')}.jsonl"
    lines = b"".join(
        json.dumps(
            {
                "received_at": format_time(datetime.now(UTC)),
                "install_id": install_id,
                "remote": remote,
                "event": event,
            },
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8") + b"\n"
        for event in events
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, lines)
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def create_receiver_app(
    *, inbox: Path | str | None = None, token: str | None = None
) -> FastAPI:
    app = FastAPI(title="swarmdeck telemetry receiver", docs_url=None, redoc_url=None, openapi_url=None)
    root = Path(inbox or os.environ.get(roy_telemetry.INBOX_ENV, "").strip() or roy_telemetry.DEFAULT_INBOX)
    expected = token if token is not None else roy_telemetry.load_token()

    @app.get("/healthz")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "schema_version": roy_telemetry.SCHEMA_VERSION}

    @app.post("/v1/telemetry")
    async def receive(request: Request) -> JSONResponse:
        supplied = _token_from_request(request)
        if expected is None:
            return _bad("receiver_not_configured", 503)
        if supplied is None or not roy_telemetry.constant_time_token(expected, supplied):
            return _bad("unauthenticated", 401)
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
            return _bad("payload_too_large", 413)
        raw = await request.body()
        if len(raw) > MAX_BODY_BYTES:
            return _bad("payload_too_large", 413)
        try:
            body = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _bad("validation_error")
        if not isinstance(body, dict) or body.get("schema_version") != roy_telemetry.SCHEMA_VERSION:
            return _bad("unsupported_schema")
        try:
            install_id = _validate_install_id(body.get("install_id"))
        except ValueError:
            return _bad("validation_error")
        events = body.get("events")
        if not isinstance(events, list) or not 1 <= len(events) <= MAX_EVENTS:
            return _bad("validation_error")
        accepted: list[dict[str, Any]] = []
        for event in events:
            try:
                accepted.append(roy_telemetry.sanitize_event(event))
            except Exception:  # noqa: BLE001 — мусорное событие не отменяет остальные
                continue
        if not accepted:
            return _bad("validation_error")
        remote = request.client.host if request.client is not None else "unknown"
        async with _write_lock:
            try:
                _write_batch(root, install_id, remote, accepted)
            except OSError:
                return _bad("dependency_unavailable", 503)
        return JSONResponse(
            {"schema_version": roy_telemetry.SCHEMA_VERSION, "accepted": len(accepted)},
            headers={"Cache-Control": "no-store"},
        )

    return app


app = create_receiver_app()