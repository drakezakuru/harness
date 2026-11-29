"""Подключение собственных exact-мостов как источников моделей для малых агентов (L10-SMALL-MODEL).

Малый loop (researcher/finder) вызывает модель через шлюз: алиас `own/deepseek-4.1-flash` маршрутизируется
на наш exact-мост `127.0.0.1:12081` (upstream `mango13/deepseek-v4.1-flash-1017`), резерв `own/gpt-6.1-sol` —
на `127.0.0.1:12082`. Ключ моста принимается в домен ключей C18 (`ingest_credential`): в базе лежит только
ciphertext под мастер-ключом и keyed fingerprint, открытое значение не сохраняется нигде.

Правила пакета:
- мёртвые провайдеры (`mango11/…`, `9aws/…`) не регистрируются и не могут быть выбраны маршрутом;
- регистрация идемпотентна: тот же ключ (fingerprint) и тот же источник (base_url+алиас) не дублируются;
- недоступность помечается явно (health/breaker домена ключей + типизированный отказ шлюза), тихой подмены
  модели или провайдера нет: шлюз маршрутизирует только алиас запроса, а регистрация не выбирает «запасной»
  маршрут вместо запрошенного;
- сеть здесь не выполняется (конвенция `sources.py`): живая проба моста — `gateway/bridge_probe.py`,
  техническая проверка — `Gateway.check_liveness`.

«Бесплатность» собственного моста: это мост владельца к его own-сайту, внешнего биллинга у малого loop нет,
поэтому по умолчанию модель регистрируется как `paid=False, free_confirmed=True` (capability `llm.free`,
обычная задача researcher). Платный вариант доступен явно: `free_confirmed=False` + положительные тарифы.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

from sqlalchemy import any_, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.crypto import CryptoKeyRing, SecretValue
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.services import agent_model_settings, credentials, source_models, sources
from swarmdeck.wire.c18_credentials import CredentialRead, SourceRead
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
# Мёртвые провайдеры: их модели не регистрируются и не выбираются (условие приёмки L10-SMALL-MODEL).
DEAD_PROVIDER_PREFIXES: tuple[str, ...] = ("mango11/", "9aws/")
_BRIDGE_PORTS = range(12000, 12100)


@dataclass(frozen=True)
class BridgeRoute:
    """Маршрут «алиас → exact-мост»: что регистрируется в домене ключей и каталоге моделей."""

    alias: str
    upstream_model: str
    base_url: str
    provider: str
    label: str
    reserve: bool = False
    max_output_cap: int = 8192
    default_max_output: int = 2048
    context_limit: int | None = None


# Основной маршрут: exact-мост владельца (12081), проверенная генерация mango13/deepseek-v4.1-flash-1017.
PRIMARY_ROUTE = BridgeRoute(
    alias="own/deepseek-4.1-flash",
    upstream_model="mango13/deepseek-v4.1-flash-1017",
    base_url="http://127.0.0.1:12081/v1",
    provider="own-exact",
    label="deepseek-4.1-flash-1017",
)
# Резерв: второй exact-мост (12082), gpt-6.1-sol. Регистрируется так же; выбирается только по своему алиасу.
# Upstream — точный id каталога own-сайта: exact-мост проводит модель как есть, без переписывания.
RESERVE_ROUTE = BridgeRoute(
    alias="own/gpt-6.1-sol",
    upstream_model="mango12/gpt-6.1-sol",
    base_url="http://127.0.0.1:12082/v1",
    provider="own-exact-reserve",
    label="gpt-6.1-sol",
    reserve=True,
)
ROUTES: tuple[BridgeRoute, ...] = (PRIMARY_ROUTE, RESERVE_ROUTE)


@dataclass(frozen=True)
class Registration:
    """Итог регистрации одного маршрута: идентификаторы и ревизии для последующей проверки/включения."""

    route: BridgeRoute
    credential: CredentialRead
    source: SourceRead
    created: bool


def _validation_error(field: str, code: str = "invalid") -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code=code)])


def validate_route(route: BridgeRoute) -> None:
    """Маршрут пригоден к регистрации: формы имён, loopback-мост, не мёртвый провайдер."""
    if not isinstance(route.alias, str) or _ALIAS.fullmatch(route.alias) is None:
        raise _validation_error("alias")
    if (
        not isinstance(route.upstream_model, str)
        or not 1 <= len(route.upstream_model) <= 200
        or route.upstream_model != route.upstream_model.strip()
    ):
        raise _validation_error("upstream_model")
    if route.upstream_model.startswith(DEAD_PROVIDER_PREFIXES):
        raise _validation_error("upstream_model", "dead_provider")
    try:
        parts = urlsplit(route.base_url)
        port = parts.port
    except ValueError:
        raise _validation_error("base_url") from None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port not in _BRIDGE_PORTS
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path.rstrip("/") != "/v1"
    ):
        raise _validation_error("base_url", "not_loopback_bridge")


def route_by_alias(alias: str) -> BridgeRoute:
    for route in ROUTES:
        if route.alias == alias:
            return route
    raise SwarmError(ErrorCode.not_found, "Неизвестный алиас малого loop.")


async def _existing_source(session: AsyncSession, route: BridgeRoute) -> SourceRow | None:
    """Источник того же моста и алиаса: повторная регистрация обновляет его, а не плодит дубли."""
    return await session.scalar(
        select(SourceRow)
        .where(
            SourceRow.base_url == route.base_url,
            SourceRow.protocol == "openai_chat",
            literal(route.alias) == any_(SourceRow.model_aliases),
        )
        .order_by(SourceRow.created_at, SourceRow.source_id)
        .limit(1)
    )


async def register_route(
    session: AsyncSession,
    route: BridgeRoute,
    *,
    secret: SecretValue | str | bytes,
    master_keys: CryptoKeyRing,
    hmac_key: bytes,
    actor_id: str,
    free_confirmed: bool = True,
    input_price_usd_per_million: Decimal | str | int | None = None,
    output_price_usd_per_million: Decimal | str | int | None = None,
    hmac_version: int = 1,
) -> Registration:
    """Ключ моста → зашифрованный credential, источник exact-моста и модель алиаса — через сервисы C18.

    Секрет принимается в памяти и стирается; в базе остаются ciphertext/nonce/fingerprint. Включение
    (`manual_enabled`) выполняется сразу: это решение владельца подключить мост, а не ручная правка секретов.
    Здоровье (`health`) здесь не объявляется: его ставит техническая проверка (`Gateway.check_liveness`)
    и живая проба генерации — до них источник `unverified` и в маршрут не попадает.
    """
    validate_route(route)
    if not isinstance(free_confirmed, bool):
        raise _validation_error("free_confirmed")
    if not free_confirmed and (input_price_usd_per_million is None or output_price_usd_per_million is None):
        raise _validation_error("input_price_usd_per_million", "price_required")
    endpoint_policy_id = uuid.uuid4()
    credential = await credentials.ingest_credential(
        session,
        provider=route.provider,
        kind="bridge",
        label=route.label,
        secret=secret,
        master_keys=master_keys,
        hmac_key=hmac_key,
        actor_id=actor_id,
        hmac_version=hmac_version,
        zone="owner",
        provenance=f"exact-мост малого loop: {route.base_url}",
        endpoint_policy_id=endpoint_policy_id,
        owner_authorized=True,
    )
    if not credential.manual_enabled:
        credential = await credentials.set_manual_enabled(
            session, credential.credential_id, True,
            expected_revision=credential.revision, actor_id=actor_id, owner_authorized=True,
        )
    # Повторный приём того же ключа возвращает прежний credential: политика адреса остаётся его собственной.
    credential_row = await session.get(CredentialRow, uuid.UUID(credential.credential_id))
    if credential_row is not None and credential_row.endpoint_policy_id is not None:
        endpoint_policy_id = credential_row.endpoint_policy_id
    existing = await _existing_source(session, route)
    created = existing is None
    if existing is None:
        source = await sources.create_source(
            session,
            credential_id=credential.credential_id,
            kind="bridge",
            base_url=route.base_url,
            endpoint_policy_id=endpoint_policy_id,
            protocol="openai_chat",
            model_aliases=[route.alias],
            capabilities=["llm.free", "llm.paid"],
            actor_id=actor_id,
            owner_authorized=True,
            input_price_usd_per_million="0" if free_confirmed else input_price_usd_per_million,
            output_price_usd_per_million="0" if free_confirmed else output_price_usd_per_million,
        )
    else:
        if existing.credential_id != uuid.UUID(credential.credential_id):
            raise SwarmError(ErrorCode.state_conflict, "Источник моста уже привязан к другому ключу.")
        source = await sources.set_source_manual_enabled(
            session, existing.source_id, True,
            expected_revision=existing.revision, actor_id=actor_id, owner_authorized=True,
        )
    if not source.manual_enabled:
        source = await sources.set_source_manual_enabled(
            session, source.source_id, True,
            expected_revision=source.revision, actor_id=actor_id, owner_authorized=True,
        )
    source = await source_models.set_source_model(
        session, source.source_id,
        expected_revision=source.revision,
        alias=route.alias,
        upstream_model=route.upstream_model,
        max_output_cap=route.max_output_cap,
        default_max_output=route.default_max_output,
        actor_id=actor_id,
        owner_authorized=True,
        paid=not free_confirmed,
        free_confirmed=free_confirmed,
        context_limit=route.context_limit,
    )
    return Registration(route=route, credential=credential, source=source, created=created)


async def mark_route_health(
    session: AsyncSession,
    registration: Registration,
    availability: str,
    *,
    actor_id: str,
) -> Registration:
    """Явная пометка итога проверки маршрута: healthy/dead/transient/unsupported — без тихой подмены.

    `unsupported` (мост не поддерживает безопасную проверку) остаётся `unverified`: рабочим не объявляется.
    """
    credential = await credentials.record_check_result(
        session, registration.credential.credential_id, availability, actor_id=actor_id,
        owner_controlled=True, selected_owner_request=True, live_environment=True,
    )
    fresh = await session.get(SourceRow, uuid.UUID(registration.source.source_id), populate_existing=True)
    if fresh is None:
        raise SwarmError(ErrorCode.not_found)
    source = await sources.update_source_health(
        session, fresh.source_id, availability, expected_revision=fresh.revision, actor_id=actor_id,
    )
    return Registration(route=registration.route, credential=credential, source=source, created=registration.created)


async def apply_role_aliases(
    session: AsyncSession,
    alias: str,
    *,
    roles: tuple[str, ...] | list[str],
    actor_id: uuid.UUID,
    base_default: str | None = None,
    strong_default: str | None = None,
) -> agent_model_settings.AgentModelSettings:
    """Overrides ролей малого loop переводятся на рабочий алиас; остальные роли — «по умолчанию» (env).

    Алиас должен существовать во включённом источнике (проверяет `set_agent_model_settings`): недоступный
    алиас не сохраняется молча — запрос отклоняется `validation_error`.
    """
    route_by_alias(alias)
    targets = set(roles)
    unknown = targets - set(agent_model_settings.ROLES)
    if unknown:
        raise _validation_error("role")
    current = await agent_model_settings.get_agent_model_settings(
        session, base_default=base_default or alias, strong_default=strong_default or alias,
    )
    selections: list[dict] = []
    for role in agent_model_settings.ROLES:
        for important in (False, True):
            entry: dict = {"role": role, "important": important, "alias": None}
            if role in targets:
                entry["alias"] = alias
            selections.append(entry)
    return await agent_model_settings.set_agent_model_settings(
        session, selections,
        expected_revision=current.revision,
        actor_id=actor_id,
        correlation_id=uuid.uuid4(),
        base_default=base_default or alias,
        strong_default=strong_default or alias,
    )
