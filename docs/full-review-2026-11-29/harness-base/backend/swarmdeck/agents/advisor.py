"""Совет «продолжать ли» от JEV для цикла агента: только подсказка модели, цикл сам ничего не останавливает.

JEV — модель типизированных решений (мост `jev2api`, только loopback). Совет запрашивается, когда агент повторяет одно и то же действие;
любой сбой моста, таймаут или неуверенный ответ — «совета нет», цикл идёт как раньше. Недоверенный текст страниц в запрос не попадает:
передаются только имена действий и их ключевые аргументы."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

ADVICE = ("continue", "retry", "verify", "stop")
MIN_CONFIDENCE = 0.5
_LOOPBACK_PORTS = range(12000, 12100)
_CRITERIA = {
    "continue": "Есть непроверенные источники или новая информация: можно продолжать.",
    "retry": "Шаг упал по технической причине: можно повторить.",
    "verify": "Агент ходит по кругу: нужно проверить результат другим источником или действием.",
    "stop": "Новых фактов нет: пора завершить задачу с тем, что уже выяснено.",
}


def advisor_url(value: str) -> str:
    """Адрес моста: http, 127.0.0.1 и порт 12000–12099 (как у остальных мостов проекта)."""
    parts = urlsplit(value)
    if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.port not in _LOOPBACK_PORTS or parts.username or parts.query or parts.fragment:
        raise ValueError("адрес советника: только http://127.0.0.1:12000–12099")
    return f"http://127.0.0.1:{parts.port}"


def _clean(signature: str) -> str:
    return re.sub(r"\s+", " ", signature)[:200]


class JevAdvisor:
    def __init__(self, url: str, *, key: str = "jev", timeout: float = 5.0, client: httpx.AsyncClient | None = None) -> None:
        self._url, self._key = advisor_url(url), key
        self._client = client or httpx.AsyncClient(timeout=timeout)

    async def __call__(self, signatures: Sequence[str]) -> str | None:
        body: dict[str, Any] = {
            "model": "jev-latest",
            "state": {"recent_actions": [_clean(s) for s in signatures][-8:], "same_action_repeated": len(set(signatures[-4:])) == 1},
            "questions": {"next": {"type": "choice", "instructions": "Агент несколько раз подряд делает одно и то же. Что делать дальше?", "criteria": _CRITERIA}},
        }
        try:
            response = await self._client.post(self._url + "/v1/systemone", json=body, headers={"Authorization": f"Bearer {self._key}"})
            answer = response.json()["answers"]["next"]
            choice, confidence = answer["choice"], float(answer.get("confidence", 0))
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None  # мост недоступен или ответил не по форме: совета нет
        return choice if choice in ADVICE and confidence >= MIN_CONFIDENCE else None

    async def aclose(self) -> None:
        await self._client.aclose()
