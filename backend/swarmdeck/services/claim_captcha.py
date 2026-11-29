"""Адаптер внешнего капча-сервиса (capsolver-совместимый API: `createTask` → опрос `getTaskResult`) для авто-claim.

Типы задач: `image` (ImageToTextTask), `hcaptcha` (HCaptchaTaskProxyLess), `recaptcha` (ReCaptchaV2TaskProxyLess),
`turnstile` (AntiTurnstileTaskProxyLess). Штатные ин-пейдж солверы (`slider_solver`/`aliyun_solver`) остаются первым
выбором браузерного агента; этот адаптер — для внешнего сервиса.

Настройка (в env — пути, значения секретов — только в файлах с правами 600, п. B1):

- `SWARMDECK_CAPTCHA_KEY_FILE` — файл с ключом сервиса, по умолчанию `/etc/swarmdeck/secrets/captcha.key`;
- `SWARMDECK_CAPTCHA_BASE` — база API, по умолчанию `https://api.capsolver.com`;
- `SWARMDECK_CAPTCHA_TIMEOUT_S` — общий таймаут решения, секунды (по умолчанию 120);
- `SWARMDECK_CAPTCHA_POLL_S` — интервал опроса результата, секунды (по умолчанию 3).

Файла ключа нет — честное «солвер не настроен» (`dependency_unavailable`), процесс не падает. Ключ не логируется и
никуда, кроме своего API, не отправляется. Таймауты — на каждый HTTP-запрос и на всё решение целиком.

Деньги (A12/B29): `solve` — платный вызов через резерв бюджета расходников (`BudgetScope.consumables`):
`admit` (резерв) → `dispatch` → HTTP ВНЕ транзакции → `settle_success`/`settle_unknown`/`settle_error`.
Цена — верхняя граница по тарифной таблице `PRICE_USD` (провайдер точную стоимость одной задачи не сообщает),
поэтому учёт идёт по `tariff_calculated`; неизвестной цены здесь нет. Ответ не дошёл/обрыв — исход `unknown`,
слепого повтора нет: тот же `logical_action_key` отклоняется конфликтом (B30).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.config import ConfigError, read_secret_file
from swarmdeck.core.db import transaction
from swarmdeck.services import paid_calls
from swarmdeck.wire.c06_budget import BudgetScope
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

DEFAULT_BASE = "https://api.capsolver.com"
DEFAULT_KEY_FILE = "/etc/swarmdeck/secrets/captcha.key"
DEFAULT_TIMEOUT_S = 120.0
DEFAULT_POLL_S = 3.0
HTTP_TIMEOUT_S = 30.0  # таймаут одного HTTP-запроса к сервису

# верхние границы цены за решение, USD (тариф сервиса; точную стоимость одной задачи он не отдаёт)
PRICE_USD: dict[str, str] = {
    "image": "0.001",
    "hcaptcha": "0.003",
    "recaptcha": "0.003",
    "turnstile": "0.003",
}
PRICE_REVISION = 1  # версия тарифной таблицы выше; при её смене номер поднимается — учёт помнит, по какой цене допускали

SleepFn = Callable[[float], Any]


@dataclass(frozen=True)
class CaptchaConfig:
    """Настройки адаптера. `key` — секрет: в логи и ответы не попадает (п. B2/B5)."""

    base: str  # без завершающего слэша
    key: str
    timeout_s: float
    poll_s: float


@dataclass(frozen=True)
class CaptchaSolution:
    """Готовое решение: токен/текст + id задачи у провайдера (для сверки, без секретов)."""

    kind: str
    provider_task_id: str
    token: str


def _env_float(env: Mapping[str, str], name: str, default: float, *, lo: float, hi: float) -> float:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}: не число") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name}: вне диапазона {lo}..{hi}")
    return value


def load_config(env: Mapping[str, str] | None = None) -> CaptchaConfig:
    """Читает настройку из окружения; файла ключа нет — `dependency_unavailable` («солвер не настроен»)."""
    env = os.environ if env is None else env
    base = (env.get("SWARMDECK_CAPTCHA_BASE", "").strip() or DEFAULT_BASE).rstrip("/")
    try:
        net.parse_fetch_url(base, allowed_ports=(80, 443))  # B38: без userinfo и нестандартных схем в базе API
    except GuardViolation:
        raise ConfigError("SWARMDECK_CAPTCHA_BASE: недопустимый адрес") from None
    key_file = env.get("SWARMDECK_CAPTCHA_KEY_FILE", "").strip() or DEFAULT_KEY_FILE
    if not Path(key_file).is_file():
        raise SwarmError(ErrorCode.dependency_unavailable, "Капча-солвер не настроен: нет файла ключа.")
    key = read_secret_file("SWARMDECK_CAPTCHA_KEY_FILE", key_file).decode("utf-8").strip()
    return CaptchaConfig(
        base=base,
        key=key,
        timeout_s=_env_float(env, "SWARMDECK_CAPTCHA_TIMEOUT_S", DEFAULT_TIMEOUT_S, lo=5.0, hi=3600.0),
        poll_s=_env_float(env, "SWARMDECK_CAPTCHA_POLL_S", DEFAULT_POLL_S, lo=0.5, hi=60.0),
    )


def is_configured(env: Mapping[str, str] | None = None) -> bool:
    """Проверка без исключений: на месте ли файл ключа."""
    env = os.environ if env is None else env
    key_file = env.get("SWARMDECK_CAPTCHA_KEY_FILE", "").strip() or DEFAULT_KEY_FILE
    return Path(key_file).is_file()


def build_task(
    kind: str,
    *,
    website_url: str | None = None,
    website_key: str | None = None,
    image_b64: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Тело `task` для createTask по типу задачи; неизвестный тип — отказ до отправки."""
    if kind == "image":
        if not image_b64:
            raise SwarmError(ErrorCode.validation_error)
        return {"type": "ImageToTextTask", "body": image_b64}
    if kind not in ("hcaptcha", "recaptcha", "turnstile"):
        raise SwarmError(ErrorCode.validation_error)
    if not website_url or not website_key:
        raise SwarmError(ErrorCode.validation_error)
    task_type = {
        "hcaptcha": "HCaptchaTaskProxyLess",
        "recaptcha": "ReCaptchaV2TaskProxyLess",
        "turnstile": "AntiTurnstileTaskProxyLess",
    }[kind]
    task: dict[str, Any] = {"type": task_type, "websiteURL": website_url, "websiteKey": website_key}
    if user_agent:
        task["userAgent"] = user_agent
    return task


def _provider_error(payload: Mapping[str, Any]) -> SwarmError | None:
    """errorId != 0 — провайдер отказал; текст ошибки без секретов (ключ в ответ не просим и не ждём)."""
    if int(payload.get("errorId") or 0) == 0:
        return None
    code = str(payload.get("errorCode") or "provider_error")[:80]
    return SwarmError(ErrorCode.dependency_unavailable, f"капча-сервис отказал: {code}")


async def _post(client: httpx.AsyncClient, cfg: CaptchaConfig, path: str, body: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(f"{cfg.base}{path}", json=body)
    if response.status_code != 200:
        raise SwarmError(ErrorCode.dependency_unavailable, f"капча-сервис ответил {response.status_code}")
    try:
        payload = response.json()
    except ValueError:
        raise SwarmError(ErrorCode.dependency_unavailable, "капча-сервис вернул не-JSON") from None
    if not isinstance(payload, dict):
        raise SwarmError(ErrorCode.dependency_unavailable, "капча-сервис вернул не-JSON")
    return payload


def _solution_token(kind: str, solution: Mapping[str, Any]) -> str | None:
    """Поле токена зависит от типа задачи: image → text, остальные → токен виджета."""
    if kind == "image":
        value = solution.get("text")
    else:
        value = solution.get("token") or solution.get("gRecaptchaResponse")
    return None if not value else str(value)


async def solve_http(
    cfg: CaptchaConfig,
    *,
    kind: str,
    website_url: str | None = None,
    website_key: str | None = None,
    image_b64: str | None = None,
    user_agent: str | None = None,
    timeout_s: float | None = None,
    interval_s: float | None = None,
    client: httpx.AsyncClient | None = None,
    sleep: SleepFn = asyncio.sleep,
) -> CaptchaSolution:
    """Чистый HTTP-цикл без БД: createTask → опрос getTaskResult до готовности или таймаута."""
    task = build_task(kind, website_url=website_url, website_key=website_key, image_b64=image_b64, user_agent=user_agent)
    timeout = cfg.timeout_s if timeout_s is None else float(timeout_s)
    interval = cfg.poll_s if interval_s is None else float(interval_s)
    if timeout <= 0 or interval <= 0:
        raise SwarmError(ErrorCode.validation_error)
    own = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(HTTP_TIMEOUT_S))
    deadline = time.monotonic() + timeout
    try:
        created = await _post(http, cfg, "/createTask", {"clientKey": cfg.key, "task": task})
        refused = _provider_error(created)
        if refused is not None:
            raise refused
        provider_task_id = str(created.get("taskId") or "")
        if not provider_task_id:
            raise SwarmError(ErrorCode.dependency_unavailable, "капча-сервис не вернул taskId")
        while True:
            result = await _post(http, cfg, "/getTaskResult", {"clientKey": cfg.key, "taskId": provider_task_id})
            refused = _provider_error(result)
            if refused is not None:
                raise refused
            status = str(result.get("status") or "")
            if status == "ready":
                solution = result.get("solution") or {}
                token = _solution_token(kind, solution)
                if token is None:
                    raise SwarmError(ErrorCode.dependency_unavailable, "капча-сервис вернул пустое решение")
                return CaptchaSolution(kind=kind, provider_task_id=provider_task_id, token=token)
            if status == "failed":
                raise SwarmError(ErrorCode.dependency_unavailable, "капча-сервис не смог решить задачу")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SwarmError(ErrorCode.resource_wait, f"капча не решена за {int(timeout)} с")
            await sleep(min(interval, remaining))
    finally:
        if own:
            await http.aclose()


def _arguments_hash(kind: str, website_url: str | None, website_key: str | None, image_b64: str | None) -> str:
    """Хэш аргументов (картинка хэшируется, а не копируется): повтор того же вызова — та же операция."""
    import json

    parts = json.dumps((kind, website_url or "", website_key or "", image_b64 or ""), ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(parts.encode("utf-8")).hexdigest()


async def solve(
    sm: async_sessionmaker[AsyncSession],
    *,
    kind: str,
    website_url: str | None = None,
    website_key: str | None = None,
    image_b64: str | None = None,
    user_agent: str | None = None,
    upper_bound_usd: Decimal | str | None = None,
    task_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
    timeout_s: float | None = None,
    interval_s: float | None = None,
    client: httpx.AsyncClient | None = None,
    sleep: SleepFn = asyncio.sleep,
    cfg: CaptchaConfig | None = None,
) -> CaptchaSolution:
    """Решение капчи через внешний сервис С резервом бюджета расходников (A12/B29/B30).

    Каждый вызов — отдельная платная операция `tool_call` в scope `consumables`; один и тот же набор аргументов
    повторно не списывается (logical_action_key по хэшу аргументов). Точка подключения для браузерного агента:
    `task_id`/`run_id` его запуска пробрасываются в операцию, чтобы расход был виден в учёте задачи.
    """
    cfg = cfg or load_config()  # «не настроен» — до любой записи в бюджет
    build_task(  # валидация типа и обязательных полей ДО резерва: кривой вызов не трогает бюджет
        kind, website_url=website_url, website_key=website_key, image_b64=image_b64, user_agent=user_agent
    )
    bound = upper_bound_usd if upper_bound_usd is not None else PRICE_USD.get(kind)
    if bound is None:  # неизвестный тип — и цены нет; без резерва платный вызов не делается
        raise SwarmError(ErrorCode.validation_error)
    args_hash = _arguments_hash(kind, website_url, website_key, image_b64)
    action_key = f"captcha:{kind}:{args_hash[:32]}"

    async with transaction(sm) as session:
        admission = await paid_calls.admit(
            session,
            kind=OperationKind.tool_call,
            safety=OperationSafety.nonrepeatable,
            logical_action_key=action_key,
            arguments_hash=args_hash,
            upper_bound_usd=bound,
            source_revision=PRICE_REVISION,
            price_revision=PRICE_REVISION,
            task_id=task_id,
            workflow_scope=None if task_id is not None else "claim_captcha",
            origin_run_id=run_id,
            scopes=(BudgetScope.consumables,),
            paid=True,
            price_known=True,
        )
    if not admission.created and admission.attempt.state != "prepared":
        # такой вызов уже был: платный запрос слепо не повторяем (B30)
        raise SwarmError(ErrorCode.state_conflict, "Такой вызов капча-сервиса уже выполнялся.")
    attempt_id = admission.attempt.attempt_id
    operation_id = admission.operation.operation_id

    def usage(*, outcome: str, sent: str, cost: Decimal | str | None) -> Any:
        return paid_calls.usage_draft(
            operation_id=operation_id,
            service=f"captcha:{kind}",
            kind="other",
            purpose="task",
            outcome=outcome,
            sent=sent,
            paid=True,
            cost_usd=None if cost is None else str(cost),
            cost_basis="tariff_calculated" if cost is not None else "unknown",
            task_id=task_id,
            run_id=run_id,
        )

    async with transaction(sm) as session:
        await paid_calls.dispatch(
            session, attempt_id, expected_revision=admission.operation.revision, paid=True, price_known=True
        )
    try:
        solution = await solve_http(
            cfg,
            kind=kind,
            website_url=website_url,
            website_key=website_key,
            image_b64=image_b64,
            user_agent=user_agent,
            timeout_s=timeout_s,
            interval_s=interval_s,
            client=client,
            sleep=sleep,
        )
    except SwarmError as exc:
        async with transaction(sm) as session:
            if exc.code == ErrorCode.resource_wait:
                # таймаут/обрыв после отправки: исход неизвестен, резерв держит полную границу до сверки
                await paid_calls.settle_unknown(
                    session, attempt_id, reason="таймаут решения капчи", usage=usage(outcome="unknown", sent="unknown", cost=None),
                    event_key=f"final:{attempt_id}",
                )
            else:
                # провайдер ответил отказом после отправки: стоимость неизвестна (не 0)
                await paid_calls.settle_error(
                    session, attempt_id, evidence_id=uuid.uuid4(), usage=usage(outcome="error", sent="yes", cost=None),
                    event_key=f"final:{attempt_id}",
                )
        raise
    except Exception as exc:
        async with transaction(sm) as session:
            await paid_calls.settle_unknown(
                session, attempt_id, reason=f"обрыв вызова капча-сервиса: {type(exc).__name__}",
                usage=usage(outcome="unknown", sent="unknown", cost=None),
                event_key=f"final:{attempt_id}",
            )
        if isinstance(exc, httpx.HTTPError):
            raise SwarmError(ErrorCode.operation_unknown, "Исход вызова капча-сервиса неизвестен.") from None
        raise
    except BaseException as exc:  # отмена задачи и т. п.: исход неизвестен, резерв не трогаем таймером
        async with transaction(sm) as session:
            await paid_calls.settle_unknown(
                session, attempt_id, reason=f"прерван вызов капча-сервиса: {type(exc).__name__}",
                usage=usage(outcome="unknown", sent="unknown", cost=None),
                event_key=f"final:{attempt_id}",
            )
        raise
    async with transaction(sm) as session:
        await paid_calls.settle_success(
            session, attempt_id, usage=usage(outcome="success", sent="yes", cost=bound), event_key=f"final:{attempt_id}"
        )
    return solution
