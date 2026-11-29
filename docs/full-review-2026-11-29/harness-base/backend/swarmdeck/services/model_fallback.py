"""P32: fallback-цепочка моделей для worker'а — порядок берётся только из настроек.

Источники порядка (никаких имён моделей в коде):

* ``roy_settings.models`` (JSONB) — упорядоченный список владельца, который он
  редактирует через ``GET/PATCH /api/roy/settings`` (панель «Настройки»);
* ``conductor_settings.fallback_models`` (JSONB) — запасные модели чата Главного,
  добавляются в конец как последний шанс.

Модуль ничего не пишет в БД и не логирует ключи/промпты: только имена моделей и
короткий признак ошибки. Worker использует его через
``swarmdeck.services.roy_worker_fallback.ModelFallbackWorker`` (см. REPORT).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.services.provider_errors import classify_provider_log

log = logging.getLogger("swarmdeck.model_fallback")

# Длиннее цепочку держать бессмысленно: это защита от случайного «перебора всех».
MAX_CHAIN = 8
MAX_LOG_TAIL_BYTES = 64 * 1024

# Тот же алфавит, что у conductor_bridge.valid_model, но с запасом по длине:
# roy_settings.models принимает строки до 200 символов.
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")

# Ошибки именно модели/провайдера, а не любого 404 (страница, job, endpoint).
_MODEL_ERROR_PATTERNS = (
    re.compile(r"\bmodel_not_found\b", re.IGNORECASE),
    # Машиночитаемые коды провайдеров: invalid_model/unsupported_model и т. п.
    re.compile(
        r"\b(?:model[_ -]?not[_ -]?found|model[_ -]?not[_ -]?supported|"
        r"invalid[_ -]?model|unsupported[_ -]?model)\b",
        re.IGNORECASE,
    ),
    # Anthropic: {"type":"not_found_error","message":"model: ..."} — код общий, поэтому рядом должен быть model.
    re.compile(r"\bnot_found_error\b[^\n]{0,120}\bmodel\b", re.IGNORECASE),
    re.compile(r"\bmodel\b[^\n]{0,120}\bnot_found_error\b", re.IGNORECASE),
    re.compile(
        r"\bmodel\b[^\n]{0,80}\b(?:not\s+found|does\s+not\s+exist|doesn't\s+exist|unknown|invalid|unsupported|not\s+supported|no\s+such)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:unknown|invalid|unsupported|not\s+found|no\s+such)\b[^\n]{0,40}\bmodel\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b404\b[^\n]{0,80}\bmodel\b", re.IGNORECASE),
    re.compile(r"\bmodel\b[^\n]{0,80}\b404\b", re.IGNORECASE),
    # Шлюз/провайдер ответил 503 «upstream channel temporarily unavailable». Это не «модель не
    # найдена», но для запуска та же беда: текущая модель сейчас недоступна, и лечится тем же —
    # переходом к следующей в цепочке владельца, а не двумя повторами той же самой.
    re.compile(r"\b(?:upstream|channel|service)\b[^\n]{0,40}\btemporarily unavailable\b", re.IGNORECASE),
)


def valid_model(name: Any) -> bool:
    """Имя модели безопасно для argv и не пустое; значения владельца не переписываем."""
    return isinstance(name, str) and bool(_MODEL_RE.fullmatch(name.strip()))


def normalize_models(values: Iterable[Any] | None) -> list[str]:
    """Оставляет валидные имена, убирает повторы, сохраняя порядок владельца."""
    out: list[str] = []
    seen: set[str] = set()
    for value in values or ():
        if not isinstance(value, str):
            continue
        name = value.strip()
        if not name or not valid_model(name) or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def build_chain(
    primary: str | None,
    configured: Sequence[str] | None,
    *,
    limit: int = MAX_CHAIN,
) -> tuple[str, ...]:
    """Цепочка: текущая/назначенная модель, затем порядок владельца без повторов."""
    values: list[Any] = [primary, *(configured or ())]
    chain = normalize_models(values)
    return tuple(chain[: max(1, limit)])


def next_model(chain: Sequence[str], current: str | None) -> str | None:
    """Следующая модель после ``current``; неизвестная текущая — первая из цепочки."""
    if current in chain:
        index = list(chain).index(current)
        return chain[index + 1] if index + 1 < len(chain) else None
    for name in chain:
        if name != current:
            return name
    return None


def is_model_error(log_tail: str | None) -> bool:
    """Похож ли хвост лога на отказ «модель не найдена/не поддерживается»."""
    if not log_tail:
        return False
    return any(pattern.search(log_tail) for pattern in _MODEL_ERROR_PATTERNS)


def read_log_tail(path: str | Path, *, max_bytes: int = MAX_LOG_TAIL_BYTES) -> str:
    """Хвост лога без загрузки файла целиком; отсутствие/ошибка чтения — пустая строка."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - max_bytes))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return ""


@dataclass(frozen=True)
class ModelDecision:
    """Что делать после выхода агента: ``fallback``, ``retry`` или ``give_up``."""

    model: str | None
    action: str
    reason: str


def _model_provider(name: str | None) -> str | None:
    """Провайдер модели — префикс до `/` (`own/gpt-6.1-sol` → `own`); у голого имени неизвестен."""
    if name and "/" in name:
        return name.split("/", 1)[0].strip().lower()
    return None


def _next_other_provider(chain: Sequence[str], current: str | None) -> str | None:
    """Следующая модель цепочки на **другом** провайдере: квота/авторизация привязаны к
    провайдеру/ключу, смена модели внутри того же провайдера её не лечит."""
    if current in chain:
        index = list(chain).index(current)
        candidates = chain[index + 1 :]
    else:
        candidates = [name for name in chain if name != current]
    provider = _model_provider(current)
    for name in candidates:
        if provider is None or _model_provider(name) != provider:
            return name
    return None


def decide_after_exit(
    current: str | None,
    configured: Sequence[str] | None,
    log_tail: str | None,
    *,
    restarts: int = 0,
    max_same_model_retries: int = 1,
) -> ModelDecision:
    """Решение по хвосту лога.

    * квота исчерпана / ключ не принят → ``fallback`` на следующую модель **другого**
      провайдера; той же модели и того же провайдера не повторяем (до reset квоты
      повтор бессмысленен и жжёт бюджет), запасных нет → ``give_up``;
    * ошибка модели и есть следующая в настройках → ``fallback`` на неё;
    * ошибка модели, но запасных нет → ``retry`` той же модели (по умолчанию);
    * запасные исчерпаны → ``give_up``;
    * это не ошибка модели → ``give_up`` (worker сохраняет прежнее поведение).
    """
    # Порядок владельца — источник истины. Текущую модель в начало не переставляем:
    # иначе после первого перехода «beta» снова оказалась бы перед «alpha».
    chain = normalize_models(configured or ())
    provider_class = classify_provider_log(log_tail)
    if provider_class is not None:
        following = _next_other_provider(chain, current)
        if following is not None:
            return ModelDecision(following, "fallback", provider_class.value)
        return ModelDecision(None, "give_up", provider_class.value)
    if not is_model_error(log_tail):
        return ModelDecision(None, "give_up", "not_model_error")
    following = next_model(chain, current)
    if following is not None:
        return ModelDecision(following, "fallback", "model_not_found")
    if restarts < max(0, max_same_model_retries):
        return ModelDecision(current, "retry", "no_fallback_configured")
    return ModelDecision(None, "give_up", "fallback_exhausted")


async def load_configured_models(session: AsyncSession) -> list[str]:
    """Порядок владельца из ``roy_settings.models`` + хвост из conductor_settings.

    Таблицы могут отсутствовать на старых БД/в тестах — тогда просто пустой хвост.
    Значения не логируются (это настройки, а не секреты, но лишний шум не нужен).
    """
    values: list[Any] = []
    try:
        row = (
            await session.execute(text("SELECT models FROM roy_settings WHERE singleton_id = 1"))
        ).one_or_none()
        if row is not None:
            models = row[0]
            if isinstance(models, list):
                values.extend(models)
    except Exception:  # noqa: BLE001 — нет таблицы/БД: деградируем в пустой хвост
        log.warning("roy_settings.models недоступны — fallback пуст")
    try:
        row = (
            await session.execute(
                text("SELECT fallback_models FROM conductor_settings WHERE id = 1")
            )
        ).one_or_none()
        if row is not None:
            fallbacks = row[0]
            if isinstance(fallbacks, list):
                values.extend(fallbacks)
    except Exception:  # noqa: BLE001 — conductor_settings может отсутствовать
        log.warning("conductor_settings.fallback_models недоступны — хвост пуст")
    return registry_chain(normalize_models(values))


def registry_chain(models: list[str], registry: dict | None = None) -> list[str]:
    """Оставляет в цепочке только модели реестра; записи без провайдера пытается достроить.

    Запись без провайдера однозначно достраивается до `провайдер/алиас`, если алиас встречается в
    реестре ровно один раз; неоднозначные и неизвестные отбрасываются (запуск такой модели лаунчер
    всё равно отклонил бы). Реестра нет — цепочка не меняется.
    """
    from swarmdeck.services import model_registry

    registry = registry if registry is not None else model_registry.load_registry()
    if registry is None:
        return models
    refs = model_registry.model_refs(registry)
    by_alias: dict[str, list[str]] = {}
    for ref in refs:
        by_alias.setdefault(ref.split("/", 1)[1], []).append(ref)
    resolved: list[str] = []
    for name in models:
        if name in refs:
            candidate: str | None = name
        else:
            matches = by_alias.get(name, [])
            candidate = matches[0] if len(matches) == 1 else None
            if candidate is None:
                log.warning("модель %r из цепочки не найдена в реестре — пропущена", name)
        if candidate and candidate not in resolved:
            resolved.append(candidate)
    return resolved


async def fetch_model_chain(  # noqa: ASYNC109
    api_base: str,
    token: str,
    *,
    timeout: float = 5.0,  # noqa: ASYNC109
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Цепочка с node-token endpoint'а ``GET /api/roy/model-chain`` (только loopback/туннель)."""
    own = client is None
    http = client or httpx.AsyncClient(timeout=timeout)
    try:
        response = await http.get(
            api_base.rstrip("/") + "/api/roy/model-chain",
            headers={"Authorization": f"Bearer {token}"},
        )
        response.raise_for_status()
        data = response.json()
        return normalize_models(data.get("models") if isinstance(data, dict) else None)
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        log.warning("цепочка моделей недоступна (%s)", type(exc).__name__)
        return []
    finally:
        if own:
            await http.aclose()
