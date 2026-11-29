# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opt-in телеметрия роя: короткое согласие, фиксированный список полей, свой приёмник на CHI1.

Решения владельца (МАСТЕР-РОЙ, волна 6):

* телеметрия **выключена по умолчанию**; включается только после явного согласия;
* уходят ошибки/стектрейсы, метрики узлов и задач, имена агентов/ролей, IP/имена серверов;
* **не уходят** промпты, цель задачи, код, содержимое файлов, ключи и cookie;
* приёмник — свой, на CHI1 (`swarmdeck.roy_telemetry_receiver`), данные — JSONL-файлы;
* у каждой отправки есть отложенная очередь (`roy_telemetry_spool`) с backoff, чтобы
  падение приёмника не роняло службу.

Полный список полей — `docs/планы/МАСТЕР-РОЙ/ТЕЛЕМЕТРИЯ-ПОЛЯ.md` и `FIELD_GROUPS`
(панель показывает его в экране согласия).
"""

from __future__ import annotations

import hmac
import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dontdo.guards.secrets import redact_text
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

SCHEMA_VERSION = "roy-telemetry-1"
CONSENT_VERSION = "2026-10-19-v1"
DEFAULT_ENDPOINT = "http://127.0.0.1:8099/v1/telemetry"
ENDPOINT_ENV = "SWARMDECK_TELEMETRY_ENDPOINT"
TOKEN_FILE_ENV = "SWARMDECK_TELEMETRY_TOKEN_FILE"
DEFAULT_TOKEN_FILE = "/srv/swarmdeck/secrets/telemetry-token"
INBOX_ENV = "SWARMDECK_TELEMETRY_INBOX"
DEFAULT_INBOX = "/srv/swarmdeck/data/telemetry"
MAX_EVENT_BYTES = 16 * 1024
MAX_STRING = 500
MAX_STACKTRACE = 4000
MAX_ERRORS_PER_ATTEMPT = 10
BACKOFF_BASE_SECONDS = 30
BACKOFF_MAX_SECONDS = 3600

CONSENT_TITLE = "Помочь улучшить swarmdeck?"
CONSENT_TEXT = (
    "swarmdeck может отправлять на сервер проекта ошибки и обезличенные метрики: "
    "тип ошибки, стектрейс, нагрузку сервера, имена агентов и ролей, IP и имя узла. "
    "Промпты, цели задач, код, содержимое файлов и ключи не отправляются. "
    "Телеметрия выключена, пока вы её не включите; выключить можно в любой момент."
)

FIELD_GROUPS: tuple[dict[str, Any], ...] = (
    {"group": "Идентификация", "fields": (
        {"name": "install_id", "description": "случайный id установки, не аккаунт и не пользователь"},
        {"name": "app_version", "description": "версия swarmdeck"},
        {"name": "schema_version", "description": "версия формата телеметрии"},
    )},
    {"group": "Узел", "fields": (
        {"name": "node_name", "description": "имя сервера (например, chi1)"},
        {"name": "node_ip", "description": "IP сервера роя"},
        {"name": "load1", "description": "средняя нагрузка CPU за 1 минуту"},
        {"name": "load5", "description": "средняя нагрузка CPU за 5 минут"},
        {"name": "ram_free_mb", "description": "свободная RAM, МБ"},
        {"name": "ram_total_mb", "description": "всего RAM, МБ"},
        {"name": "disk_free_gb", "description": "свободное место, ГБ"},
        {"name": "agents_running", "description": "агентов работает"},
        {"name": "agents_max", "description": "потолок агентов"},
    )},
    {"group": "Задача и агент", "fields": (
        {"name": "agent_name", "description": "имя папки/запуска агента"},
        {"name": "agent_role", "description": "роль агента (researcher, coder, …)"},
        {"name": "job_id", "description": "id задачи роя"},
        {"name": "task_id", "description": "id задачи swarmdeck"},
        {"name": "zone", "description": "зона (swarmdeck, site, game)"},
        {"name": "duration_ms", "description": "длительность шага/задачи, мс"},
        {"name": "exit_code", "description": "код выхода процесса"},
        {"name": "queue_count", "description": "сколько задач ждёт на узле"},
        {"name": "cost_usd", "description": "стоимость шага/задачи"},
    )},
    {"group": "Ошибки", "fields": (
        {"name": "error_type", "description": "класс/тип ошибки"},
        {"name": "error_message", "description": "текст ошибки без секретов, до 500 символов"},
        {"name": "stacktrace", "description": "стектрейс без секретов, до 4000 символов"},
        {"name": "test_failed_count", "description": "сколько тестов упало"},
        {"name": "kind", "description": "вид события: error, metric, task, node"},
        {"name": "at", "description": "время события UTC"},
    )},
)

ALLOWED_FIELDS = frozenset(field["name"] for group in FIELD_GROUPS for field in group["fields"])
METRIC_FIELDS = frozenset(
    {"load1", "load5", "ram_free_mb", "ram_total_mb", "disk_free_gb", "agents_running",
     "agents_max", "queue_count", "duration_ms", "exit_code", "test_failed_count", "cost_usd"}
)
KINDS = frozenset({"error", "metric", "task", "node"})


@dataclass(frozen=True)
class TelemetrySettings:
    enabled: bool
    consent_version: str | None
    consented_at: str | None
    endpoint: str
    revision: int
    updated_at: str | None

    @property
    def needs_consent(self) -> bool:
        return not self.enabled and self.consent_version != CONSENT_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "consent_version": self.consent_version,
            "consented_at": self.consented_at,
            "endpoint": self.endpoint,
            "revision": int_to_rev(self.revision),
            "updated_at": self.updated_at,
            "needs_consent": self.needs_consent,
            "consent_version_required": CONSENT_VERSION,
        }


def default_settings() -> TelemetrySettings:
    return TelemetrySettings(
        enabled=False, consent_version=None, consented_at=None,
        endpoint=os.environ.get(ENDPOINT_ENV, "").strip() or DEFAULT_ENDPOINT,
        revision=0, updated_at=None,
    )


def _row_settings(row: Any) -> TelemetrySettings:
    return TelemetrySettings(
        enabled=bool(row.enabled),
        consent_version=row.consent_version,
        consented_at=None if row.consented_at is None else format_time(row.consented_at),
        endpoint=row.endpoint or DEFAULT_ENDPOINT,
        revision=int(row.revision),
        updated_at=None if row.updated_at is None else format_time(row.updated_at),
    )


async def get_settings(session: AsyncSession) -> TelemetrySettings:
    row = (
        await session.execute(text("SELECT * FROM roy_telemetry_settings WHERE singleton_id = 1"))
    ).one_or_none()
    return default_settings() if row is None else _row_settings(row)


async def _audit(
    session: AsyncSession,
    *,
    action: str,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    actor_id: uuid.UUID,
    revision: int,
) -> None:
    """Единый аудит — если журнал уже есть (он в ядре); иначе согласие всё равно сохраняется."""
    try:
        exists = await session.scalar(text("SELECT to_regclass('public.roy_audit_log')"))
        if not exists:
            return
        await roy_audit.append_legacy(
            session,
            actor_id=actor_id,
            action=action,
            entity_type="owner_settings",
            entity_id=uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy-telemetry-settings"),
            before=dict(before),
            after=dict(after),
            revision=revision,
        )
    except Exception:  # noqa: BLE001 — аудит не должен отменять выбор владельца
        return


async def set_consent(
    session: AsyncSession,
    *,
    enabled: bool,
    consent_version: str,
    endpoint: str | None,
    expected_revision: int,
    actor_id: uuid.UUID,
) -> TelemetrySettings:
    """Сохранить выбор владельца. Включение без текущей версии согласия запрещено."""
    if not isinstance(enabled, bool):
        raise SwarmError(ErrorCode.validation_error)
    if enabled and consent_version != CONSENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    if consent_version not in ("", CONSENT_VERSION):
        raise SwarmError(ErrorCode.validation_error)
    if endpoint is not None:
        endpoint = endpoint.strip()
        if not endpoint.startswith(("http://", "https://")) or len(endpoint) > 500:
            raise SwarmError(ErrorCode.validation_error)
    if isinstance(expected_revision, bool) or expected_revision < 0:
        raise SwarmError(ErrorCode.validation_error)

    row = (
        await session.execute(
            text("SELECT * FROM roy_telemetry_settings WHERE singleton_id = 1 FOR UPDATE")
        )
    ).one_or_none()
    before = default_settings() if row is None else _row_settings(row)
    if row is not None and before.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(before.revision))
    if row is None and expected_revision not in (0,):
        raise SwarmError(ErrorCode.stale_revision, current_revision="0")

    wanted_endpoint = endpoint or before.endpoint
    wanted_version = consent_version or (before.consent_version or CONSENT_VERSION)
    if (
        before.enabled == enabled
        and (endpoint is None or endpoint == before.endpoint)
        and (before.consent_version or "") == wanted_version
    ):
        return before
    if row is None:
        result = (
            await session.execute(
                text("""
INSERT INTO roy_telemetry_settings
    (singleton_id, enabled, consent_version, consented_at, endpoint, revision, updated_at)
VALUES (1, :enabled, :consent_version, CASE WHEN :enabled THEN transaction_timestamp() ELSE NULL END,
        :endpoint, 1, transaction_timestamp())
RETURNING *
"""),
                {"enabled": enabled, "consent_version": wanted_version, "endpoint": wanted_endpoint},
            )
        ).one()
    else:
        result = (
            await session.execute(
                text("""
UPDATE roy_telemetry_settings
SET enabled = :enabled,
    consent_version = :consent_version,
    consented_at = CASE WHEN :enabled THEN transaction_timestamp() ELSE consented_at END,
    endpoint = :endpoint, revision = revision + 1, updated_at = transaction_timestamp()
WHERE singleton_id = 1
RETURNING *
"""),
                {"enabled": enabled, "consent_version": wanted_version, "endpoint": wanted_endpoint},
            )
        ).one()
    after = _row_settings(result)
    await _audit(
        session, action="roy_telemetry.changed", before=before.as_dict(), after=after.as_dict(),
        actor_id=actor_id, revision=after.revision,
    )
    return after


def _clean_string(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    cleaned, _ = redact_text(value)
    cleaned = cleaned.strip()
    return cleaned[:limit] if cleaned else None


def sanitize_event(event: Mapping[str, Any]) -> dict[str, Any]:
    """Оставить только разрешённые поля, вырезать секреты, ограничить размер."""
    if not isinstance(event, Mapping):
        raise SwarmError(ErrorCode.validation_error)
    kind = event.get("kind", "error")
    if kind not in KINDS:
        raise SwarmError(ErrorCode.validation_error)
    result: dict[str, Any] = {"kind": kind}
    for name in ALLOWED_FIELDS:
        if name == "kind" or name not in event:
            continue
        value = event[name]
        if value is None:
            continue
        if name == "stacktrace":
            text_value = _clean_string(value, MAX_STACKTRACE)
        elif name == "error_message":
            text_value = _clean_string(value, MAX_STRING)
        elif name in METRIC_FIELDS:
            if isinstance(value, bool):
                text_value = value
            elif isinstance(value, (int, float)):
                text_value = value
            else:
                try:
                    text_value = float(value)
                except (TypeError, ValueError):
                    continue
        else:
            text_value = _clean_string(value, 200)
        if text_value is not None:
            result[name] = text_value
    if len(json.dumps(result, ensure_ascii=False)) > MAX_EVENT_BYTES:
        for name in ("stacktrace", "error_message"):
            if name in result:
                result[name] = str(result[name])[:1000]
        if len(json.dumps(result, ensure_ascii=False)) > MAX_EVENT_BYTES:
            raise SwarmError(ErrorCode.payload_too_large)
    return result


def load_token(env: Mapping[str, str] | None = None) -> str | None:
    """Токен приёмника: значение из env (тесты) или файл 600; в логи/ответы не попадает."""
    source = os.environ if env is None else env
    direct = source.get("SWARMDECK_TELEMETRY_TOKEN", "").strip()
    if direct:
        return direct
    path = Path(source.get(TOKEN_FILE_ENV, "").strip() or DEFAULT_TOKEN_FILE)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


async def enqueue(session: AsyncSession, event: Mapping[str, Any]) -> int | None:
    """Поставить событие в очередь, если телеметрия включена; иначе `None`."""
    settings = await get_settings(session)
    if not settings.enabled:
        return None
    payload = sanitize_event(event)
    row = (
        await session.execute(
            text("""
INSERT INTO roy_telemetry_spool (at, kind, payload, attempts, next_attempt_at)
VALUES (transaction_timestamp(), :kind, CAST(:payload AS jsonb), 0, transaction_timestamp())
RETURNING id
"""),
            {"kind": payload["kind"], "payload": json.dumps(payload, ensure_ascii=False)},
        )
    ).one()
    return int(row.id)


async def _due(session: AsyncSession, now: datetime, limit: int) -> list[Any]:
    return list(
        (
            await session.execute(
                text("""
SELECT id, payload, attempts
FROM roy_telemetry_spool
WHERE sent_at IS NULL AND next_attempt_at <= :now
ORDER BY id
LIMIT :limit
FOR UPDATE SKIP LOCKED
"""),
                {"now": now, "limit": limit},
            )
        ).all()
    )


def _telemetry_batch(install_id: str, events: list[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "install_id": install_id,
        "sent_at": format_time(datetime.now(UTC)),
        "events": events,
    }


async def drain(
    session: AsyncSession,
    *,
    client: httpx.AsyncClient | None = None,
    now: datetime | None = None,
    limit: int = 100,
    endpoint: str | None = None,
    token: str | None = None,
    install_id: str | None = None,
) -> dict[str, Any]:
    """Отправить накопленное; ошибки не пробрасываются — только backoff и счётчики."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    settings = await get_settings(session)
    if not settings.enabled:
        return {"sent": 0, "failed": 0, "skipped": "disabled"}
    target = endpoint or settings.endpoint or os.environ.get(ENDPOINT_ENV, "").strip() or DEFAULT_ENDPOINT
    secret = token or load_token()
    if not secret:
        return {"sent": 0, "failed": 0, "skipped": "token_missing"}
    rows = await _due(session, current, limit)
    if not rows:
        return {"sent": 0, "failed": 0}
    if install_id is None:
        install_id = await session.scalar(text("SELECT system_id::text FROM system_control WHERE id = 1"))
    install_id = install_id or "unknown"
    body = _telemetry_batch(str(install_id), [row.payload for row in rows])

    own_client = client is None
    http = client or httpx.AsyncClient(timeout=10.0)
    sent = failed = 0
    try:
        try:
            response = await http.post(
                target, json=body, headers={"Authorization": f"Bearer {secret}"}
            )
            ok = 200 <= response.status_code < 300
            status = response.status_code
        except Exception as exc:  # noqa: BLE001 — сеть не должна ронять вызывающего
            ok = False
            status = type(exc).__name__
        for row in rows:
            if ok:
                await session.execute(
                    text("UPDATE roy_telemetry_spool SET sent_at = transaction_timestamp(), last_error = NULL WHERE id = :id"),
                    {"id": row.id},
                )
                sent += 1
            else:
                attempts = int(row.attempts) + 1
                delay = min(BACKOFF_BASE_SECONDS * (2 ** min(attempts, 10)), BACKOFF_MAX_SECONDS)
                await session.execute(
                    text("""
UPDATE roy_telemetry_spool
SET attempts = :attempts, next_attempt_at = :next_attempt_at, last_error = :last_error
WHERE id = :id
"""),
                    {
                        "id": row.id, "attempts": attempts,
                        "next_attempt_at": current + timedelta(seconds=delay),
                        "last_error": f"http_{status}" if isinstance(status, int) else str(status)[:80],
                    },
                )
                failed += 1
    finally:
        if own_client:
            await http.aclose()
    return {"sent": sent, "failed": failed, "status": status if not ok else 200}


def consent_view(settings: TelemetrySettings) -> dict[str, Any]:
    return {
        **settings.as_dict(),
        "title": CONSENT_TITLE,
        "text": CONSENT_TEXT,
        "field_groups": list(FIELD_GROUPS),
        "doc_path": "docs/планы/МАСТЕР-РОЙ/ТЕЛЕМЕТРИЯ-ПОЛЯ.md",
        "never_sent": ["промпты", "цели задач", "код", "содержимое файлов", "ключи и cookie"],
    }


def constant_time_token(expected: str, supplied: str) -> bool:
    return hmac.compare_digest(expected.encode("utf-8"), supplied.encode("utf-8"))