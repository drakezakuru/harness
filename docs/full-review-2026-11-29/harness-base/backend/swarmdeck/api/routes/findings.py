"""Маршруты владельца для находок (C10): список с фильтрами, карточка, решение/избранное, экспорт.

Claim (FIND-07): исполнитель не реализован; готов только чистый маршрут `dontdo.guards.claim.decide`.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select, text

from swarmdeck.api.app import authenticate, sessionmaker_of
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.commanding import (
    execute,
    parse_payload,
    read_body,
    read_envelope,
    require_revision,
)
from swarmdeck.api.routes.tasks import owner_of
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.findings import FindingRow
from swarmdeck.services import (
    claim_package,
    claim_pipeline,
    claim_route,
    finding_overview,
    finding_readable,
    finding_stages,
    findings,
    findings_feed,
    owner_tasks,
    reviews,
)
from swarmdeck.services import (
    finding_workspace as finding_workspace_service,
)
from swarmdeck.services.commands import Outcome
from swarmdeck.services.findings_view import FindingFilter, filter_findings, to_csv, to_markdown
from swarmdeck.wire.c10_findings import (
    FindingPatchPayload,
    FindingRevision,
    FindingStatus,
    OfferKind,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import rev_to_int

router = APIRouter()


class FindingEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    data: FindingRevision


class FindingListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["0.2"] = "0.2"
    items: list[FindingRevision]


async def _load(
    request: Request,
    auth: AuthContext,
    *,
    status: FindingStatus | None,
    flt: FindingFilter,
    limit: int,
) -> list[FindingRevision]:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        # Фильтры применяются к ограниченному окну свежих карточек (≤200), а не ко всей истории.
        cards = await findings.list_findings(session, owner_id=owner, status=status, limit=200)
    return filter_findings(cards, flt)[:limit]


def _filter(
    offer_kind: list[OfferKind] | None,
    only_no_card: bool,
    verified_only: bool,
    hide_expired: bool,
    geo_country: str | None,
) -> FindingFilter:
    return FindingFilter(
        offer_kinds=offer_kind, only_no_card=only_no_card, verified_only=verified_only,
        hide_expired=hide_expired, geo_country=geo_country,
    )


@router.get("/api/findings", response_model=FindingListEnvelope)
async def list_findings(
    request: Request,
    status: FindingStatus | None = None,
    offer_kind: list[OfferKind] | None = None,
    only_no_card: bool = False,
    verified_only: bool = False,
    hide_expired: bool = True,
    geo_country: str | None = None,
    limit: int = 50,
    auth: AuthContext = Depends(authenticate),
) -> FindingListEnvelope:
    flt = _filter(offer_kind, only_no_card, verified_only, hide_expired, geo_country)
    items = await _load(request, auth, status=status, flt=flt, limit=max(1, min(limit, 200)))
    return FindingListEnvelope(items=items)


@router.get("/api/findings/export")
async def export_findings(
    request: Request,
    format: Literal["csv", "md"] = "csv",
    status: FindingStatus | None = None,
    offer_kind: list[OfferKind] | None = None,
    only_no_card: bool = False,
    verified_only: bool = False,
    hide_expired: bool = True,
    geo_country: str | None = None,
    auth: AuthContext = Depends(authenticate),
) -> PlainTextResponse:
    flt = _filter(offer_kind, only_no_card, verified_only, hide_expired, geo_country)
    items = await _load(request, auth, status=status, flt=flt, limit=200)
    if format == "csv":
        return PlainTextResponse(to_csv(items), media_type="text/csv; charset=utf-8")
    return PlainTextResponse(to_markdown(items), media_type="text/markdown; charset=utf-8")


@router.get("/api/findings/owner-actions")
async def owner_actions(
    request: Request,
    limit: int = 100,
    auth: AuthContext = Depends(authenticate),
):
    """Что требуется от владельца: карта, вход в аккаунт, почта, workspace, капча — по шагам.

    Собрано из находок, где агент ждёт владельца, и из незакрытых вопросов задач. Сортировка: деньги и карта
    первыми, внутри — самые старые. Кнопка «Разблокировать» в панели снимает ожидание, и рой повторяет шаг.
    """
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        actions = await owner_tasks.collect(session, owner_id=owner, limit=max(1, min(limit, 300)))
    return {
        "schema_version": "0.2",
        "items": [action.as_dict() for action in actions],
        "summary": owner_tasks.summary(actions),
    }


@router.get("/api/findings/overview")
async def findings_overview(
    request: Request,
    offer_kind: str | None = None,
    claim: str | None = None,
    source_host: str | None = None,
    has_usd: bool | None = None,
    min_usd: float | None = None,
    card: str | None = None,
    profile_name: str | None = None,
    search: str | None = None,
    limit: int = 200,
    auth: AuthContext = Depends(authenticate),
):
    """Список находок с источником, типом, суммой и статусом получения + сводка по источникам и типам.

    `claim`: taken (забрал сам) / failed (не смог) / pending (ждёт) / untouched (не пробовали).
    Суммы складываются только внутри одной единицы; `usd_total` — доллары и долларовые кредиты.
    """
    owner = owner_of(auth)
    kinds = None if not offer_kind else [part.strip() for part in offer_kind.split(",") if part.strip()]
    async with transaction(sessionmaker_of(request)) as session:
        items = await finding_overview.load(session, owner_id=owner, limit=400)
    chosen = [
        item
        for item in items
        if finding_overview.matches(
            item,
            offer_kinds=kinds,
            claim_bucket=None if not claim else claim,
            source_host=source_host or None,
            has_usd=has_usd,
            min_usd=min_usd,
            card=card or None,
            profile_name=profile_name or None,
            search=search or None,
        )
    ][: max(1, min(limit, 400))]
    return {
        "schema_version": "0.2",
        "items": [item.as_dict() for item in chosen],
        "summary": finding_overview.summary(chosen),
    }


@router.get("/api/findings/feed")
async def findings_feed_route(
    request: Request,
    limit: int = 50,
    kinds: str = "offer,feed,source",
    order: str = "new",
    auth: AuthContext = Depends(authenticate),
):
    """Единая лента: офферы + посты каналов + материалы сканеров.

    `kinds` — через запятую (`offer`, `feed`, `source`), чтобы отфильтровать источник.
    `order` — сортировка: `new` (свежие), `amount` (крупные суммы), `importance`
    (важность от проверяльщика), `model` (по сервису).
    """
    owner = owner_of(auth)
    requested = tuple(
        item.strip() for item in kinds.split(",") if item.strip() in ("offer", "feed", "source")
    ) or ("offer", "feed", "source")
    async with transaction(sessionmaker_of(request)) as session:
        entries = await findings_feed.collect(
            session,
            owner_id=owner,
            limit=limit,
            kinds=requested,  # type: ignore[arg-type]
            order=order if order in ("new", "amount", "importance", "model") else "new",
        )
        totals = await findings_feed.counts(session, owner)
    return {
        "schema_version": "0.2",
        "data": {
            "items": [entry.as_dict() for entry in entries],
            "totals": totals,
            # Corpus includes rows not eligible for display; do not infer an eligible
            # total from this bounded snapshot or change the existing owner scope.
            "counts": {
                "corpus": totals,
                "eligible": None,
                "loaded": {
                    kind: sum(entry.kind == kind for entry in entries)
                    for kind in ("offer", "feed", "source")
                },
            },
            "kinds": list(requested),
            "order": order,
        },
    }


@router.get("/api/findings/{finding_id}/stages")
async def finding_stages_gate(
    finding_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    """Гейты трёх этапов: можно ли проверять, забирать, сверять. Только чтение."""
    owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        data = {}
        for stage in finding_stages.Stage:
            gate = await finding_stages.gate_for(session, stage, finding_id)
            data[stage.value] = {
                **gate.as_dict(),
                "role": finding_stages.STAGE_ROLE[stage],
            }
    return {"schema_version": "0.2", "data": data}


@router.get("/api/findings/{finding_id}/readable")
async def finding_readable_route(
    finding_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(authenticate),
):
    """Читаемая карточка: сумма с подписью, явные пробелы, способ доступа, важность."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        card = await findings.get_finding(session, owner_id=owner, finding_id=finding_id)
        row = (
            await session.execute(
                text(
                    "SELECT r.terms, r.assessment FROM findings f "
                    "LEFT JOIN offer_revisions r ON r.offer_revision_id = f.offer_revision_id "
                    "WHERE f.finding_id = :fid"
                ),
                {"fid": finding_id},
            )
        ).mappings().first()
    terms = (row or {}).get("terms") or {}
    assessment = (row or {}).get("assessment") or {}
    view = finding_readable.readable(card.terms.service_name, terms, assessment)
    return {"schema_version": "0.2", "data": view.as_dict()}


@router.get("/api/findings/{finding_id}", response_model=FindingEnvelope)
async def get_finding(
    finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
) -> FindingEnvelope:
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        card = await findings.get_finding(session, owner_id=owner, finding_id=finding_id)
    return FindingEnvelope(data=card)


@router.get("/api/findings/{finding_id}/claim-route")
async def finding_claim_route(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Только чтение: кому достаётся claim по этой находке и по каким пунктам. Ничего не выполняет."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        decision = await claim_route.route_for(session, owner_id=owner, finding_id=finding_id)
    return {"schema_version": "0.2", "data": {"route": decision.route.value, "reasons": list(decision.reasons)}}


@router.get("/api/findings/{finding_id}/report")
async def finding_report(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Что ревьюер решил по отчёту находки и шаги «как получить» из принятого отчёта."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await findings.get_finding(session, owner_id=owner, finding_id=finding_id)
        delivery, steps = await reviews.finding_delivery(session, finding_id)
    return {
        "schema_version": "0.2",
        "data": {
            "reviewed": delivery.reviewed, "pending": not delivery.send, "banner": delivery.banner,
            "steps": steps, "official_hosts": list(delivery.official),
        },
    }


@router.post("/api/findings/{finding_id}/unblock")
async def unblock_finding(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Снять ожидание владельца и повторить получение. Владелец нажал «Разблокировать» после карты/входа."""
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        await findings.get_finding(session, owner_id=owner, finding_id=finding_id)
        attempt = await session.scalar(
            select(ClaimAttempt)
            .where(ClaimAttempt.owner_id == owner, ClaimAttempt.finding_id == finding_id)
            .with_for_update()
        )
        if attempt is None:
            raise SwarmError(ErrorCode.not_found)
        if attempt.state != "waiting_owner":
            return {"schema_version": "0.2", "data": {"state": attempt.state, "restarted": False}}
        attempt.state = "planned"
        attempt.note = "разблокировано владельцем"
        attempt.updated_at = func.now()
        await session.flush()
    async with transaction(sessionmaker_of(request)) as session:
        result = await claim_pipeline.execute_claim(session, owner, finding_id)
    return {"schema_version": "0.2", "data": {**result, "restarted": True}}


@router.get("/api/findings/{finding_id}/workspace")
async def finding_workspace(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Папка находки: файлы, оффер, доказательства, попытки получения, задачи и вопросы агентов.

    Папка — производная от БД: маршрут досинхронизирует её перед чтением (идемпотентно, без бизнес-эффектов),
    фоновый job делает то же раз в 10 минут. Секреты отсекаются при приёме карточки, в папку попадают только
    очищенные данные.
    """
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        card = await findings.get_finding(session, owner_id=owner, finding_id=finding_id)
        row = await session.get(FindingRow, finding_id, populate_existing=True)
        if row is None or row.owner_id != owner:
            raise SwarmError(ErrorCode.not_found)
        payload = await finding_workspace_service.sync_one(session, row)
        index = finding_workspace_service.read_index(finding_id)
        offer = {
            **card.model_dump(mode="json"),
            "offer_identity_id": str(card.offer_identity_id),
            "offer_revision_id": str(card.offer_revision_id),
            "finding_id": str(card.finding_id),
        }
    return {
        "schema_version": "0.2",
        "data": {
            "folder": None if payload is None else str(payload),
            **index,
            "offer": offer,
        },
    }


@router.patch("/api/findings/{finding_id}")
async def patch_finding(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    owner = owner_of(auth)
    envelope = await read_envelope(request)
    revision = require_revision(envelope)
    payload = parse_payload(FindingPatchPayload, envelope)

    async def handler(session) -> Outcome:
        if payload.decision is not None:
            card = await findings.decide(
                session, owner_id=owner, finding_id=finding_id, expected_revision=revision,
                decision=payload.decision, command_id=uuid.UUID(envelope.command_id),
            )
        else:
            card = await findings.set_favorite(
                session, owner_id=owner, finding_id=finding_id, expected_revision=revision,
                favorite=bool(payload.favorite),
            )
        return Outcome(
            entity_type="finding", entity_id=finding_id, revision=rev_to_int(card.revision),
            result=card.model_dump(mode="json"),
        )

    return await execute(
        request, auth=auth, command_kind="finding.patch", target_scope=f"finding:{finding_id}",
        target_id=finding_id, envelope=envelope, payload=payload, handler=handler,
    )


# ---------------------------------------------------------------------------
# Пакет доступа после получения находки (запрос владельца 2026-10-20)
#
# Два отдельных действия: карточка пакета и выдача секрета. Разделены намеренно —
# карточка открывается сразу и может попасть в кэш браузера/прокси, поэтому секрета
# в ней нет; значение ключа отдаётся только по явному нажатию «показать» и пишется в аудит.


class RevealPayload(BaseModel):
    """Подтверждение выдачи секрета: без него запрос отклоняется, чтобы случайный GET/POST не выдал ключ."""

    model_config = ConfigDict(extra="forbid")

    confirm: Literal["reveal"]


def _keys(request: Request) -> CryptoKeyRing:
    master_keys = getattr(request.app.state, "credential_keys", None)
    if not isinstance(master_keys, CryptoKeyRing):
        # Ключей нет — выдать секрет нельзя; это не «ключа нет», а «хранилище не настроено».
        raise SwarmError(ErrorCode.dependency_unavailable)
    return master_keys


@router.get("/api/findings/{finding_id}/package")
async def finding_package(finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)):
    """Готовый пакет: что достали, как этим пользоваться и что делал агент. Секрета в ответе нет.

    Для API-ключа отдаются метаданные (`has_secret`, `credential_id`, маска, базовый URL, модели,
    лимиты); значение — только через `POST .../package/reveal`. Для сервера — адрес, характеристики
    и честная пометка «что установлено: не проверено», если агент этого не записывал.
    """
    owner = owner_of(auth)
    async with transaction(sessionmaker_of(request)) as session:
        package = await claim_package.build(session, owner_id=owner, finding_id=finding_id)
    return {"schema_version": "0.2", "data": package}


@router.post("/api/findings/{finding_id}/package/reveal")
async def finding_package_reveal(
    finding_id: uuid.UUID, request: Request, auth: AuthContext = Depends(authenticate)
):
    """Показать секрет по нажатию «показать»: только владельцу находки, с записью в аудит.

    Тело `{"confirm": "reveal"}` — защита от случайного вызова (кнопка в панели, ретрай браузера).
    Значение не логируется и не кэшируется; в ответе — сам секрет и `credential_id`, чтобы
    панель могла связать показ с записью в журнале.
    """
    owner = owner_of(auth)
    try:
        RevealPayload.model_validate_json(await read_body(request))
    except ValidationError:
        # Разбор тела вручную: без явного перевода в SwarmError ошибка pydantic стала бы 503.
        raise SwarmError(ErrorCode.validation_error) from None
    async with transaction(sessionmaker_of(request)) as session:
        secret, credential_id = await claim_package.reveal_secret(
            session, owner_id=owner, finding_id=finding_id, keys=_keys(request)
        )
    return {
        "schema_version": "0.2",
        "data": {"finding_id": str(finding_id), "credential_id": str(credential_id), "secret": secret},
    }
