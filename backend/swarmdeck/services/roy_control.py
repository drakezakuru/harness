"""roy_control: данные и действия панели волны 3 (монитор, очередь, настройки, аудит).

Модуль сознательно не создаёт собственных миграций: он читает таблицы роя волны 1
(`roy_nodes`, `roy_node_metrics`, `roy_job_specs`, `roy_agent_events`) и существующие
`tasks`, `agent_registry`, `audit_log`. Если миграция 0068 ещё не применена, чтение
деградирует предсказуемо: монитор показывает один локальный узел из `resource_metrics`,
очередь строится по `tasks`, запись настроек отвечает `dependency_unavailable`.

Все записи проходят проверку read-only (решение владельца 107): при активной миграции
панель только читает, а сервер отклоняет изменения кодом `state_conflict`.
"""

from __future__ import annotations

import base64
import json
import os
import signal
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import agent_registry, model_registry
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

SCREENS = ("monitor", "queue", "settings", "audit")
COST_ENFORCEMENT_FLAG = "cost_enforcement"
FEATURE_KEYS = (*SCREENS, COST_ENFORCEMENT_FLAG)
ACTIVE_AGENT_STATUSES = ("queued", "running", "stopping")
QUEUE_STATES = ("queued", "starting", "running", "waiting", "paused")
TERMINAL_STATES = ("done", "failed", "cancelled")
AUDIT_PAGE_LIMIT = 200

# Запасная цепочка, пока реестра моделей нет. Рабочая цепочка — `roy_settings.models`, и при
# сохранении она проверяется по реестру: только полные имена `провайдер/алиас` существующих моделей.
DEFAULT_MODELS = (
    "zb/sonnet-5.5",
    "ds/deepseek-v4.1-flash-1017",
    "ds/kimi-k3",
)

DEFAULT_SETTINGS: dict[str, Any] = {
    "budget_limit_usd": 100.0,
    "budget_window_hours": 24,
    "max_agents": None,
    "max_agents_hard_cap": 3,
    "ram_min_free_mb": 2048,
    "cpu_max_load1": 3.0,
    "disk_min_free_gb": 20.0,
    "models": list(DEFAULT_MODELS),
    "storage_hot_days": 30,
    "archive_enabled": True,
    "home_retention_days": 7,
    "log_max_mb": 100,
    "log_files": 3,
    "telemetry_enabled": False,
    "telemetry_endpoint": None,
    "role_permissions": {
        "owner": ["*"],
        "operator": ["pause", "stop", "restart", "jobs", "nodes", "settings", "keys"],
    },
}

_NODE_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/node/local")
_SETTINGS_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/settings")
_FLAGS_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/roy/panel/features")
_READ_ONLY_ENV = "SWARMDECK_READ_ONLY"
_READ_ONLY_REASON_ENV = "SWARMDECK_READ_ONLY_REASON"
_SCREENS_ENV = "SWARMDECK_ROY_SCREENS"
_NODE_NAME_ENV = "SWARMDECK_NODE_NAME"
_NODE_HOST_ENV = "SWARMDECK_NODE_HOST"
_NODE_RAM_MB_ENV = "SWARMDECK_NODE_RAM_MB"
_NODE_MAX_AGENTS_ENV = "SWARMDECK_NODE_MAX_AGENTS"


# ---------------------------------------------------------------------------
# Вспомогательное


async def _has_table(session: AsyncSession, name: str) -> bool:
    """Наличие таблицы без исключения: `to_regclass` не прерывает транзакцию."""
    return bool(await session.scalar(text("SELECT to_regclass(:name)"), {"name": f"public.{name}"}))


def _time(value: datetime | None) -> str | None:
    return None if value is None else format_time(value)


def _env_flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, *, minimum: int = 1, maximum: int = 4096) -> int:
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if minimum <= value <= maximum else default


def _screen_defaults() -> dict[str, bool]:
    raw = os.environ.get(_SCREENS_ENV)
    if raw is None:
        return dict.fromkeys(FEATURE_KEYS, True)
    enabled = {part.strip() for part in raw.split(",") if part.strip()}
    return {screen: screen in enabled for screen in FEATURE_KEYS}


# ---------------------------------------------------------------------------
# Read-only и feature flags


async def read_only_status(session: AsyncSession) -> dict[str, Any]:
    """Автоматический read-only на время миграций (решение 107).

    Источники: env-переключатель (аварийный) и строка `roy_control_state`.
    Недоступное состояние БД считается read-only: новые эффекты запрещены.
    """
    env_active = _env_flag(os.environ.get(_READ_ONLY_ENV))
    try:
        has_state = await _has_table(session, "roy_control_state")
        if has_state:
            row = (
                await session.execute(
                    text(
                        "SELECT read_only, reason, changed_at FROM roy_control_state "
                        "WHERE singleton_id = 1"
                    )
                )
            ).one_or_none()
            if row is not None and row.read_only:
                return {
                    "active": True,
                    "reason": env_active
                    and os.environ.get(_READ_ONLY_REASON_ENV)
                    or row.reason
                    or "идёт миграция схемы",
                    "since": _time(row.changed_at),
                    "source": "database",
                }
    except Exception:  # noqa: BLE001 — при недоступном состоянии безопаснее запретить запись
        return {
            "active": True,
            "reason": "состояние БД недоступно: запись запрещена до восстановления связи",
            "since": None,
            "source": "fail_closed",
        }
    if env_active:
        return {
            "active": True,
            "reason": os.environ.get(_READ_ONLY_REASON_ENV) or "read-only включён конфигурацией",
            "since": None,
            "source": "environment",
        }
    try:
        migrating = await session.scalar(
            text(
                """
SELECT EXISTS (
    SELECT 1 FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid() AND state <> 'idle'
      AND query ~* '^\\s*(ALTER|CREATE|DROP|TRUNCATE|COMMENT)\\s'
)
"""
            )
        )
    except Exception:  # noqa: BLE001 — нет прав на pg_stat_activity: маркер и env остаются источниками
        migrating = False
    if migrating:
        return {
            "active": True,
            "reason": "идёт миграция схемы (DDL в PostgreSQL)",
            "since": None,
            "source": "migration",
        }
    return {"active": False, "reason": None, "since": None, "source": "none"}


async def ensure_writable(session: AsyncSession) -> None:
    status = await read_only_status(session)
    if status["active"]:
        raise SwarmError(
            ErrorCode.state_conflict,
            message=f"Панель в режиме только чтения: {status['reason']}.",
        )


async def get_feature_flags(session: AsyncSession) -> dict[str, Any]:
    defaults = _screen_defaults()
    if await _has_table(session, "roy_feature_flags"):
        rows = (
            await session.execute(
                text(
                    "SELECT screen, enabled, revision, updated_at FROM roy_feature_flags "
                    "ORDER BY screen"
                )
            )
        ).all()
        if rows:
            flags = dict(defaults)
            for row in rows:
                if row.screen in FEATURE_KEYS:
                    flags[row.screen] = bool(row.enabled)
            return {
                "schema_version": "0.2",
                "revision": int_to_rev(max(int(row.revision) for row in rows)),
                "updated_at": _time(max(row.updated_at for row in rows)),
                "flags": flags,
                "source": "database",
            }
    return {
        "schema_version": "0.2",
        "revision": "0",
        "updated_at": None,
        "flags": defaults,
        "source": "defaults",
    }


def validate_flags(value: Any) -> dict[str, bool]:
    if not isinstance(value, dict) or set(value) not in (set(SCREENS), set(FEATURE_KEYS)):
        raise SwarmError(ErrorCode.validation_error)
    if any(type(flag) is not bool for flag in value.values()):
        raise SwarmError(ErrorCode.validation_error)
    return {screen: bool(value[screen]) for screen in value}


async def set_feature_flags(
    session: AsyncSession,
    flags: dict[str, bool],
    *,
    expected_revision: str,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    await ensure_writable(session)
    if not await _has_table(session, "roy_feature_flags"):
        raise SwarmError(
            ErrorCode.dependency_unavailable,
            message="Флаги экранов требуют миграции roy_feature_flags.",
        )
    wanted = validate_flags(flags)
    current = await get_feature_flags(session)
    if current["revision"] != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=current["revision"])
    next_revision = int(current["revision"]) + 1
    for screen, enabled in wanted.items():
        await session.execute(
            text(
                """
INSERT INTO roy_feature_flags (screen, enabled, revision, updated_by, updated_at)
VALUES (:screen, :enabled, :revision, :actor_id, transaction_timestamp())
ON CONFLICT (screen) DO UPDATE
SET enabled = EXCLUDED.enabled, revision = EXCLUDED.revision,
    updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at
"""
            ),
            {
                "screen": screen,
                "enabled": enabled,
                "revision": next_revision,
                "actor_id": actor_id,
            },
        )
    await _audit(
        session,
        actor_id=actor_id,
        action="roy.features.changed",
        entity_type="roy_panel",
        entity_id=_FLAGS_ID,
        before=current["flags"],
        after=wanted,
        revision=next_revision,
    )
    return await get_feature_flags(session)


# ---------------------------------------------------------------------------
# Настройки панели


def validate_settings(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SwarmError(ErrorCode.validation_error)

    def number(key: str, *, low: float, high: float, integer: bool) -> float | int:
        raw = value[key]
        if type(raw) not in (int, float) or not low <= raw <= high:
            raise SwarmError(ErrorCode.validation_error)
        return int(raw) if integer else float(raw)

    def optional_int(key: str, *, low: int, high: int) -> int | None:
        raw = value[key]
        if raw is None:
            return None
        if type(raw) is not int or not low <= raw <= high:
            raise SwarmError(ErrorCode.validation_error)
        return raw

    models = value["models"]
    if (
        not isinstance(models, list)
        or not models
        or any(not isinstance(item, str) or not item.strip() or len(item) > 200 for item in models)
    ):
        raise SwarmError(ErrorCode.validation_error)
    unknown = model_registry.unknown_models([item.strip() for item in models], model_registry.load_registry())
    if unknown:
        raise SwarmError(
            ErrorCode.validation_error,
            field_errors=[FieldError(field="models", code="unknown_model")],
        )
    endpoint = value["telemetry_endpoint"]
    if endpoint is not None and (
        not isinstance(endpoint, str) or not endpoint.startswith("http") or len(endpoint) > 500
    ):
        raise SwarmError(ErrorCode.validation_error)
    roles = value["role_permissions"]
    if not isinstance(roles, dict) or set(roles) != {"owner", "operator"}:
        raise SwarmError(ErrorCode.validation_error)
    for permissions in roles.values():
        if not isinstance(permissions, list) or any(
            not isinstance(item, str) or len(item) > 64 for item in permissions
        ):
            raise SwarmError(ErrorCode.validation_error)
    if type(value["archive_enabled"]) is not bool or type(value["telemetry_enabled"]) is not bool:
        raise SwarmError(ErrorCode.validation_error)
    return {
        "budget_limit_usd": number("budget_limit_usd", low=0, high=100_000, integer=False),
        "budget_window_hours": number("budget_window_hours", low=1, high=720, integer=True),
        "max_agents": optional_int("max_agents", low=1, high=64),
        "max_agents_hard_cap": number("max_agents_hard_cap", low=1, high=64, integer=True),
        "ram_min_free_mb": number("ram_min_free_mb", low=256, high=1_048_576, integer=True),
        "cpu_max_load1": number("cpu_max_load1", low=0.1, high=64, integer=False),
        "disk_min_free_gb": number("disk_min_free_gb", low=1, high=100_000, integer=False),
        "models": [item.strip() for item in models],
        "storage_hot_days": number("storage_hot_days", low=1, high=3650, integer=True),
        "archive_enabled": value["archive_enabled"],
        "home_retention_days": number("home_retention_days", low=1, high=365, integer=True),
        "log_max_mb": number("log_max_mb", low=1, high=10_240, integer=True),
        "log_files": number("log_files", low=1, high=50, integer=True),
        "telemetry_enabled": value["telemetry_enabled"],
        "telemetry_endpoint": None if endpoint is None else endpoint.strip(),
        "role_permissions": {
            "owner": [str(item) for item in roles["owner"]],
            "operator": [str(item) for item in roles["operator"]],
        },
    }


async def get_settings(session: AsyncSession) -> dict[str, Any]:
    defaults = dict(DEFAULT_SETTINGS)
    if await _has_table(session, "roy_settings"):
        row = (
            await session.execute(
                text(
                    """
SELECT revision, budget_limit_usd, budget_window_hours, max_agents, max_agents_hard_cap,
       ram_min_free_mb, cpu_max_load1, disk_min_free_gb, models, storage_hot_days,
       archive_enabled, home_retention_days, log_max_mb, log_files,
       telemetry_enabled, telemetry_endpoint, role_permissions, updated_at
FROM roy_settings WHERE singleton_id = 1
"""
                )
            )
        ).one_or_none()
        if row is not None:
            item = dict(row._mapping)
            item["budget_limit_usd"] = float(item["budget_limit_usd"])
            item["cpu_max_load1"] = float(item["cpu_max_load1"])
            item["disk_min_free_gb"] = float(item["disk_min_free_gb"])
            return {
                "schema_version": "0.2",
                **item,
                "revision": int_to_rev(int(item.pop("revision"))),
                "updated_at": _time(item.pop("updated_at")),
                "persisted": True,
            }
    return {
        "schema_version": "0.2",
        **defaults,
        "revision": "0",
        "updated_at": None,
        "persisted": False,
    }


async def set_settings(
    session: AsyncSession,
    value: Any,
    *,
    expected_revision: str,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    await ensure_writable(session)
    if not await _has_table(session, "roy_settings"):
        raise SwarmError(
            ErrorCode.dependency_unavailable,
            message="Настройки роя требуют миграции roy_settings.",
        )
    wanted = validate_settings(value)
    current = await get_settings(session)
    if current["revision"] != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=current["revision"])
    next_revision = int(current["revision"]) + 1
    await session.execute(
        text("INSERT INTO roy_settings (singleton_id) VALUES (1) ON CONFLICT DO NOTHING")
    )
    await session.execute(
        text(
            """
UPDATE roy_settings SET
    budget_limit_usd = :budget_limit_usd,
    budget_window_hours = :budget_window_hours,
    max_agents = :max_agents,
    max_agents_hard_cap = :max_agents_hard_cap,
    ram_min_free_mb = :ram_min_free_mb,
    cpu_max_load1 = :cpu_max_load1,
    disk_min_free_gb = :disk_min_free_gb,
    models = CAST(:models AS jsonb),
    storage_hot_days = :storage_hot_days,
    archive_enabled = :archive_enabled,
    home_retention_days = :home_retention_days,
    log_max_mb = :log_max_mb,
    log_files = :log_files,
    telemetry_enabled = :telemetry_enabled,
    telemetry_endpoint = :telemetry_endpoint,
    role_permissions = CAST(:role_permissions AS jsonb),
    revision = :revision, updated_by = :actor_id, updated_at = transaction_timestamp()
WHERE singleton_id = 1
"""
        ),
        {
            **{
                key: item
                for key, item in wanted.items()
                if key not in ("models", "role_permissions")
            },
            "models": json.dumps(wanted["models"]),
            "role_permissions": json.dumps(wanted["role_permissions"]),
            "revision": next_revision,
            "actor_id": actor_id,
        },
    )
    await _audit(
        session,
        actor_id=actor_id,
        action="roy.settings.changed",
        entity_type="roy_panel",
        entity_id=_SETTINGS_ID,
        before={key: current.get(key) for key in wanted},
        after=wanted,
        revision=next_revision,
    )
    return await get_settings(session)


# ---------------------------------------------------------------------------
# Узлы и очередь


async def _queue_depth(session: AsyncSession, node_id: uuid.UUID | None = None) -> int:
    if await _has_table(session, "roy_job_specs"):
        row = (
            await session.execute(
                text(
                    """
SELECT count(*) FROM tasks t
LEFT JOIN roy_job_specs s ON s.task_id = t.id
WHERE t.state = 'queued' AND (CAST(:node_id AS uuid) IS NULL OR s.node_pin = CAST(:node_id AS uuid))
"""
                ),
                {"node_id": None if node_id is None else str(node_id)},
            )
        ).scalar_one()
        return int(row)
    row = (
        await session.execute(
            text("SELECT count(*) FROM tasks WHERE state = 'queued'"),
        )
    ).scalar_one()
    return int(row)


async def _local_node(session: AsyncSession) -> dict[str, Any]:
    """Резервный узел до миграции 0068: ресурсы берём из `resource_metrics`."""
    name = os.environ.get(_NODE_NAME_ENV) or "chi1"
    host = os.environ.get(_NODE_HOST_ENV) or "127.0.0.1"
    ram_total = _env_int(_NODE_RAM_MB_ENV, 8192, minimum=256, maximum=4_194_304)
    max_agents = _env_int(_NODE_MAX_AGENTS_ENV, 2, minimum=1, maximum=64)
    metrics: dict[str, Any] = {
        "load1": None,
        "load5": None,
        "ram_free_mb": None,
        "ram_total_mb": ram_total,
        "disk_free_gb": None,
        "agents_running": 0,
        "agents_max": max_agents,
        "measured_at": None,
    }
    if await _has_table(session, "resource_metrics"):
        row = (
            await session.execute(
                text(
                    "SELECT measured_at, ram_free_bytes, cpu_free_millicores, disk_free_bytes "
                    "FROM resource_metrics WHERE id = 1"
                )
            )
        ).one_or_none()
        if row is not None:
            metrics.update(
                {
                    "ram_free_mb": None
                    if row.ram_free_bytes is None
                    else int(row.ram_free_bytes // (1024 * 1024)),
                    "disk_free_gb": None
                    if row.disk_free_bytes is None
                    else round(float(row.disk_free_bytes) / (1024**3), 1),
                    "measured_at": _time(row.measured_at),
                }
            )
            if row.measured_at is not None:
                age = datetime.now(UTC) - row.measured_at
                metrics["online"] = age <= timedelta(seconds=120)
    agents = await session.execute(
        text("SELECT count(*) FROM agent_registry WHERE status = ANY(:states)"),
        {"states": list(ACTIVE_AGENT_STATUSES)},
    )
    metrics["agents_running"] = int(agents.scalar_one())
    return {
        "node_id": str(_NODE_ID),
        "name": name,
        "host": host,
        "roles": ["swarmdeck"],
        "max_agents": max_agents,
        "enabled": True,
        "online": bool(metrics.pop("online", False)),
        "queue_depth": await _queue_depth(session),
        "metrics": metrics,
        "source": "fallback",
    }


async def list_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    if not await _has_table(session, "roy_nodes"):
        return [await _local_node(session)]
    rows = (
        await session.execute(
            text(
                """
SELECT n.node_id, n.name, n.host, n.roles, n.max_agents, n.enabled,
       m.load1, m.load5, m.ram_free_mb, m.ram_total_mb, m.disk_free_gb,
       m.agents_running, m.agents_max, m.at
FROM roy_nodes n
LEFT JOIN LATERAL (
    SELECT load1, load5, ram_free_mb, ram_total_mb, disk_free_gb, agents_running, agents_max, at
    FROM roy_node_metrics WHERE node_id = n.node_id ORDER BY at DESC LIMIT 1
) m ON true
ORDER BY n.name
"""
            )
        )
    ).all()
    items: list[dict[str, Any]] = []
    for row in rows:
        measured_at = row.at
        online = measured_at is not None and datetime.now(UTC) - measured_at <= timedelta(
            seconds=120
        )
        items.append(
            {
                "node_id": str(row.node_id),
                "name": row.name,
                "host": row.host,
                "roles": list(row.roles or []),
                "max_agents": int(row.max_agents),
                "enabled": bool(row.enabled),
                "online": online,
                "queue_depth": await _queue_depth(session, row.node_id),
                "metrics": {
                    "load1": None if row.load1 is None else float(row.load1),
                    "load5": None if row.load5 is None else float(row.load5),
                    "ram_free_mb": row.ram_free_mb,
                    "ram_total_mb": row.ram_total_mb,
                    "disk_free_gb": None if row.disk_free_gb is None else float(row.disk_free_gb),
                    "agents_running": row.agents_running,
                    "agents_max": row.agents_max,
                    "measured_at": _time(measured_at),
                },
                "source": "database",
            }
        )
    return items


def _slot_available(node: dict[str, Any]) -> bool:
    if not node["enabled"] or not node["online"]:
        return False
    metrics = node["metrics"]
    running = metrics.get("agents_running")
    limit = metrics.get("agents_max") or node["max_agents"]
    return running is None or int(running) < int(limit)


def queue_reason(
    job: dict[str, Any],
    nodes: list[dict[str, Any]],
    busy_zones: dict[str, str],
) -> str | None:
    """Почему задача ещё не взята (решение владельца 38/45, экран очереди)."""
    state = job["state"]
    if state == "paused":
        return "пауза владельца"
    if state == "waiting":
        return "ждёт ответа владельца"
    if state in {"starting", "running"}:
        return None
    if state == "failed":
        return job.get("result_reason") or "задача упала: смотрите отчёт"
    if state == "done":
        return "завершена"
    if state == "cancelled":
        return "отменена"
    if not any(node["enabled"] for node in nodes):
        return "нет включённых узлов"
    zone = job.get("zone")
    if zone and zone in busy_zones:
        return f"зона занята: {busy_zones[zone]}"
    if not any(
        _slot_available(node)
        and (not zone or zone in node["roles"] or "swarmdeck" in node["roles"])
        for node in nodes
    ):
        return "нет узла со свободным слотом"
    requires = job.get("requires") or {}
    if isinstance(requires, dict) and requires:
        ram = requires.get("ram_mb")
        if ram is not None:
            fits = [
                node
                for node in nodes
                if _slot_available(node)
                and (
                    node["metrics"].get("ram_free_mb") is None
                    or node["metrics"]["ram_free_mb"] >= ram
                )
            ]
            if not fits:
                return f"не хватает RAM: нужно {ram} МБ"
    return "ждёт планировщика"


async def _busy_zones(session: AsyncSession) -> dict[str, str]:
    """Одна зона — один агент (решение 45): берём зоны запущенных задач."""
    if not await _has_table(session, "roy_job_specs"):
        return {}
    rows = (
        await session.execute(
            text(
                """
SELECT s.zone, coalesce(a.name, t.role) AS holder
FROM tasks t
JOIN roy_job_specs s ON s.task_id = t.id
LEFT JOIN agent_registry a ON a.task_id = t.id AND a.status IN ('queued','running','stopping')
WHERE t.state IN ('starting','running')
"""
            )
        )
    ).all()
    return {row.zone: row.holder for row in rows if row.zone}


async def list_jobs(
    session: AsyncSession,
    *,
    state: str | None = None,
    zone: str | None = None,
    node: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    offset = 0
    if cursor:
        try:
            offset = int(base64.urlsafe_b64decode(cursor.encode()).decode())
        except (ValueError, UnicodeDecodeError):
            raise SwarmError(ErrorCode.cursor_expired, current_revision="0") from None
    limit = max(1, min(limit, 200))
    has_specs = await _has_table(session, "roy_job_specs")
    spec_columns = (
        "s.zone, s.role AS spec_role, s.model, s.bridge, s.budget_limit, s.requires, s.node_pin"
        if has_specs
        else "NULL::text AS zone, NULL::text AS spec_role, NULL::text AS model, NULL::text AS bridge, "
        "NULL::numeric AS budget_limit, '{}'::jsonb AS requires, NULL::uuid AS node_pin"
    )
    join = "LEFT JOIN roy_job_specs s ON s.task_id = t.id" if has_specs else ""
    conditions = ["t.state = ANY(:states)"]
    params: dict[str, Any] = {
        "states": list(QUEUE_STATES + TERMINAL_STATES),
        "limit": limit + 1,
        "offset": offset,
    }
    if state:
        conditions = ["t.state = :state"]
        params["state"] = state
    if zone and has_specs:
        conditions.append("s.zone = :zone")
        params["zone"] = zone
    if node and has_specs:
        conditions.append("s.node_pin = CAST(:node AS uuid)")
        params["node"] = node
    where = " AND ".join(conditions)
    rows = (
        await session.execute(
            text(
                f"""
SELECT t.id, t.role, t.state, t.priority, t.goal, t.revision, t.created_at, t.updated_at,
       t.result, t.retry_of, {spec_columns}
FROM tasks t
{join}
WHERE {where}
ORDER BY CASE t.state WHEN 'queued' THEN 0 WHEN 'starting' THEN 1 WHEN 'running' THEN 2 ELSE 3 END,
         t.priority DESC, t.created_at ASC, t.id ASC
LIMIT :limit OFFSET :offset
"""
            ),
            params,
        )
    ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    nodes = await list_nodes(session)
    busy = await _busy_zones(session)
    items: list[dict[str, Any]] = []
    for row in rows:
        result = row.result or {}
        requires = row.requires or {}
        item = {
            "job_id": str(row.id),
            "task_id": str(row.id),
            "title": (row.goal or "").strip().splitlines()[0][:160],
            "prompt": row.goal,
            "zone": row.zone or "swarmdeck",
            "role": row.spec_role or row.role,
            "model": row.model,
            "bridge": row.bridge,
            "budget_limit": None if row.budget_limit is None else str(row.budget_limit),
            "requires": requires if isinstance(requires, dict) else {},
            "node_pin": None if row.node_pin is None else str(row.node_pin),
            "state": row.state,
            "priority": int(row.priority),
            "revision": int_to_rev(row.revision),
            "enqueued_at": _time(row.created_at),
            "updated_at": _time(row.updated_at),
            "retry_of": None if row.retry_of is None else str(row.retry_of),
            "result": result if isinstance(result, dict) else None,
            "result_reason": result.get("reason") if isinstance(result, dict) else None,
        }
        item["reason"] = queue_reason(item, nodes, busy)
        items.append(item)
    next_cursor = base64.urlsafe_b64encode(str(offset + limit).encode()).decode() if more else None
    return {"schema_version": "0.2", "items": items, "next_cursor": next_cursor}


async def queue_summary(session: AsyncSession) -> dict[str, Any]:
    rows = (
        await session.execute(
            text("SELECT state, count(*) AS n FROM tasks GROUP BY state"),
        )
    ).all()
    counts = {row.state: int(row.n) for row in rows}
    return {
        "counts": {state: counts.get(state, 0) for state in (*QUEUE_STATES, *TERMINAL_STATES)},
        "queued": counts.get("queued", 0),
        "running": counts.get("running", 0),
        "paused": counts.get("paused", 0),
        "failed": counts.get("failed", 0),
    }


# ---------------------------------------------------------------------------
# Агенты


_PAUSED: dict[str, datetime] = {}


def _pid_workdir(pid: int, *, proc_root: str = "/proc") -> str | None:
    try:
        return os.readlink(f"{proc_root}/{pid}/cwd")
    except OSError:
        return None


async def list_agents(session: AsyncSession) -> list[dict[str, Any]]:
    """Агенты реестра + режим «мышления» для карточки.

    Режим берём по роли задачи (`roy_job_specs.role`), а не по роли записи реестра:
    лаунчер пишет туда ROY_ROLE (по умолчанию `coder`), и карточка показывала бы не то,
    с чем агент реально запущен.
    """
    agents = await agent_registry.list_agents(session)
    paused_rows: set[str] = set()
    if await _has_table(session, "roy_agent_controls"):
        paused_rows = set(
            await session.scalars(
                text("SELECT CAST(agent_id AS text) FROM roy_agent_controls WHERE paused")
            )
        )
    # Импорт локальный: `agent_model_settings` тянет события и аудит — рою они не нужны.
    from swarmdeck.services import agent_model_settings

    efforts = await agent_model_settings.reasoning_effort_map(session)
    task_ids: list[uuid.UUID] = []
    for agent in agents:
        try:
            task_ids.append(uuid.UUID(str(agent.get("task_id"))))
        except (TypeError, ValueError):
            continue  # битый task_id в реестре не повод терять всю карточку
    spec_roles: dict[str, str] = {}
    if task_ids and await _has_table(session, "roy_job_specs"):
        rows = (
            await session.execute(
                text("SELECT CAST(task_id AS text) AS task_id, role FROM roy_job_specs WHERE task_id = ANY(:ids)"),
                {"ids": task_ids},
            )
        ).all()
        spec_roles = {row.task_id: row.role for row in rows}
    node_name = os.environ.get(_NODE_NAME_ENV) or "chi1"
    for agent in agents:
        agent_id = str(agent["agent_id"])
        agent["node_name"] = node_name
        agent["paused"] = agent_id in _PAUSED or agent_id in paused_rows
        role = spec_roles.get(str(agent.get("task_id") or ""), agent["role"])
        agent["reasoning_effort"] = efforts.get(role, agent_model_settings.DEFAULT_REASONING_EFFORT)
    return agents


async def _agent_entry(session: AsyncSession, agent_id: uuid.UUID) -> dict[str, Any]:
    entry = next((a for a in await list_agents(session) if a["agent_id"] == str(agent_id)), None)
    if entry is None:
        raise SwarmError(ErrorCode.not_found)
    return entry


def _signal_agent(entry: dict[str, Any], sig: int) -> None:
    pid = entry.get("pid")
    if not pid:
        raise SwarmError(
            ErrorCode.unsupported_feature,
            message="У этого агента нет процесса для паузы: действие доступно только bash-рою.",
        )
    workdir = None if entry.get("log_path") is None else str(Path(entry["log_path"]).parent)
    actual = _pid_workdir(pid)
    if actual is None:
        raise SwarmError(ErrorCode.state_conflict, message="Процесс агента уже завершился.")
    if workdir is not None and actual != workdir:
        raise SwarmError(
            ErrorCode.state_conflict,
            message="PID уже принадлежит другому процессу: сигнал не отправлен.",
        )
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        raise SwarmError(
            ErrorCode.state_conflict, message="Процесс агента уже завершился."
        ) from None


async def pause_agent(session: AsyncSession, agent_id: uuid.UUID) -> dict[str, Any]:
    await ensure_writable(session)
    entry = await _agent_entry(session, agent_id)
    if entry["status"] not in ACTIVE_AGENT_STATUSES:
        raise SwarmError(ErrorCode.state_conflict)
    _signal_agent(entry, signal.SIGSTOP)
    _PAUSED[str(agent_id)] = datetime.now(UTC)
    if await _has_table(session, "roy_agent_controls"):
        await session.execute(
            text(
                """
INSERT INTO roy_agent_controls (agent_id, paused, updated_at)
VALUES (:agent_id, true, transaction_timestamp())
ON CONFLICT (agent_id) DO UPDATE SET paused = true, updated_at = transaction_timestamp()
"""
            ),
            {"agent_id": agent_id},
        )
    return {"schema_version": "0.2", "agent_id": str(agent_id), "action": "pause", "paused": True}


async def resume_agent(session: AsyncSession, agent_id: uuid.UUID) -> dict[str, Any]:
    await ensure_writable(session)
    entry = await _agent_entry(session, agent_id)
    _signal_agent(entry, signal.SIGCONT)
    _PAUSED.pop(str(agent_id), None)
    if await _has_table(session, "roy_agent_controls"):
        await session.execute(
            text(
                "UPDATE roy_agent_controls SET paused = false, updated_at = transaction_timestamp() "
                "WHERE agent_id = :agent_id"
            ),
            {"agent_id": agent_id},
        )
    return {"schema_version": "0.2", "agent_id": str(agent_id), "action": "resume", "paused": False}


async def stop_agent(session: AsyncSession, agent_id: uuid.UUID) -> dict[str, Any]:
    await ensure_writable(session)
    return {"schema_version": "0.2", **await agent_registry.stop(session, agent_id)}


async def restart_agent(session: AsyncSession, agent_id: uuid.UUID) -> dict[str, Any]:
    """Перезапуск делает воркер (волна 2): панель не подменяет его своей логикой."""
    await ensure_writable(session)
    entry = await _agent_entry(session, agent_id)
    if entry.get("task_id") is None:
        raise SwarmError(
            ErrorCode.unsupported_feature,
            message="Перезапуск bash-агента выполняет воркер: дождитесь волны 2.",
        )
    raise SwarmError(
        ErrorCode.unsupported_feature,
        message="Перезапуск задачи — через её карточку: сначала завершите или отмените текущий запуск.",
    )


# ---------------------------------------------------------------------------
# Аудит


def _audit_cursor(occurred_at: datetime, audit_id: uuid.UUID) -> str:
    raw = f"{occurred_at.isoformat()}|{audit_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode_audit_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode()).decode()
        stamp, audit_id = raw.split("|", 1)
        return datetime.fromisoformat(stamp), uuid.UUID(audit_id)
    except (ValueError, UnicodeDecodeError):
        raise SwarmError(ErrorCode.cursor_expired, current_revision="0") from None


async def list_audit(
    session: AsyncSession,
    *,
    limit: int = 100,
    cursor: str | None = None,
    action: str | None = None,
    actor: uuid.UUID | None = None,
) -> dict[str, Any]:
    limit = max(1, min(limit, AUDIT_PAGE_LIMIT))
    has_hash = await _audit_columns(session)
    if has_hash:
        hash_columns = "a.hash, a.prev_hash"
    else:
        hash_columns = "NULL::text AS hash, NULL::text AS prev_hash"
    conditions = ["true"]
    params: dict[str, Any] = {"limit": limit + 1}
    if action:
        conditions.append("a.action ILIKE :action")
        params["action"] = f"%{action}%"
    if actor is not None:
        conditions.append("a.actor_id = :actor")
        params["actor"] = actor
    if cursor:
        stamp, audit_id = _decode_audit_cursor(cursor)
        conditions.append("(a.occurred_at, a.audit_id) < (:stamp, :audit_id)")
        params.update({"stamp": stamp, "audit_id": audit_id})
    rows = (
        await session.execute(
            text(
                f"""
SELECT a.audit_id, a.actor_id, a.action, a.entity_type, a.entity_id,
       a.before_state, a.after_state, a.revision, a.occurred_at, {hash_columns}
FROM audit_log a
WHERE {" AND ".join(conditions)}
ORDER BY a.occurred_at DESC, a.audit_id DESC
LIMIT :limit
"""
            ),
            params,
        )
    ).all()
    more = len(rows) > limit
    rows = rows[:limit]
    items = [
        {
            "audit_id": str(row.audit_id),
            "actor_id": str(row.actor_id),
            "action": row.action,
            "entity_type": row.entity_type,
            "entity_id": str(row.entity_id),
            "before_state": row.before_state,
            "after_state": row.after_state,
            "revision": int_to_rev(row.revision),
            "occurred_at": _time(row.occurred_at),
            "hash": row.hash,
            "prev_hash": row.prev_hash,
        }
        for row in rows
    ]
    return {
        "schema_version": "0.2",
        "items": items,
        "next_cursor": _audit_cursor(rows[-1].occurred_at, rows[-1].audit_id) if more else None,
        "chain_supported": has_hash,
    }


async def verify_audit_chain(session: AsyncSession, *, limit: int = 1000) -> dict[str, Any]:
    """Проверка hash-chain единого журнала `roy_audit_log` (решения 42/88/103).

    Старый `audit_log` — только совместимое представление (view); его записи перенесены
    в `roy_audit_log` с пересчётом цепочки, поэтому проверяется ровно один источник.
    """
    if not await _has_table(session, "roy_audit_log"):
        return {
            "schema_version": "0.2",
            "supported": False,
            "ok": None,
            "checked": 0,
            "reason": "журнал roy_audit_log появится с миграцией волны 1",
        }
    result = await roy_audit.verify(session)
    broken = result.get("broken_at")
    return {
        "schema_version": "0.2",
        "supported": True,
        "ok": bool(result["ok"]),
        "checked": int(result["checked"]),
        "reason": result.get("reason"),
        "legacy": 0,
        "broken_audit_id": None if broken is None else str(broken),
    }


async def _audit_columns(session: AsyncSession) -> bool:
    columns = (
        await session.scalars(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = 'roy_audit_log' "
                "AND column_name IN ('hash', 'prev_hash')"
            )
        )
    ).all()
    return set(columns) == {"hash", "prev_hash"}


async def _audit(
    session: AsyncSession,
    *,
    actor_id: uuid.UUID,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID,
    before: dict[str, Any],
    after: dict[str, Any],
    revision: int,
) -> None:
    """Единственный путь записи аудита панели — общий журнал `roy_audit_log`."""
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before=before,
        after=after,
        revision=revision,
    )


# ---------------------------------------------------------------------------
# Живой лог (SSE резервного режима)


def agent_log_path(entry: dict[str, Any]) -> Path | None:
    raw = entry.get("log_path")
    if not raw:
        return None
    path = Path(raw)
    normalized = os.path.normpath(str(path))
    if not any(
        normalized == root.rstrip("/") or normalized.startswith(root)
        for root in agent_registry.DEFAULT_LOG_ROOTS
    ):
        return None
    return path


def read_log_chunk(
    path: Path, offset: int, *, max_bytes: int = 256 * 1024
) -> tuple[list[str], int, bool]:
    """Читает новые строки с байтового смещения. Возвращает (строки, новый offset, был ли сброс)."""
    try:
        size = path.stat().st_size
    except OSError:
        return ([], offset, False)
    reset = offset > size
    start = max(0, size - 64 * 1024) if reset or offset == 0 else offset
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            data = handle.read(max_bytes)
            position = handle.tell()
    except OSError:
        return ([], offset, False)
    text_data = data.decode("utf-8", errors="replace")
    lines = [line for line in text_data.splitlines() if line]
    return (lines[-500:], position, reset)
