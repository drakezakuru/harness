"""Пакет доступа по находке: что именно достали и как этим пользоваться (запрос владельца 2026-10-20).

Собирается только из уже существующих таблиц: `claim_attempts` (поле `note` — что делал агент),
`findings`/`offer_revisions.terms` (что обещали), `evidence` (чем подтверждено), `credentials`
(метаданные ключа) и `sources`/`source_models` (базовый URL и модели провайдера).

Почему секрет здесь не читается: карточка пакета открывается в панели и попадает в кэши/логи;
значение ключа выдаётся отдельным действием `reveal` с записью в аудит (см. `reveal_secret`).
Пакет знает про ключ только «есть ли он» и `credential_id`.

Почему связь ищется по `credentials.provenance`: прямой FK «находка → ключ» в схеме нет, а
`provenance` — единственное свободное текстовое поле, куда доверенный слой пишет происхождение
ключа. Формат связи — `finding:<uuid>`; поддерживаем и вхождение токена в более длинную строку,
потому что старые записи могли добавить пояснение рядом.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.crypto import (
    CRYPTO_VERSION,
    CryptoError,
    CryptoKeyRing,
    EncryptedSecret,
    SecretValue,
    decrypt_secret,
)
from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.findings import (
    EvidenceRow,
    FindingEvidenceRow,
    FindingRow,
    OfferRevisionRow,
)
from swarmdeck.core.models.royal import ClaimConsumable, ProxyNode
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.roy_control import audit as roy_audit
from swarmdeck.services import credentials, reviews
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

# Вид пакета: у оффера C10 четыре типа, у владельца в запросе — три («ключ / сервер / аккаунт»).
# Прокси и «прочее» показываем как «другое»: это не ключ и не сервер, и врать про них нельзя.
KIND_BY_OFFER: dict[str, str] = {
    "llm": "api_key",
    "hosting": "server",
    "proxy": "other",
    "other": "other",
}
KIND_LABELS: dict[str, str] = {
    "api_key": "API-ключ",
    "server": "Сервер",
    "other": "Доступ / прочее",
}
# Явные пробелы вместо догадок (решение владельца 2026-10-20: «не проверено», а не пустое поле).
UNKNOWN = "не проверено"
REVEAL_ACTION = "finding.package.reveal"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else format_time(value)


def _terms(revision: OfferRevisionRow) -> dict[str, Any]:
    """Условия оффера как есть: ревизии старых карточек могут не проходить строгую валидацию C10."""
    return revision.terms if isinstance(revision.terms, dict) else {}


def _amount_lines(terms: dict[str, Any]) -> list[str]:
    """Суммы с подписью единицы: «125» без «чего» владелец справедливо не понимает."""
    lines: list[str] = []
    for item in terms.get("amounts") or []:
        if not isinstance(item, dict):
            continue
        amount = item.get("amount")
        unit = item.get("unit_label") or item.get("unit") or ""
        period = item.get("period")
        suffix = "" if period in (None, "unknown") else f" / {period}"
        value = UNKNOWN if amount in (None, "") else amount
        lines.append(f"{value} {unit}{suffix}".strip())
    return lines


def _limits(terms: dict[str, Any], sources: list[SourceRow]) -> dict[str, Any]:
    """Лимиты из условий оффера и цен источника; всё, чего нет, честно помечено как непроверенное."""
    prices = [
        {
            "source_id": str(source.source_id),
            "input_usd_per_million": None
            if source.input_price_usd_per_million is None
            else str(source.input_price_usd_per_million),
            "output_usd_per_million": None
            if source.output_price_usd_per_million is None
            else str(source.output_price_usd_per_million),
        }
        for source in sources
    ]
    amounts = _amount_lines(terms)
    return {
        "amounts": amounts,
        "expires_at": terms.get("expires_at"),
        "prices": prices,
        "notes": [] if amounts else [f"объём и срок: {UNKNOWN}"],
    }


async def _sources(session: AsyncSession, credential_id: uuid.UUID) -> list[SourceRow]:
    return list(
        await session.scalars(
            select(SourceRow)
            .where(SourceRow.credential_id == credential_id)
            .order_by(SourceRow.created_at, SourceRow.source_id)
        )
    )


async def _models(session: AsyncSession, sources: list[SourceRow]) -> list[str]:
    """Модели провайдера: алиасы источника плюс явно заведённые модели источника (включённые)."""
    names: set[str] = set()
    for source in sources:
        names.update(source.model_aliases or [])
    if sources:
        for alias in await session.scalars(
            select(SourceModelRow.alias).where(
                SourceModelRow.source_id.in_([source.source_id for source in sources]),
                SourceModelRow.enabled.is_(True),
            )
        ):
            names.add(alias)
    return sorted(names)


async def _credential_row(session: AsyncSession, *, finding_id: uuid.UUID) -> CredentialRow | None:
    """Ключ, добытый по этой находке. Приоритет — зона harvested: ключ владельца с тем же тегом
    (например, вставленный вручную) не должен подменять добычу."""
    token = f"finding:{finding_id}"
    return await session.scalar(
        select(CredentialRow)
        .where(CredentialRow.provenance.contains(token))
        .order_by(
            (CredentialRow.zone == "harvested").desc(),
            CredentialRow.created_at.desc(),
            CredentialRow.credential_id,
        )
        .limit(1)
    )


async def _attempt(session: AsyncSession, *, owner_id: uuid.UUID, finding_id: uuid.UUID) -> ClaimAttempt | None:
    return await session.scalar(
        select(ClaimAttempt).where(
            ClaimAttempt.owner_id == owner_id, ClaimAttempt.finding_id == finding_id
        )
    )


async def _evidence(session: AsyncSession, finding_id: uuid.UUID) -> list[EvidenceRow]:
    return list(
        await session.scalars(
            select(EvidenceRow)
            .join(FindingEvidenceRow, FindingEvidenceRow.evidence_id == EvidenceRow.evidence_id)
            .where(FindingEvidenceRow.finding_id == finding_id)
            .order_by(EvidenceRow.observed_at)
        )
    )


def _steps(text: str | None) -> list[str]:
    if not text:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


async def _used(session: AsyncSession, attempt: ClaimAttempt | None) -> dict[str, Any]:
    """Чем агент пользовался: расходник и прокси — это часть «как получил», а не «что достали»."""
    if attempt is None:
        return {}
    used: dict[str, Any] = {}
    if attempt.consumable_id is not None:
        consumable = await session.get(ClaimConsumable, attempt.consumable_id)
        if consumable is not None:
            used["consumable"] = {
                "kind": consumable.kind,
                "label": consumable.label,
                "identifier": consumable.identifier,
            }
    if attempt.proxy_id is not None:
        proxy = await session.get(ProxyNode, attempt.proxy_id)
        if proxy is not None:
            used["proxy"] = {
                "protocol": proxy.protocol,
                "endpoint": proxy.endpoint,
                "country": proxy.country,
            }
    return used


async def _access_block(
    session: AsyncSession, *, kind: str, credential: CredentialRow | None, terms: dict[str, Any]
) -> dict[str, Any] | None:
    """Блок «доступ»: для ключа — метаданные без секрета, для сервера — адрес и как войти."""
    if kind == "api_key":
        if credential is None:
            return {
                "has_secret": False,
                "credential_id": None,
                "base_url": None,
                "models": [],
                "limits": _limits(terms, []),
                "notes": [
                    f"ключ ещё не сохранён в хранилище: {UNKNOWN}",
                    "базовый URL и модели появятся после подключения источника",
                ],
            }
        sources = await _sources(session, credential.credential_id)
        models = await _models(session, sources)
        return {
            "has_secret": credential.secret_ciphertext is not None,
            "credential_id": str(credential.credential_id),
            "provider": credential.provider,
            "mask": credential.mask,
            "zone": credential.zone,
            "health": credential.health,
            "expires_at": _iso(credential.expires_at),
            "harvested_at": _iso(credential.harvested_at),
            "base_url": sources[0].base_url if sources else None,
            "protocol": sources[0].protocol if sources else None,
            "models": models,
            "limits": _limits(terms, sources),
            "notes": [] if models else [f"список моделей: {UNKNOWN} (источник ещё не заведён)"],
        }
    if kind == "server":
        return {
            "address": terms.get("canonical_url"),
            "characteristics": {
                "description": terms.get("description"),
                "amounts": _amount_lines(terms),
                "geo_allow": terms.get("geo_allow"),
                "eligibility": terms.get("eligibility"),
                "expires_at": terms.get("expires_at"),
            },
            "installed": [],
            "notes": [f"что установлено на сервере: {UNKNOWN} — агент это не записывал"],
        }
    return {
        "notes": [f"данные доступа этого типа не сохраняются в общем виде: {UNKNOWN}"],
    }


async def build(session: AsyncSession, *, owner_id: uuid.UUID, finding_id: uuid.UUID) -> dict[str, Any]:
    """Пакет по находке. Владелец проверяется вызывающим (`findings.get_finding`), здесь — только сборка."""
    row = await session.get(FindingRow, finding_id, populate_existing=True)
    if row is None or row.owner_id != owner_id:
        raise SwarmError(ErrorCode.not_found)
    revision = await session.get(OfferRevisionRow, row.offer_revision_id, populate_existing=True)
    if revision is None:
        raise SwarmError(ErrorCode.not_found)
    terms = _terms(revision)
    kind = KIND_BY_OFFER.get(str(terms.get("offer_kind") or ""), "other")
    attempt = await _attempt(session, owner_id=owner_id, finding_id=finding_id)
    credential = await _credential_row(session, finding_id=finding_id)
    evidence = await _evidence(session, finding_id)
    _delivery, steps_text = await reviews.finding_delivery(session, finding_id)
    access = await _access_block(session, kind=kind, credential=credential, terms=terms)
    return {
        "finding_id": str(finding_id),
        "ready": attempt is not None and attempt.state == "succeeded",
        "kind": kind,
        "kind_label": KIND_LABELS[kind],
        "service_name": terms.get("service_name"),
        "service_id": terms.get("service_id"),
        "offer_url": terms.get("canonical_url"),
        "offer_kind": terms.get("offer_kind"),
        "amounts": _amount_lines(terms),
        "expires_at": terms.get("expires_at"),
        "what": {
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "service_name": terms.get("service_name"),
            "description": terms.get("description"),
            "amounts": _amount_lines(terms),
            "expires_at": terms.get("expires_at"),
            "card_requirement": terms.get("card_requirement"),
        },
        "how": {
            "state": None if attempt is None else attempt.state,
            "route": None if attempt is None else attempt.route,
            "summary": None if attempt is None else attempt.note,
            "steps": _steps(steps_text),
            "task_id": None if attempt is None or attempt.task_id is None else str(attempt.task_id),
            "updated_at": None if attempt is None else _iso(attempt.updated_at),
            "used": await _used(session, attempt),
            "evidence": [
                {
                    "url": item.url,
                    "source_kind": item.source_kind,
                    "observed_at": _iso(item.observed_at),
                    "quote": item.quote,
                }
                for item in evidence
            ],
        },
        "access": access,
    }


async def resolve_credential(
    session: AsyncSession, *, owner_id: uuid.UUID, finding_id: uuid.UUID
) -> CredentialRow:
    """Ключ для действия «показать»: только владелец находки и только ключ, привязанный к ней."""
    row = await session.get(FindingRow, finding_id)
    if row is None or row.owner_id != owner_id:
        raise SwarmError(ErrorCode.not_found)
    credential = await _credential_row(session, finding_id=finding_id)
    if credential is None:
        raise SwarmError(ErrorCode.not_found)
    return credential


async def _audit_reveal(
    session: AsyncSession,
    *,
    credential: CredentialRow,
    owner_id: uuid.UUID,
    finding_id: uuid.UUID,
) -> None:
    """Двойная запись: журнал ключа (`credential_audit`) и цепочка роя (`roy_audit_log`).

    Значение ключа не пишется ни туда, ни туда — только id, маска и факт выдачи.
    """
    credentials._audit(  # noqa: SLF001 — тот же append-only журнал, отдельная копия разошлась бы с правилами
        session,
        credential,
        actor_id=str(owner_id),
        action="secret_read",
        context_kind="owner",
        purpose="reveal",
    )
    payload = {
        "finding_id": str(finding_id),
        "credential_id": str(credential.credential_id),
        "provider": credential.provider,
        "mask": credential.mask,
    }
    if await session.scalar(text("SELECT to_regclass('public.roy_audit_log')")) is None:
        return  # до миграции 0068 цепочки ещё нет: запись ключа уже сделана выше
    await roy_audit.append(
        session,
        actor_kind="owner",
        actor_id=owner_id,
        action=REVEAL_ACTION,
        target=f"credential:{credential.credential_id}",
        payload=payload,
    )


async def reveal_secret(
    session: AsyncSession,
    *,
    owner_id: uuid.UUID,
    finding_id: uuid.UUID,
    keys: CryptoKeyRing,
) -> tuple[str, uuid.UUID]:
    """Выдаёт значение ключа владельцу и пишет аудит. Возвращает (секрет, credential_id).

    Секрет — обычная строка (обнулить её в Python нельзя), поэтому маршрут отдаёт её сразу и
    не кладёт ни в лог, ни в кэш: заголовок `Cache-Control: no-store` обязателен.
    """
    credential = await resolve_credential(session, owner_id=owner_id, finding_id=finding_id)
    if (
        credential.crypto_version != CRYPTO_VERSION
        or credential.secret_ciphertext is None
        or credential.secret_nonce is None
        or credential.key_version is None
    ):
        raise SwarmError(ErrorCode.dependency_unavailable)
    encrypted = EncryptedSecret(
        ciphertext=credential.secret_ciphertext,
        nonce=credential.secret_nonce,
        key_version=credential.key_version,
        crypto_version=credential.crypto_version,
    )
    try:
        value: SecretValue = decrypt_secret(
            encrypted,
            credential.credential_id,
            credential.zone,
            credential.secret_version,
            keys=keys,
        )
    except CryptoError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    try:
        text = value.reveal_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise SwarmError(ErrorCode.dependency_unavailable) from None
    finally:
        value.clear()
    await _audit_reveal(session, credential=credential, owner_id=owner_id, finding_id=finding_id)
    return text, credential.credential_id
