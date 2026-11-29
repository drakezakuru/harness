"""Настройки модели агента с env fallback и коротким runtime-кэшем.

Для каждой роли и важности владелец выбирает один из режимов:
- «по умолчанию» — env-значение (для дизайнера — `kimi-k3`, решение владельца);
- «алиас» — модель из подключённого источника (маршрутизируется шлюзом, как раньше);
- «any» — произвольный id модели на произвольном loopback-мосте (`model_id` + `bridge`),
  без регистрации источника в каталоге ключей.

Хранение (`agent_model_settings.overrides`, jsonb): `{role: {"normal"|"important": value}}`,
где value — строка (legacy-алиас, читается как `{"alias": value}`) или объект
`{"alias": str}` / `{"model_id": str, "bridge": str}`.

Режим «мышления» (`reasoning_effort`) — свойство роли, а не важности: он лежит в той же
записи роли под ключом `reasoning` (`{role: {"reasoning": "high"}}`). Отдельная таблица
не нужна: overrides уже jsonb и читается тем же запросом. Значение по умолчанию — `high`
(решение владельца 2026-10-20: всем ролям `high`); в БД пишется только отличие от дефолта,
поэтому старые записи без ключа читаются как `high`.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from sqlalchemy import any_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import events
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

Role = Literal["researcher", "finder", "browser", "coder", "designer", "integrator", "qa-runner", "librarian", "scout", "vault-keeper", "deployer", "backup-keeper", "coder-clean", "harness-keeper", "roy-master", "ramzes-keeper", "sentinel", "gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst", "fixer", "key-validator", "pool-keeper", "acceptance", "documentalist", "contenter", "action-judge", "decision-auditor"]
ROLES: tuple[Role, ...] = ("researcher", "finder", "browser", "coder", "designer", "integrator", "qa-runner", "librarian", "scout", "vault-keeper", "deployer", "backup-keeper", "coder-clean", "harness-keeper", "roy-master", "ramzes-keeper", "sentinel", "gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst", "fixer", "pool-keeper", "acceptance", "documentalist", "contenter", "action-judge", "decision-auditor")
IMPORTANCE_KEYS = ("normal", "important")
# Ключ режима «мышления» внутри записи роли; намеренно не совпадает с ключами важности.
REASONING_KEY = "reasoning"
ReasoningEffort = Literal["minimal", "medium", "high", "max"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = ("minimal", "medium", "high", "max")
# Решение владельца 2026-10-20: всем ролям `high`. Прогон a14 показал, что без управления
# reasoning съедал почти половину выхода (758 875 против 829 253 токенов).
DEFAULT_REASONING_EFFORT: ReasoningEffort = "high"
ENTITY_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/agent-model-settings")
_CACHE_SECONDS = 30.0

# Дизайнер по умолчанию работает на kimi-k3 (задача владельца); env его не перекрывает.
DESIGNER_DEFAULT_MODEL = "kimi-k3"
# Дефолты новых ролей (архитектура 2026-10-17): integrator/scout — kimi-k3;
# librarian — deepseek-v4.1-flash (важное — kimi-k3); qa-runner — прогон deepseek, разбор kimi.
INTEGRATOR_DEFAULT_MODEL = "kimi-k3"
SCOUT_DEFAULT_MODEL = "kimi-k3"
LIBRARIAN_DEFAULT_MODEL = "deepseek-v4.1-flash"
QA_RUNNER_DEFAULT_MODEL = "deepseek-v4.1-flash"

# Мост для any-model — только loopback, как у советника (`agents/advisor.py`): http, 127.0.0.1, порт 12000–12099.
_BRIDGE_PORTS = range(12000, 12100)
_MAX_MODEL_ID = 200
CHECK_TIMEOUT = 5.0
_CHECK_BODY_LIMIT = 256 * 1024


def validate_bridge_url(value: Any) -> str:
    """Адрес моста any-model: только `http://127.0.0.1:12000–12099`; нормализуется до origin."""
    if not isinstance(value, str) or not value.strip():
        raise SwarmError(ErrorCode.validation_error)
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        raise SwarmError(ErrorCode.validation_error) from None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port not in _BRIDGE_PORTS
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        raise SwarmError(ErrorCode.validation_error)
    return f"http://127.0.0.1:{port}"


def _clean_model_id(value: Any) -> str:
    """id модели для any: непустая печатная строка разумной длины."""
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    model = value.strip()
    if not model or len(model) > _MAX_MODEL_ID or not model.isprintable():
        raise SwarmError(ErrorCode.validation_error)
    return model


def validate_reasoning_effort(value: Any) -> ReasoningEffort:
    """Режим «мышления»: только четыре известных значения opencode (`--variant`).

    None и пустая строка означают «по умолчанию» (`high`): так старые записи overrides
    без ключа и запросы без поля читаются одинаково.
    """
    if value is None or value == "":
        return DEFAULT_REASONING_EFFORT
    if not isinstance(value, str) or value not in REASONING_EFFORTS:
        raise SwarmError(ErrorCode.validation_error)
    return value  # type: ignore[return-value] — membership уже проверен выше


def _normalize_reasoning(value: Any) -> ReasoningEffort:
    """Чтение из БД: мусор не роняет настройки, а откатывается к дефолту владельца."""
    try:
        return validate_reasoning_effort(value)
    except SwarmError:
        return DEFAULT_REASONING_EFFORT


def _validate_entry(alias: Any, model_id: Any, bridge: Any) -> dict[str, str] | None:
    """Одна ячейка роль×важность: None (по умолчанию), `{"alias": …}` или `{"model_id": …, "bridge": …}`."""
    if alias is None and model_id is None and bridge is None:
        return None
    if alias is not None:
        if model_id is not None or bridge is not None:
            raise SwarmError(ErrorCode.validation_error)  # алиас и any несовместимы
        if not isinstance(alias, str) or not alias:
            raise SwarmError(ErrorCode.validation_error)
        return {"alias": alias}
    if model_id is None or bridge is None:
        raise SwarmError(ErrorCode.validation_error)  # any требует и модель, и мост
    return {"model_id": _clean_model_id(model_id), "bridge": validate_bridge_url(bridge)}


def _normalize_entry(value: Any) -> dict[str, str] | None:
    """Чтение из БД: строка — legacy-алиас; объект — как есть; мусор отбрасывается в «по умолчанию»."""
    if isinstance(value, str):
        return {"alias": value} if value else None
    if isinstance(value, dict):
        try:
            return _validate_entry(value.get("alias"), value.get("model_id"), value.get("bridge"))
        except SwarmError:
            return None
    return None


@dataclass(frozen=True)
class AgentModelSelection:
    role: Role
    important: bool
    alias: str | None
    default_alias: str | None
    model_id: str | None = None
    bridge: str | None = None
    # Режим «мышления» относится к роли, поэтому одинаков в обеих строках важности.
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT

    @property
    def mode(self) -> str:
        if self.model_id is not None and self.bridge is not None:
            return "any"
        if self.alias is not None:
            return "alias"
        return "default"

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "important": self.important,
            "mode": self.mode,
            "alias": self.alias,
            "model_id": self.model_id,
            "bridge": self.bridge,
            "default_alias": self.default_alias,
            "reasoning_effort": self.reasoning_effort,
        }


@dataclass(frozen=True)
class ModelTarget:
    """Разрешённая цель вызова для worker: `alias` — маршрут шлюза, `any` — прямой мост (подключение — в gateway)."""

    mode: str
    alias: str | None
    model_id: str | None
    bridge: str | None
    reasoning_effort: ReasoningEffort = DEFAULT_REASONING_EFFORT


@dataclass(frozen=True)
class AgentModelSettings:
    revision: int
    updated_at: str
    models: tuple[AgentModelSelection, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "0.2",
            "revision": int_to_rev(self.revision),
            "updated_at": self.updated_at,
            "models": [item.as_dict() for item in self.models],
        }


def env_default_models(base: str | None, strong: str | None) -> dict[str, dict[str, str | None]]:
    regular = base or None
    important_default = strong or regular
    defaults = {
        role: {"normal": regular, "important": important_default}
        for role in ROLES
    }
    defaults["designer"] = {"normal": DESIGNER_DEFAULT_MODEL, "important": DESIGNER_DEFAULT_MODEL}
    defaults["integrator"] = {"normal": INTEGRATOR_DEFAULT_MODEL, "important": INTEGRATOR_DEFAULT_MODEL}
    defaults["scout"] = {"normal": SCOUT_DEFAULT_MODEL, "important": SCOUT_DEFAULT_MODEL}
    defaults["librarian"] = {"normal": LIBRARIAN_DEFAULT_MODEL, "important": "kimi-k3"}
    defaults["qa-runner"] = {"normal": QA_RUNNER_DEFAULT_MODEL, "important": "kimi-k3"}
    defaults["vault-keeper"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["deployer"] = {"normal": "kimi-k3", "important": "kimi-k3"}
    defaults["backup-keeper"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["coder-clean"] = {"normal": "kimi-k3", "important": "kimi-k3"}
    defaults["harness-keeper"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["roy-master"] = {"normal": "kimi-k3", "important": "kimi-k3"}
    # ramzes-keeper работает на glm через алиас keeper-glm uncensored-моста (мета-замер 2026-10-17)
    defaults["ramzes-keeper"] = {"normal": "glm-5.3-prime", "important": "glm-5.3-prime"}
    defaults["sentinel"] = {"normal": "deepseek-v4.1-flash", "important": "deepseek-v4.1-flash"}
    for _role in ("gd-writer", "gd-sound", "gd-balancer", "translator", "editor", "channel-analyst"):
        defaults[_role] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["fixer"] = {"normal": "kimi-k3", "important": "kimi-k3"}
    defaults["key-validator"] = {"normal": "deepseek-v4.1-flash", "important": "deepseek-v4.1-flash"}
    defaults["pool-keeper"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["acceptance"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    defaults["documentalist"] = {"normal": "deepseek-v4.1-flash", "important": "deepseek-v4.1-flash"}
    defaults["contenter"] = {"normal": "kimi-k3", "important": "kimi-k3"}
    # судья — дешёвый и быстрый: вердикт «да/нет» по описанию действия, дорогая модель тут не нужна
    defaults["action-judge"] = {"normal": "deepseek-v4.1-flash", "important": "deepseek-v4.1-flash"}
    defaults["decision-auditor"] = {"normal": "deepseek-v4.1-flash", "important": "kimi-k3"}
    return defaults


def validate_overrides(value: Any) -> dict[str, dict[str, Any]]:
    """Матрица роль×важность → канонический jsonb. Принимает и старый набор полей (без model_id/bridge).

    `reasoning_effort` — свойство роли, а не важности. Приходит в одной или обеих строках
    роли; явно заданные значения обязаны совпадать. Строка без поля означает «как задано
    для роли» (для старой матрицы — дефолт `high`). В БД пишется только отличие от
    дефолта: сам дефолт владельца и так `high`.
    """
    if not isinstance(value, list) or len(value) != len(ROLES) * 2:
        raise SwarmError(ErrorCode.validation_error)
    result: dict[str, dict[str, Any]] = {}
    # Значения, явно присланные для роли (могут прийти в одной строке из двух).
    reasoning: dict[str, set[ReasoningEffort]] = {}
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict) or not {"role", "important", "alias"} <= set(item) <= {
            "role", "important", "alias", "model_id", "bridge", "reasoning_effort"
        }:
            raise SwarmError(ErrorCode.validation_error)
        role, important = item["role"], item["important"]
        key = "important" if important is True else "normal" if important is False else None
        if role not in ROLES or key is None:
            raise SwarmError(ErrorCode.validation_error)
        if (role, key) in seen:
            raise SwarmError(ErrorCode.validation_error)
        seen.add((role, key))
        raw_effort = item.get("reasoning_effort")
        if raw_effort is not None and raw_effort != "":
            reasoning.setdefault(role, set()).add(validate_reasoning_effort(raw_effort))
        role_values = result.setdefault(role, {})
        entry = _validate_entry(item.get("alias"), item.get("model_id"), item.get("bridge"))
        if entry is not None:
            role_values[key] = entry
    expected = {(role, key) for role in ROLES for key in IMPORTANCE_KEYS}
    if seen != expected:
        raise SwarmError(ErrorCode.validation_error)
    for role, efforts in reasoning.items():
        # Одна роль — один режим: два разных значения в строках normal/important
        # означали бы, что поведение зависит от порядка строк. Это ошибка запроса.
        if len(efforts) > 1:
            raise SwarmError(ErrorCode.validation_error)
        effort = next(iter(efforts))
        if effort != DEFAULT_REASONING_EFFORT:
            result[role][REASONING_KEY] = effort
    return result


async def _enabled_aliases(session: AsyncSession, aliases: set[str]) -> set[str]:
    if not aliases:
        return set()
    rows = await session.execute(
        select(SourceModelRow.alias)
        .join(SourceRow, SourceRow.source_id == SourceModelRow.source_id)
        .where(
            SourceRow.manual_enabled.is_(True),
            SourceRow.protocol == "openai_chat",
            SourceModelRow.enabled.is_(True),
            SourceModelRow.alias == any_(SourceRow.model_aliases),
            SourceModelRow.alias.in_(aliases),
        )
        .distinct()
    )
    return set(rows.scalars().all())


async def reasoning_effort_map(session: AsyncSession) -> dict[str, ReasoningEffort]:
    """Режим «мышления» по всем ролям — один запрос для тех, кто не держит резолвер.

    Нужен мастеру роя: он выдаёт задачи и рисует карточки агентов, а настройки владельца
    живут в его БД. Сбой чтения не должен ломать выдачу — тогда все роли получают дефолт:
    «БД недоступна» не значит «thinking выключить», это решение владельца.
    """
    try:
        row = (await session.execute(text(
            "SELECT overrides FROM agent_model_settings WHERE singleton_id = 1"
        ))).one_or_none()
    except Exception:  # noqa: BLE001 — выдача задачи не должна падать из-за настроек
        return {role: DEFAULT_REASONING_EFFORT for role in ROLES}
    overrides = row.overrides if row is not None and isinstance(row.overrides, dict) else {}
    result: dict[str, ReasoningEffort] = {}
    for role in ROLES:
        values = overrides.get(role)
        raw = values.get(REASONING_KEY) if isinstance(values, dict) else None
        result[role] = _normalize_reasoning(raw)
    return result


async def reasoning_effort_for_role(session: AsyncSession, role: Any) -> ReasoningEffort:
    """Режим «мышления» одной роли. Неизвестная роль (опечатка) получает дефолт, не ошибку."""
    normalized = role if role in ROLES else "researcher"
    return (await reasoning_effort_map(session))[normalized]


async def get_agent_model_settings(
    session: AsyncSession,
    *,
    base_default: str | None,
    strong_default: str | None,
) -> AgentModelSettings:
    row = (await session.execute(text(
        "SELECT overrides, revision, updated_at FROM agent_model_settings WHERE singleton_id = 1"
    ))).one_or_none()
    if row is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    overrides = row.overrides or {}
    defaults = env_default_models(base_default, strong_default)
    selections = []
    for role in ROLES:
        role_values = overrides.get(role)
        role_values = role_values if isinstance(role_values, dict) else {}
        effort = _normalize_reasoning(role_values.get(REASONING_KEY))
        for important in (False, True):
            key = "important" if important else "normal"
            entry = _normalize_entry(role_values.get(key))
            selections.append(AgentModelSelection(
                role=role,
                important=important,
                alias=(entry or {}).get("alias"),
                default_alias=defaults[role][key],
                model_id=(entry or {}).get("model_id"),
                bridge=(entry or {}).get("bridge"),
                reasoning_effort=effort,
            ))
    return AgentModelSettings(row.revision, format_time(row.updated_at), tuple(selections))


async def set_agent_model_settings(
    session: AsyncSession,
    selections: list[dict[str, Any]],
    *,
    expected_revision: int,
    actor_id: uuid.UUID,
    correlation_id: uuid.UUID,
    base_default: str | None,
    strong_default: str | None,
) -> AgentModelSettings:
    overrides = validate_overrides(selections)
    aliases = {
        entry["alias"]
        for role_values in overrides.values()
        for entry in role_values.values()
        if isinstance(entry, dict) and "alias" in entry
    }
    if aliases and await _enabled_aliases(session, aliases) != aliases:
        raise SwarmError(ErrorCode.validation_error)

    current = (await session.execute(text(
        "SELECT overrides, revision FROM agent_model_settings WHERE singleton_id = 1 FOR UPDATE"
    ))).one_or_none()
    if current is None:
        raise SwarmError(ErrorCode.dependency_unavailable)
    if current.revision != expected_revision:
        raise SwarmError(ErrorCode.stale_revision, current_revision=int_to_rev(current.revision))
    # Канон уже лежащего в БД: та же форма, что даёт validate_overrides, иначе сравнение
    # «ничего не изменилось» врало бы и ревизия росла на пустом сохранении.
    stored: dict[str, dict[str, Any]] = {}
    for stored_role, stored_values in (current.overrides or {}).items():
        if not isinstance(stored_values, dict):
            continue
        role_values: dict[str, Any] = {}
        for stored_key, raw in stored_values.items():
            if stored_key == REASONING_KEY:
                effort = _normalize_reasoning(raw)
                if effort != DEFAULT_REASONING_EFFORT:
                    role_values[REASONING_KEY] = effort
                continue
            entry = _normalize_entry(raw)
            if entry is not None:
                role_values[stored_key] = entry
        stored[stored_role] = role_values
    if stored == overrides:
        return await get_agent_model_settings(session, base_default=base_default, strong_default=strong_default)

    updated = (await session.execute(text("""
UPDATE agent_model_settings
SET overrides = CAST(:overrides AS jsonb), revision = revision + 1,
    updated_by = :actor_id, updated_at = transaction_timestamp()
WHERE singleton_id = 1
RETURNING overrides, revision, updated_at
"""), {"overrides": json.dumps(overrides), "actor_id": actor_id})).one()
    await roy_audit.append_legacy(
        session,
        actor_id=actor_id,
        action="agent_models.changed",
        entity_type="owner_settings",
        entity_id=ENTITY_ID,
        before={"overrides": current.overrides or {}},
        after={"overrides": updated.overrides},
        revision=updated.revision,
    )
    await events.emit(session, events.DomainEvent(
        event_type="system.changed",
        entity_type="system",
        entity_id=ENTITY_ID,
        entity_revision=updated.revision,
        correlation_id=correlation_id,
        payload={"invalidate": True, "reason": "changed"},
    ))
    return await get_agent_model_settings(session, base_default=base_default, strong_default=strong_default)


@dataclass(frozen=True)
class BridgeCheck:
    """Честный итог пробы моста: `ok` — мост ответил 2xx со списком моделей; `model_found` — None, если модель не задана."""

    bridge: str
    ok: bool
    status: str  # "ok" | "http_error" | "bad_response" | "unavailable"
    http_status: int | None
    models_count: int | None
    model_found: bool | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "bridge": self.bridge,
            "ok": self.ok,
            "status": self.status,
            "http_status": self.http_status,
            "models_count": self.models_count,
            "model_found": self.model_found,
        }


async def check_bridge(
    bridge: Any,
    model_id: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> BridgeCheck:
    """GET {bridge}/v1/models с таймаутом 5 с. Адрес проверяется до запроса (только loopback); редиректы не следуются."""
    url = validate_bridge_url(bridge)
    wanted = model_id.strip() if isinstance(model_id, str) and model_id.strip() else None
    own = client is None
    http = client or httpx.AsyncClient(timeout=CHECK_TIMEOUT, follow_redirects=False, trust_env=False)
    try:
        try:
            response = await http.get(url + "/v1/models")
        except (httpx.HTTPError, OSError):
            return BridgeCheck(url, False, "unavailable", None, None, None)
        status = response.status_code
        if not 200 <= status < 300:
            return BridgeCheck(url, False, "http_error", status, None, None)
        try:
            data = json.loads(response.content[:_CHECK_BODY_LIMIT])
        except ValueError:
            return BridgeCheck(url, False, "bad_response", status, None, None)
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return BridgeCheck(url, False, "bad_response", status, None, None)
        ids = {item.get("id") for item in items if isinstance(item, dict) and isinstance(item.get("id"), str)}
        found = (wanted in ids) if wanted is not None else None
        return BridgeCheck(url, True, "ok", status, len(items), found)
    finally:
        if own:
            await http.aclose()


class AgentModelResolver:
    """Разрешает модель для worker; при сбое БД использует env fallback."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        base_default: str,
        strong_default: str | None,
        cache_seconds: float = _CACHE_SECONDS,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._defaults = env_default_models(base_default, strong_default)
        self._cache_seconds = min(max(cache_seconds, 0.0), _CACHE_SECONDS)
        self._overrides: dict[str, dict[str, Any]] = {}
        self._loaded_at = float("-inf")
        self._lock = asyncio.Lock()

    async def _refresh(self) -> None:
        now = time.monotonic()
        if now - self._loaded_at < self._cache_seconds:
            return
        async with self._lock:
            now = time.monotonic()
            if now - self._loaded_at < self._cache_seconds:
                return
            try:
                async with transaction(self._sessionmaker) as session:
                    row = (await session.execute(text(
                        "SELECT overrides FROM agent_model_settings WHERE singleton_id = 1"
                    ))).one_or_none()
                self._overrides = row.overrides if row is not None and isinstance(row.overrides, dict) else {}
            except Exception:
                self._overrides = {}
            self._loaded_at = time.monotonic()

    def _entry(self, role: str, important: bool) -> dict[str, str] | None:
        key = "important" if important else "normal"
        values = self._overrides.get(role)
        return _normalize_entry(values.get(key)) if isinstance(values, dict) else None

    def reasoning_effort(self, role: str) -> ReasoningEffort:
        """Режим «мышления» роли из уже загруженных overrides; без записи — дефолт владельца.

        Читает тот же кэш, что и модель: отдельного запроса на каждый вызов нет.
        """
        values = self._overrides.get(role)
        raw = values.get(REASONING_KEY) if isinstance(values, dict) else None
        return _normalize_reasoning(raw)

    async def resolve_target(self, role: str, important: bool) -> ModelTarget:
        """Полная цель вызова: режим, алиас или пара model_id+bridge; «по умолчанию» — env-дефолт как alias."""
        if role not in ROLES:
            role = "researcher"
        await self._refresh()
        effort = self.reasoning_effort(role)
        entry = self._entry(role, important)
        if entry is not None:
            if "alias" in entry:
                return ModelTarget("alias", entry["alias"], None, None, effort)
            return ModelTarget("any", None, entry["model_id"], entry["bridge"], effort)
        key = "important" if important else "normal"
        fallback = self._defaults[role][key] or self._defaults[role]["normal"]
        return ModelTarget("default", fallback, None, None, effort)

    async def resolve(self, role: str, important: bool) -> str:
        """Строка модели для шлюза: алиас источника, id any-модели или env-дефолт (поведение как раньше)."""
        target = await self.resolve_target(role, important)
        return target.alias or target.model_id or ""
