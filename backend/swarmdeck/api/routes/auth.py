"""Вход владельца: пароль и Telegram Login Widget, сессия, выход, «выйти везде»."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from swarmdeck.api.commanding import read_body
from swarmdeck.api.owner_login import (
    COOKIE_NAME,
    CSRF_HEADER,
    client_key,
    same_origin,
    session_token,
)
from swarmdeck.services.owner_sessions import IssuedSession, OwnerSessions, SessionInfo
from swarmdeck.services.telegram_login import telegram_fingerprint, verify_login
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

router = APIRouter()
TELEGRAM_BODY_BYTES = 4096


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: str = Field(max_length=256)
    remember: bool = False


class TelegramBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: dict[str, str]
    remember: bool = False

    @field_validator("data")
    @classmethod
    def _small(cls, data: dict[str, str]) -> dict[str, str]:
        """Виджет Telegram присылает десяток коротких полей; больше — не он."""
        if len(data) > 16 or any(len(k) > 32 or len(v) > 512 for k, v in data.items()):
            raise ValueError("size")
        return data


class SessionEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    owner_id: str
    csrf_token: str
    expires_at: str


def _sessions(request: Request) -> OwnerSessions:
    sessions = request.app.state.owner_sessions
    if sessions is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    return sessions


def _set_cookie(response: Response, token: str, expires_at: datetime, remember: bool) -> None:
    max_age = int((expires_at - datetime.now(UTC)).total_seconds()) if remember else None
    response.set_cookie(COOKIE_NAME, token, max_age=max_age, httponly=True, secure=True, samesite="lax", path="/")


def _respond(request: Request, response: Response, issued: IssuedSession) -> SessionEnvelope:
    _set_cookie(response, issued.token, issued.expires_at, issued.remember)
    response.headers["Cache-Control"] = "no-store"
    return SessionEnvelope(
        owner_id=str(_sessions(request).owner_id), csrf_token=issued.csrf_token,
        expires_at=format_time(issued.expires_at),
    )


@router.post("/api/auth/login", response_model=SessionEnvelope)
async def login(body: LoginBody, request: Request, response: Response) -> SessionEnvelope:
    issued = await _sessions(request).login(body.password, client_key=client_key(request), remember=body.remember)
    return _respond(request, response, issued)


@router.post("/api/auth/telegram", response_model=SessionEnvelope)
async def login_telegram(request: Request, response: Response) -> SessionEnvelope:
    config = request.app.state.telegram_login
    if config is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    try:  # тело читается с пределом до разбора: подпись проверяется после, но память не растёт без границы
        body = TelegramBody.model_validate_json(await read_body(request, limit=TELEGRAM_BODY_BYTES))
    except ValidationError as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    try:
        verify_login(body.data, config, now=datetime.now(UTC))
    except SwarmError as exc:
        if exc.code is ErrorCode.unauthenticated:
            await _sessions(request).record_failed_login(client_key=client_key(request))
        raise
    issued = await _sessions(request).login_trusted(
        client_key=client_key(request), remember=body.remember, fingerprint=telegram_fingerprint(body.data)
    )
    return _respond(request, response, issued)


async def _current(request: Request) -> tuple[OwnerSessions, str, SessionInfo]:
    sessions, token = _sessions(request), session_token(request)
    return sessions, token, await sessions.authenticate(token)


def _require_csrf(request: Request, sessions: OwnerSessions, token: str) -> None:
    if not same_origin(request) or not sessions.csrf_valid(token, request.headers.get(CSRF_HEADER)):
        raise SwarmError(ErrorCode.forbidden)


def _cleared() -> Response:
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


@router.get("/api/auth/session", response_model=SessionEnvelope)
async def current_session(request: Request, response: Response) -> SessionEnvelope:
    sessions, token, info = await _current(request)
    response.headers["Cache-Control"] = "no-store"
    if info.remember:
        _set_cookie(response, token, info.expires_at, True)  # срок записи в БД продлевается при активности — cookie продлевается вместе с ним
    return SessionEnvelope(
        owner_id=str(info.owner_id), csrf_token=sessions.csrf_for(token), expires_at=format_time(info.expires_at)
    )


@router.post("/api/auth/logout", status_code=204)
async def logout(request: Request) -> Response:
    sessions, token, _ = await _current(request)
    _require_csrf(request, sessions, token)
    await sessions.logout(token)
    return _cleared()


@router.post("/api/auth/logout-all", status_code=204)
async def logout_all(request: Request) -> Response:
    sessions, token, _ = await _current(request)
    _require_csrf(request, sessions, token)
    await sessions.logout_everywhere()
    return _cleared()
