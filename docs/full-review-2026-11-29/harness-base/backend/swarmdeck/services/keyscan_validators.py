"""P38: валидаторы ключей для keyscan — встраиваемые, без отдельного сервиса.

Решение владельца 2026-10-19 (вопрос 38): роль ``key_validator`` отдельным
сервисом не нужна, новые проверки живут внутри keyscan. Этот модуль — переносимая
реализация пяти провайдеров; сканер может вызвать ``validate_key`` напрямую или
передать свой HTTP-клиент (``httpx.AsyncClient``) с общими лимитами/прокси.

Контракт результата совпадает со статусами журнала keyscan (``findings.jsonl``):
``live``, ``live-limited``, ``no-funds``, ``live-unprobed``, ``dead``, ``unknown``.
Сырой ключ не попадает ни в результат, ни в лог; для журнала есть ``mask_key``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

STATUSES = ("live", "live-limited", "no-funds", "live-unprobed", "dead", "unknown")


@dataclass(frozen=True)
class ProviderProbe:
    """Как проверить ключ провайдера: запрос без тела, только чтение аккаунта/моделей."""

    provider: str
    method: str
    url: str
    header: str
    prefix: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()

    def headers(self, key: str) -> dict[str, str]:
        value = f"{self.prefix}{key}" if self.header.lower() == "authorization" else key
        return {self.header: value, **dict(self.extra_headers)}


# Порядок и имена — как в задании. Адреса — официальные «кто я / список моделей»:
# они дешёвые, не тратят токены и не создают объектов.
PROBES: dict[str, ProviderProbe] = {
    "huggingface": ProviderProbe(
        "huggingface", "GET", "https://huggingface.co/api/whoami-v2", "Authorization", "Bearer "
    ),
    "elevenlabs": ProviderProbe(
        "elevenlabs", "GET", "https://api.elevenlabs.io/v1/user", "xi-api-key"
    ),
    "anthropic": ProviderProbe(
        "anthropic",
        "GET",
        "https://api.anthropic.com/v1/models",
        "x-api-key",
        extra_headers=(("anthropic-version", "2023-06-01"),),
    ),
    "cohere": ProviderProbe(
        "cohere", "GET", "https://api.cohere.com/v1/models", "Authorization", "Bearer "
    ),
    "replicate": ProviderProbe(
        "replicate", "GET", "https://api.replicate.com/v1/account", "Authorization", "Bearer "
    ),
}


@dataclass(frozen=True)
class KeyProbeResult:
    """Итог проверки: только статус и машиночитаемая причина, без тела ответа."""

    provider: str
    status: str
    http_status: int | None
    reason: str

    def as_finding(self, *, ts: str, masked: str, sha256: str, source: str) -> dict[str, Any]:
        return {
            "ts": ts,
            "provider": self.provider,
            "masked": masked,
            "sha256": sha256,
            "valid": self.status,
            "source": source,
        }


def mask_key(key: str) -> str:
    """Маска для журнала: первые/последние 4 символа, середина не восстанавливается."""
    if len(key) <= 8:
        return "…"
    return f"{key[:4]}…{key[-4:]}"


def classify_http(status: int) -> tuple[str, str]:
    """HTTP-код → статус keyscan. 401/403 — мёртв, 402 — жив без средств, 429 — лимит."""
    if 200 <= status < 300:
        return "live", "ok"
    if status in (401, 403):
        return "dead", "unauthorized"
    if status == 402:
        return "no-funds", "payment_required"
    if status == 429:
        return "live-limited", "rate_limited"
    if status in (400, 404, 405, 422):
        # Ключ дошёл до провайдера, но проба не подходит (роут/параметры).
        return "live-unprobed", "probe_mismatch"
    if 500 <= status < 600:
        return "unknown", "provider_error"
    return "unknown", f"http_{status}"


def probe_for(provider: str) -> ProviderProbe:
    probe = PROBES.get(provider.strip().lower())
    if probe is None:
        raise ValueError(f"нет валидатора для провайдера: {provider[:40]}")
    return probe


async def validate_key(  # noqa: ASYNC109
    provider: str,
    key: str,
    *,
    client: httpx.AsyncClient | None = None,
    timeout: float = 10.0,  # noqa: ASYNC109
) -> KeyProbeResult:
    """Проверяет один ключ. Исключения сети не выходят наружу — статус ``unknown``.

    ``client`` можно передать из сканера (общие лимиты/прокси); без него создаётся
    короткоживущий клиент. Тело ответа не читается, редиректы запрещены.
    """
    probe = probe_for(provider)
    if not isinstance(key, str) or not key.strip():
        return KeyProbeResult(probe.provider, "dead", None, "empty_key")
    own = client is None
    http = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    try:
        # stream: тело ответа не нужно, а чужой endpoint не должен заставлять нас его качать.
        # follow_redirects=False: ключ не уходит на хост из Location (B4/B50).
        async with http.stream(
            probe.method,
            probe.url,
            headers=probe.headers(key.strip()),
            follow_redirects=False,
        ) as response:
            status, reason = classify_http(response.status_code)
            http_status = response.status_code
    except httpx.HTTPError:
        return KeyProbeResult(probe.provider, "unknown", None, "network_error")
    finally:
        if own:
            await http.aclose()
    return KeyProbeResult(probe.provider, status, http_status, reason)


async def validate_key_own_client(  # noqa: ASYNC109
    provider: str,
    key: str,
    *,
    timeout: float = 10.0,  # noqa: ASYNC109
) -> KeyProbeResult:
    """Удобная обёртка для сканера: свой короткоживущий клиент на одну проверку."""
    return await validate_key(provider, key, timeout=timeout)


def validators() -> dict[str, ProviderProbe]:
    """Реестр для встраивания: имя провайдера → описание пробы (без секретов)."""
    return dict(PROBES)
