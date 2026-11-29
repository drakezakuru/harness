"""Живая проба exact-моста малого loop: один настоящий chat-вызов, честный итог (L10-SMALL-MODEL).

`GET /v1/models` доказывает только живость адаптера (→ B49): эта проба отправляет синтетический запрос
генерации и смотрит код ответа, время и модель в ответе. Только loopback-мост; секрет живёт в памяти
вызова и не попадает в журнал/исключения. Недоступность — явный результат (`ok=False` + причина),
а не тихая подмена другой модели или маршрута.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from swarmdeck.gateway.models import Secret

PROBE_TIMEOUT = 60.0
# Reasoning-модель (deepseek-v4.1-flash) тратит бюджет на reasoning до content: при 32 токенах
# проба получала 200 с пустым content и честно метила маршрут недоступным. Запас — на reasoning + ответ.
PROBE_MAX_TOKENS = 512
_BRIDGE_PORTS = range(12000, 12100)
_PROBE_MESSAGES = [
    {"role": "system", "content": "Отвечай кратко и точно."},
    {"role": "user", "content": "Синтетическая проба моста. Ответь одним словом: работает."},
]


@dataclass(frozen=True)
class ProbeResult:
    """Итог пробы: код ответа модели, время, модель из ответа; `ok` — только 200 с непустым содержимым."""

    base_url: str
    ok: bool
    http_status: int | None
    elapsed_ms: int | None
    reported_model: str | None
    reason: str  # "ok" | "http_error" | "bad_response" | "empty_content" | "unavailable" | "not_loopback"

    def as_dict(self) -> dict:
        return {
            "base_url": self.base_url,
            "ok": self.ok,
            "http_status": self.http_status,
            "elapsed_ms": self.elapsed_ms,
            "reported_model": self.reported_model,
            "reason": self.reason,
        }


def _loopback_origin(base_url: str) -> str | None:
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port not in _BRIDGE_PORTS
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        return None
    return f"http://127.0.0.1:{port}{parts.path.rstrip('/')}"


async def probe_generation(
    base_url: str,
    *,
    model: str,
    api_key: Secret,
    read_timeout: float = PROBE_TIMEOUT,
    client: httpx.AsyncClient | None = None,
) -> ProbeResult:
    """Один POST {base_url}/chat/completions (stream=False). Редиректы не следуются, env-прокси игнорируется."""
    origin = _loopback_origin(base_url)
    if origin is None:
        return ProbeResult(base_url, False, None, None, None, "not_loopback")
    # Уникальный nonce: ledger моста держит повтор ТОГО ЖЕ тела после unknown-исхода;
    # каждая проба — новый запрос, а не replay ранее отправленного тела.
    messages = [dict(m) for m in _PROBE_MESSAGES]
    messages[-1]["content"] += f" [probe:{uuid.uuid4().hex}]"
    body = json.dumps(
        {"model": model, "messages": messages, "max_tokens": PROBE_MAX_TOKENS, "stream": False},
        ensure_ascii=False,
    ).encode("utf-8")
    own = client is None
    http = client or httpx.AsyncClient(timeout=read_timeout, follow_redirects=False, trust_env=False)
    started = time.monotonic()
    try:
        try:
            response = await http.post(
                origin + "/chat/completions",
                content=body,
                headers={"Authorization": f"Bearer {api_key.reveal()}", "Content-Type": "application/json"},
            )
        except (httpx.HTTPError, OSError):
            return ProbeResult(origin, False, None, None, None, "unavailable")
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status = response.status_code
        if not 200 <= status < 300:
            return ProbeResult(origin, False, status, elapsed_ms, None, "http_error")
        try:
            data = json.loads(response.content)
        except ValueError:
            return ProbeResult(origin, False, status, elapsed_ms, None, "bad_response")
        if not isinstance(data, dict):
            return ProbeResult(origin, False, status, elapsed_ms, None, "bad_response")
        reported = data.get("model") if isinstance(data.get("model"), str) else None
        choices = data.get("choices")
        content = None
        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
            message = choices[0].get("message")
            if isinstance(message, dict):
                content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            return ProbeResult(origin, False, status, elapsed_ms, reported, "empty_content")
        return ProbeResult(origin, True, status, elapsed_ms, reported, "ok")
    finally:
        if own:
            await http.aclose()
