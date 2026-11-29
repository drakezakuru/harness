"""HTTP-слой: приложение FastAPI с единым конвертом ошибок C0 и correlation id."""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from os import PathLike
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from swarmdeck.api.auth import (
    AuthContext,
    Authenticator,
    DenyAllServiceAuthenticator,
    RunTokenAuthenticator,
)
from swarmdeck.api.discovery import discover_routers
from swarmdeck.core.crypto import CryptoConfigurationError, CryptoKeyRing, validate_distinct_keys
from swarmdeck.services.members import MemberSessions
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.services.telegram_login import TelegramLoginConfig
from swarmdeck.wire.envelope import ErrorBody
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

if TYPE_CHECKING:
    from swarmdeck.gateway.relay import Gateway

log = logging.getLogger("swarmdeck.api")
CORRELATION_HEADER = "X-Correlation-Id"
OPERATION_HEADER = "X-Swarm-Operation-Id"


def _correlation_id(request: Request) -> str:
    return getattr(request.state, "correlation_id", None) or str(uuid.uuid4())


def error_response(request: Request, err: SwarmError) -> JSONResponse:
    headers = {CORRELATION_HEADER: _correlation_id(request)}
    if err.operation_id:  # клиент связывает отказ с операцией (в частности 409 operation_unknown)
        headers[OPERATION_HEADER] = err.operation_id
    if err.retry_after_ms is not None and err.http_status in (429, 503):
        headers["Retry-After"] = str(math.ceil(err.retry_after_ms / 1000))
    body = ErrorBody(error=err.to_dto(_correlation_id(request)))
    return JSONResponse(body.model_dump(mode="json"), status_code=err.http_status, headers=headers)


_PRIVATE_PREFIXES = ("/api/", "/agent/", "/tools/", "/browser/", "/v1/", "/internal/", "/sse/")


def create_app(
    sessionmaker: async_sessionmaker[AsyncSession],
    authenticator: Authenticator,
    agent_authenticator: Authenticator | None = None,
    service_authenticator: Authenticator | None = None,
    gateway: Gateway | None = None,
    artifact_storage=None,
    protected_roots: Mapping[uuid.UUID | str, str | PathLike[str]] | None = None,
    credential_keys: CryptoKeyRing | None = None,
    credential_hmac_key: bytes | None = None,
    credential_hmac_version: int = 1,
    feed_signing_key: bytes | None = None,
    owner_sessions: OwnerSessions | None = None,
    member_sessions: MemberSessions | None = None,
    telegram_login: TelegramLoginConfig | None = None,
    trusted_proxies: Collection[str] = (),
    tools=None,
    role_router=None,
    browser=None,
    features_configured: Mapping[str, bool] | None = None,
    features_running: Mapping[str, bool] | None = None,
    request_restart: Callable[[], None] | None = None,
    service_registry: Sequence[Any] | None = None,
    telegram_worker=None,
    telegram_ingestion=None,
    telegram_media_providers=None,
    telegram_media_worker=None,
    patch_seeds_root: PathLike[str] | str | None = None,
    agent_env_limits: tuple[int, int] = (400, 8192),
    small_pool=None,
) -> FastAPI:
    """Поверхности: владелец (/api, /sse), агент (/agent; по умолчанию run-токен), службы (/internal;
    по умолчанию закрыта — боевая реализация приходит с mTLS/peer-аутентификацией)."""
    if (credential_keys is None) != (credential_hmac_key is None):
        raise CryptoConfigurationError()
    if credential_keys is not None and credential_hmac_key is not None:
        try:
            validate_distinct_keys(
                credential_keys.key_for(credential_keys.current_version), credential_hmac_key
            )
        except (CryptoConfigurationError, ValueError):
            raise CryptoConfigurationError() from None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        from swarmdeck.core.db import transaction
        from swarmdeck.services import verification

        participant = None
        browser_stop_task = None
        telegram_task = None
        if telegram_worker is not None:
            telegram_worker.managed_children = tuple(child for child in (telegram_media_worker,) if child is not None)
            telegram_task = asyncio.create_task(telegram_worker.run())
        app.state.verification_closing = False
        async with transaction(sessionmaker) as session:
            await verification.fail_interrupted(session)  # сверки, оборванные прошлым процессом, не продолжаются сами
        if browser is not None:
            await browser.start()

            async def poll_browser_stop() -> None:
                while True:
                    try:
                        await browser.tick_stop()
                    except Exception as exc:
                        log.error("browser STOP participant failed: %s", type(exc).__name__)
                    await asyncio.sleep(0.5)

            browser_stop_task = asyncio.create_task(poll_browser_stop())
        if small_pool is not None:
            await small_pool.start()
        if gateway is not None:
            from swarmdeck.gateway.stop_participant import GatewayStopParticipant

            participant = GatewayStopParticipant(sessionmaker, gateway)
            await participant.start()  # шлюз становится настроенным участником СТОП
            app.state.gateway_stop = participant
        try:
            yield
        finally:
            if small_pool is not None:
                await small_pool.aclose()
            if telegram_media_worker is not None:
                await telegram_media_worker.aclose()
            if telegram_task is not None:
                telegram_task.cancel()
                await asyncio.gather(telegram_task, return_exceptions=True)
            if browser_stop_task is not None:
                browser_stop_task.cancel()
                await asyncio.gather(browser_stop_task, return_exceptions=True)
            app.state.verification_closing = True
            pending = set(getattr(app.state, "verification_tasks", ()))
            if pending:
                _, rest = await asyncio.wait(pending, timeout=10)
                for task in rest:
                    task.cancel()
                await asyncio.gather(*rest, return_exceptions=True)
            if participant is not None:
                await participant.aclose()
                await gateway.stop_calls("shutdown")  # идущие вызовы при выходе рассчитываются, а не теряются

    app = FastAPI(title="swarmdeck", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.gateway_stop = None
    app.state.sessionmaker = sessionmaker
    app.state.authenticator = authenticator
    app.state.agent_authenticator = agent_authenticator or RunTokenAuthenticator(sessionmaker)
    app.state.agent_identity = RunTokenAuthenticator(sessionmaker, require_active=False)
    app.state.service_authenticator = service_authenticator or DenyAllServiceAuthenticator()
    app.state.gateway = gateway
    app.state.patch_seeds_root = Path(patch_seeds_root) if patch_seeds_root is not None else None
    app.state.agent_env_max_steps, app.state.agent_env_max_tokens = agent_env_limits
    app.state.role_router = role_router  # async (goal) -> роль | None: выбор роли для `auto` (JEV)
    app.state.artifact_storage = artifact_storage
    app.state.protected_roots = dict(protected_roots or {})
    app.state.credential_keys = credential_keys
    app.state.credential_hmac_key = credential_hmac_key
    app.state.credential_hmac_version = credential_hmac_version
    app.state.feed_signing_key = feed_signing_key
    app.state.owner_sessions = owner_sessions
    app.state.member_sessions = member_sessions or (
        MemberSessions(sessionmaker, csrf_key=owner_sessions.csrf_key) if owner_sessions is not None else None
    )
    app.state.telegram_login = telegram_login
    app.state.trusted_proxies = frozenset(trusted_proxies)
    app.state.tools = tools
    app.state.browser = browser
    app.state.features_configured = dict(features_configured or {})
    app.state.features_running = dict(features_running or {})
    app.state.request_restart = request_restart
    app.state.service_registry = list(service_registry or [])
    app.state.telegram_worker = telegram_worker
    app.state.telegram_ingestion = telegram_ingestion
    app.state.telegram_media_providers = dict(telegram_media_providers or {})
    app.state.telegram_media_worker = telegram_media_worker
    app.state.small_pool = small_pool

    @app.middleware("http")
    async def correlation(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get(CORRELATION_HEADER, "")
        try:
            request.state.correlation_id = str(uuid.UUID(incoming)) if incoming else str(uuid.uuid4())
        except ValueError:
            request.state.correlation_id = str(uuid.uuid4())
        response = await call_next(request)
        response.headers[CORRELATION_HEADER] = request.state.correlation_id
        if request.url.path.startswith(_PRIVATE_PREFIXES) and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = "no-store"  # ответы владельца и агентов приватны: ни браузер, ни прокси их не кешируют
        return response

    @app.exception_handler(SwarmError)
    async def on_swarm_error(request: Request, err: SwarmError) -> JSONResponse:
        return error_response(request, err)

    @app.exception_handler(RequestValidationError)
    async def on_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            FieldError(field=".".join(str(p) for p in e["loc"]) or "$", code=e["type"])
            for e in exc.errors()
        ]
        return error_response(request, SwarmError(ErrorCode.validation_error, field_errors=fields))

    @app.exception_handler(StarletteHTTPException)
    async def on_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = ErrorCode.not_found if exc.status_code == 404 else ErrorCode.validation_error
        return error_response(request, SwarmError(code))

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    async def on_db_down(request: Request, exc: DBAPIError) -> JSONResponse:
        log.error("база недоступна: %s", type(exc).__name__)
        return error_response(request, SwarmError(ErrorCode.dependency_unavailable))

    @app.exception_handler(Exception)
    async def on_unexpected(request: Request, exc: Exception) -> JSONResponse:
        # Закрытый набор C0 не содержит «внутренней ошибки»; детали — только в лог, без значений.
        log.error("необработанная ошибка: %s", type(exc).__name__)
        return error_response(request, SwarmError(ErrorCode.dependency_unavailable))

    # Роутеры подхватываются сами: новый файл в `api/routes/` с `router = APIRouter()`
    # попадает в приложение без правки этого файла. Порядок — по имени модуля, стабильный.
    for module in discover_routers():
        app.include_router(module.router)
        agent_router = getattr(module, "agent_router", None)
        if agent_router is not None:
            app.include_router(agent_router)
    # Ядро роя (волна 1) — последним: его owner-пути затеняются панелью волны 3,
    # а уникальные node-token-пути продолжают работать. Импорт локальный: модуль
    # `roy_control.routes` сам импортирует `authenticate` из этого файла.
    from swarmdeck.roy_control import routes as roy_core_routes

    app.include_router(roy_core_routes.router)
    return app


async def authenticate(request: Request) -> AuthContext:
    return await request.app.state.authenticator.authenticate(request)


async def authenticate_agent(request: Request) -> AuthContext:
    return await request.app.state.agent_authenticator.authenticate(request)


async def identify_agent(request: Request) -> AuthContext:
    """Личность агента по токену без активного lease — для команд с квитанциями (повтор после отзыва lease)."""
    return await request.app.state.agent_identity.authenticate(request)


async def authenticate_service(request: Request) -> AuthContext:
    return await request.app.state.service_authenticator.authenticate(request)


def sessionmaker_of(request: Request) -> async_sessionmaker[AsyncSession]:
    return request.app.state.sessionmaker
