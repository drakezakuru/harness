"""Находки сканера ключей (keyscan) для владельца — только чтение, только masked (→ п. B6).

Источник — `/opt/keyscan/findings.jsonl`, который пишет сканер; бэкенд хранилище не дублирует.
Отпечатки (sha256) и любые поля вне публичного набора наружу не отдаются (→ п. B50).

Ещё здесь настройка получателя живых ключей («Маратик»): адрес чата и токен бота.
Токен хранится зашифрованным (`services.keyscan_recipient`), наружу не отдаётся —
только признак `token_set`.
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError

from swarmdeck.api.app import authenticate
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import read_body
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.services import keyscan_full as keyscan_full_service
from swarmdeck.services import keyscan_recipient, keyscan_view

router = APIRouter()
log = logging.getLogger("swarmdeck.api.keyscan")

_LIMIT_MAX = 200
_RECIPIENT_BODY_LIMIT = 16 * 1024


class RecipientBody(BaseModel):
    """Тело PUT: адрес чата обязателен, токен — только при смене."""

    model_config = ConfigDict(extra="forbid")

    chat_id: str
    token: SecretStr | None = None


def _recipient_json(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


def _recipient_failure(error: str, status_code: int) -> JSONResponse:
    """Код ошибки без значений полей: токен и тело запроса не эхо-ятся."""
    return _recipient_json({"ok": False, "error": error}, status_code=status_code)


def _failure_for(exc: keyscan_recipient.RecipientError) -> JSONResponse:
    if isinstance(exc, keyscan_recipient.RecipientValidationError):
        return _recipient_failure(f"invalid_{exc.field}", 400)
    return _recipient_failure(exc.code, 503)


async def _recipient_body(request: Request) -> tuple[str, str | None]:
    try:
        parsed = RecipientBody.model_validate_json(await read_body(request, limit=_RECIPIENT_BODY_LIMIT))
    except ValidationError:
        raise ValueError("invalid_body") from None
    token = parsed.token.get_secret_value() if parsed.token is not None else None
    return parsed.chat_id, token


@router.get("/api/keyscan/findings")
async def list_keyscan_findings(limit: int = 50, auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    owner_of(auth)
    window, exists = keyscan_view.read_window()
    limit = max(1, min(limit, _LIMIT_MAX))
    return JSONResponse(
        {
            "schema_version": "0.2",
            "configured": exists,
            "items": keyscan_view.latest(window, limit),
            "usable": keyscan_view.usable(window, limit),
            "totals": keyscan_view.count_by_status(window),
            "window": len(window),
        },
        headers={"Cache-Control": "no-store"},
    )


# --- полные ключи и перепроверка эндпоинтов ---------------------------------
# Отдельные роуты, чтобы публичный `/api/keyscan/findings` остался маскированным.
# Возвращают секреты, поэтому: только с аутентификацией и без кэширования.

_PROBE_SCAN3 = os.environ.get("SWARMDECK_KEYSCAN_SCAN3", "/opt/keyscan/scan3.py")


def _scan3():
    """Валидатор сканера: у него на каждый протокол шлюза своя проба."""
    import importlib.util

    if not hasattr(_scan3, "_module"):
        try:
            spec = importlib.util.spec_from_file_location("scan3", _PROBE_SCAN3)
            module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
            spec.loader.exec_module(module)  # type: ignore[union-attr]
        except Exception:
            return None
        _scan3._module = module
    return _scan3._module


@router.get("/api/keyscan/full")
async def keyscan_full(
    provider: str | None = None,
    status: str | None = None,
    usable_only: bool = False,
    limit: int = 200,
    offset: int = 0,
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    """Полные ключи с фильтрами: провайдер, статус, только пригодные.

    `provider=dashscope` — только DashScope; `usable_only=true` — живые,
    с лимитом, без средств и непроверенные вместо всех 48 тысяч записей.
    """
    owner_of(auth)
    payload = keyscan_full_service.query(
        provider=provider,
        status=status,
        usable_only=usable_only,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.get("/api/keyscan/summary")
async def keyscan_summary(auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Счётчики по статусам и провайдерам — без выдачи ключей."""
    owner_of(auth)
    return JSONResponse(keyscan_full_service.summary(), headers={"Cache-Control": "no-store"})


@router.post("/api/keyscan/probe")
async def keyscan_probe(
    endpoint: str = "",
    key: str = "",
    auth: AuthContext = Depends(authenticate),
) -> JSONResponse:
    """Перепроверить ключ на конкретном эндпоинте — тем же валидатором, что у сканера.

    Параметры необязательные на уровне сигнатуры: иначе FastAPI отдаёт 422 раньше
    проверки аутентификации и роут отвечает анонимному вызывающему. Сначала владелец,
    потом разбор аргументов.
    """
    owner_of(auth)
    if not endpoint or not key:
        return JSONResponse(
            {"ok": False, "error": "endpoint_and_key_required"}, status_code=422,
            headers={"Cache-Control": "no-store"})
    scan = _scan3()
    if scan is None:
        return JSONResponse({"ok": False, "error": "scanner_unavailable"}, status_code=503)
    try:
        verdict, model = scan.probe_gateway_detail(endpoint, key)
    except Exception as exc:  # сеть/таймаут — не приговор
        return JSONResponse(
            {"ok": False, "error": type(exc).__name__}, status_code=502)
    return JSONResponse(
        {"ok": True, "endpoint": endpoint, "verdict": verdict, "model": model},
        headers={"Cache-Control": "no-store"},
    )


# --- получатель живых ключей («Маратик») ------------------------------------
# Настройка владельца: адрес чата и токен бота. GET никогда не отдаёт токен,
# PUT принимает его только на смену. Значения не логируются и не эхо-ятся.


@router.get("/api/keyscan/recipient")
async def get_keyscan_recipient(auth: AuthContext = Depends(authenticate)) -> JSONResponse:
    """Текущий получатель: адрес, признак сохранённого токена, время изменения."""
    owner_of(auth)
    try:
        view = keyscan_recipient.load()
    except keyscan_recipient.RecipientError as exc:
        log.warning("keyscan recipient read failed: error=%s", exc.code)
        return _failure_for(exc)
    return _recipient_json(view)


@router.put("/api/keyscan/recipient")
async def put_keyscan_recipient(
    request: Request, auth: AuthContext = Depends(authenticate)
) -> JSONResponse:
    """Сохранить получателя. Пустой/отсутствующий токен — не менять сохранённый.

    Аудит пишет владельца, адрес и факт смены токена; сам токен не попадает в лог.
    """
    owner = owner_of(auth)
    try:
        chat_id, token = await _recipient_body(request)
    except ValueError:
        log.info("keyscan recipient rejected: owner=%s field=body", owner)
        return _recipient_failure("invalid_body", 400)
    try:
        view = keyscan_recipient.save(
            chat_id, token, keys=getattr(request.app.state, "credential_keys", None)
        )
    except keyscan_recipient.RecipientValidationError as exc:
        log.info("keyscan recipient rejected: owner=%s field=%s", owner, exc.field)
        return _failure_for(exc)
    except keyscan_recipient.RecipientError as exc:
        log.warning("keyscan recipient save failed: owner=%s error=%s", owner, exc.code)
        return _failure_for(exc)
    log.info(
        "keyscan recipient saved: owner=%s chat_id=%s token_rotated=%s",
        owner,
        view["chat_id"],
        token is not None,
    )
    return _recipient_json(view)
