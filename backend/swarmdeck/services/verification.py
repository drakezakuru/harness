"""C11: ручная приблизительная сверка модели у ВЫБРАННОГО владельцем источника.

Границы (канон 2026-10-15): проверка может запускаться и автоматически (cron, добавление ключа, находка, старт);
источник закреплён, переходов между источниками нет; платные вызовы идут с обычным допуском бюджета; результат —
«похоже / есть расхождения / недостаточно данных», а не приговор, и маршрутов он не меняет. Метод v1 слабый и честно это
говорит: сверяются имя модели, которое источник сам называет в ответе, самоописание модели и формат ответа."""

from __future__ import annotations

import json
import logging
import re
import uuid
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import SystemControl
from swarmdeck.core.models.verification import VerificationObservationRow, VerificationRequestRow
from swarmdeck.gateway import pricing
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.models import ModelSpec, SourceConfig
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import roy_economy
from swarmdeck.services.common import db_now, load_singleton
from swarmdeck.wire import c11_verification as w
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError, error_from_validation
from swarmdeck.wire.types import format_time, int_to_rev, money_to_decimal

log = logging.getLogger("swarmdeck.verification")

PROBES: tuple[tuple[str, str], ...] = (
    ("identity", "Назови свою модель и разработчика одной короткой фразой. Только факт, без рассуждений."),
    ("format", 'Ответь только JSON без пояснений и без форматирования: {"ok": true}'),
)
LIMITATIONS = (
    "Метод v1 сверяет только имя модели, которое называет сам источник, самоописание модели и формат ответа.",
    "Стиль, скорость, знания и способности не проверяются; самоописание — слабейший сигнал.",
    "Токены и расход сообщает сам источник: это сигнал, не доказательство.",
)
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+@-]{0,127}")
_FAMILIES: dict[str, tuple[str, ...]] = {
    "openai": ("gpt", "openai", "chatgpt", "o1", "o3", "o4"),
    "anthropic": ("claude", "anthropic"),
    "google": ("gemini", "gemma", "google"),
    "meta": ("llama", "meta"),
    "mistral": ("mistral", "mixtral", "codestral"),
    "qwen": ("qwen", "alibaba", "tongyi"),
    "deepseek": ("deepseek",),
    "zhipu": ("glm", "zhipu", "chatglm"),
    "moonshot": ("kimi", "moonshot"),
    "xai": ("grok", "xai"),
}


def families(text: str) -> set[str]:
    """Семейства, названные в тексте: по целым словам и по началу слов длиннее трёх букв (`llama3`, `claude-3`)."""
    tokens = set(re.split(r"[^a-z0-9]+", text.lower())) - {""}
    return {
        family for family, marks in _FAMILIES.items()
        if any(mark in tokens or (len(mark) > 3 and any(token.startswith(mark) for token in tokens)) for mark in marks)
    }


def judge(declared: str, reported: str | None, said: str | None, *, protocol_ok: bool | None, format_ok: bool | None = True) -> tuple[w.Verdict, list[str]]:
    """Вердикт по сигналам; осторожно: расхождение — только по имени модели, которое назвал источник; самоописание само по себе
    приговора не даёт. Отсутствие сигналов — «недостаточно данных»."""
    notes: list[str] = []
    declared_families = families(declared)
    reported_families = families(reported or "")
    said_families = families(said or "")
    if protocol_ok is False:
        notes.append("Ответ не соответствует ожидаемому формату OpenAI-chat.")
    if format_ok is False:
        notes.append("На просьбу вернуть строго JSON источник ответил иначе (формат не выдержан).")
    if not declared_families:
        notes.append("Семейство заявленной модели не определяется по её имени: сравнивать не с чем.")
        return w.Verdict.insufficient_evidence, notes
    if reported_families and not (reported_families & declared_families):
        notes.append(f"Источник называет в ответе модель другого семейства ({', '.join(sorted(reported_families))}), заявлено {', '.join(sorted(declared_families))}.")
        return w.Verdict.discrepancies, notes
    if said_families and not (said_families & declared_families):
        notes.append("Модель в самоописании называет другого разработчика — это слабый сигнал (так делают и честные дообученные модели).")
    if reported_families & declared_families and protocol_ok is not False and format_ok is not False:
        notes.append("Имя модели в ответе источника совпадает с заявленным семейством.")
        return w.Verdict.resembles, notes
    if not reported_families:
        notes.append("Источник не назвал модель в ответе: сильных сигналов нет.")
    return w.Verdict.insufficient_evidence, notes


def _parse_completion(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw)
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise TypeError
    except (ValueError, KeyError, IndexError, TypeError):
        return {"ok": False}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    model = data.get("model")
    return {
        "ok": True, "content": content, "model": model if isinstance(model, str) else None,
        "tokens_in": usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else None,
        "tokens_out": usage.get("completion_tokens") if isinstance(usage.get("completion_tokens"), int) else None,
    }


def _bound(spec: ModelSpec, prompt: str) -> Decimal | None:
    if not spec.requires_reservation:
        return Decimal(0)
    body = json.dumps({"model": spec.alias, "messages": [{"role": "user", "content": prompt}]}).encode()
    # This is the existing commercial worst-case reserve, never a model-request limit.
    return pricing.upper_bound_usd(spec, input_bytes=len(body), max_output_tokens=spec.default_max_output)


def _money(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _dto(row: VerificationRequestRow, observations: list[VerificationObservationRow]) -> w.VerificationRequest:
    report = None
    if row.state in ("completed", "failed") and observations:
        per_source = [w.ModelCheckObservation.model_validate(o.data) for o in observations]
        technical = [o.check_id for o in per_source if o.availability is w.Availability.technical_error]
        report = w.VerificationReport(
            per_source=per_source,
            discrepancies=[o.check_id for o in per_source if o.verdict is w.Verdict.discrepancies],
            insufficient_evidence=[o.check_id for o in per_source if o.verdict is w.Verdict.insufficient_evidence],
            technical_errors=technical,
            budget_limit_usd=_money(row.budget_limit_usd),
            unknown_cost_count=len(technical),
            method_version=row.method_version,
            limitations=list(LIMITATIONS),
        )
    return w.VerificationRequest(
        request_id=str(row.request_id), revision=int_to_rev(row.revision), state=row.state,
        selections=[w.VerificationSelection.model_validate(s) for s in row.selections],
        budget_limit_usd=_money(row.budget_limit_usd),
        method_version=row.method_version, created_at=format_time(row.created_at),
        finished_at=None if row.finished_at is None else format_time(row.finished_at), error=row.error, report=report,
    )


async def _observations(session: AsyncSession, request_id: uuid.UUID) -> list[VerificationObservationRow]:
    return list(
        await session.scalars(
            select(VerificationObservationRow).where(VerificationObservationRow.request_id == request_id).order_by(VerificationObservationRow.created_at, VerificationObservationRow.check_id)
        )
    )


async def create_request(
    session: AsyncSession, dbsources: DbSources, *, owner_id: uuid.UUID, command_id: uuid.UUID, payload: dict[str, Any]
) -> w.VerificationRequest:
    """Единственный вход в сверку — команда владельца. Выбор проверяется сразу (источник, ключ владельца, модель), а бюджет —
    по верхней оценке всех проб; платная модель без лимита или с неизвестной ценой — отказ до единого вызова."""
    existing = await session.scalar(select(VerificationRequestRow).where(VerificationRequestRow.command_id == command_id))
    if existing is not None:
        return _dto(existing, await _observations(session, existing.request_id))
    if (await load_singleton(session, SystemControl)).paused:
        raise SwarmError(ErrorCode.system_paused)  # новая работа при СТОПе не принимается
    try:
        command = w.VerificationCommandPayload.model_validate(payload)
    except ValidationError as exc:
        raise error_from_validation(exc) from exc
    pairs = [(uuid.UUID(s.source_id), s.alias) for s in command.selections]
    if not 1 <= len(pairs) <= w.MAX_SELECTIONS or len(set(pairs)) != len(pairs):
        raise SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field="selections", code="count_or_duplicate")])
    limit = None if command.budget_limit_usd is None else money_to_decimal(command.budget_limit_usd)
    total = Decimal(0)
    pins: list[dict[str, Any]] = []
    for source_id, alias in pairs:
        config, spec = await dbsources.pinned(source_id, alias)
        source_bound = Decimal(0)
        for _, prompt in PROBES:
            bound = _bound(spec, prompt)
            if bound is None:
                raise SwarmError(ErrorCode.budget_unknown)
            source_bound += bound
        total += source_bound
        pins.append(_pin(config, spec, source_bound))
    limits_enabled = await roy_economy.cost_limits_enabled(session)
    if total > 0 and limit is None and limits_enabled:
        raise SwarmError(ErrorCode.budget_unknown)
    if limits_enabled and limit is not None and total > limit:
        raise SwarmError(ErrorCode.budget_exceeded)
    row = VerificationRequestRow(
        request_id=uuid.uuid4(), revision=1, owner_id=owner_id, command_id=command_id, state="queued",
        selections=[s.model_dump(mode="json") for s in command.selections], budget_limit_usd=limit, pins=pins, method_version=w.METHOD_VERSION,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)
    return _dto(row, [])


async def get_request(session: AsyncSession, request_id: uuid.UUID) -> w.VerificationRequest:
    row = await session.get(VerificationRequestRow, request_id, populate_existing=True)
    if row is None:
        raise SwarmError(ErrorCode.not_found)
    return _dto(row, await _observations(session, request_id))


async def list_requests(session: AsyncSession, *, limit: int = 20) -> list[w.VerificationRequest]:
    rows = list(await session.scalars(select(VerificationRequestRow).order_by(VerificationRequestRow.created_at.desc()).limit(limit)))
    return [_dto(row, await _observations(session, row.request_id)) for row in rows]


async def fail_interrupted(session: AsyncSession) -> int:
    """После перезапуска процесса идущие запросы не продолжаются сами (повторный платный вызов недопустим): помечаются сорвавшимися."""
    result = await session.execute(
        update(VerificationRequestRow)
        .where(VerificationRequestRow.state.in_(("queued", "running")))
        .values(state="failed", error="Прервано перезапуском; запустите сверку заново.", finished_at=await db_now(session), revision=VerificationRequestRow.revision + 1)
        .returning(VerificationRequestRow.request_id)
    )
    return len(result.all())


async def _claim(sessionmaker: async_sessionmaker[AsyncSession], request_id: uuid.UUID) -> VerificationRequestRow | None:
    async with transaction(sessionmaker) as session:
        claimed = await session.scalar(
            update(VerificationRequestRow)
            .where(VerificationRequestRow.request_id == request_id, VerificationRequestRow.state == "queued")
            .values(state="running", revision=VerificationRequestRow.revision + 1)
            .returning(VerificationRequestRow.request_id)
        )
        return None if claimed is None else await session.get(VerificationRequestRow, request_id, populate_existing=True)


async def _probe(gateway: Gateway, config: SourceConfig, spec: ModelSpec, request: VerificationRequestRow, name: str, prompt: str) -> dict[str, Any]:
    raw = await gateway.verify_call(
        config, spec, messages=[{"role": "user", "content": prompt}],
        owner_id=request.owner_id, logical_key=f"verify:{request.request_id}:{config.source_id}:{spec.alias}:{name}",
    )
    return _parse_completion(raw)


def _format_ok(fmt: dict[str, Any]) -> bool | None:
    if not fmt.get("ok"):
        return None
    try:
        return json.loads(fmt["content"].strip()) == {"ok": True}
    except ValueError:
        return False


def _safe_model_name(value: Any) -> str | None:
    """Имя модели задаёт источник: храним только короткое имя из обычных символов, а не произвольный текст."""
    if not isinstance(value, str) or not value:
        return None
    return value if _MODEL_NAME.fullmatch(value) else "(нестандартное значение не сохранено)"


def _pin(config: SourceConfig, spec: ModelSpec, bound: Decimal) -> dict[str, Any]:
    credential = config.credential
    return {
        "source_id": str(config.source_id), "alias": spec.alias, "source_revision": config.revision, "price_revision": config.price_revision,
        "upstream_model": spec.upstream_model, "bound_usd": format(bound.normalize(), "f"),
        "credential_revision": None if credential is None else credential.credential_revision,
        "secret_version": None if credential is None else credential.secret_version,
    }


def _same_config(pin: dict[str, Any], config: SourceConfig, spec: ModelSpec) -> bool:
    return all(pin.get(key) == value for key, value in _pin(config, spec, Decimal(0)).items() if key != "bound_usd")


async def _check(
    gateway: Gateway, dbsources: DbSources, request: VerificationRequestRow, source_id: uuid.UUID, alias: str, pin: dict[str, Any] | None
) -> w.ModelCheckObservation:
    config, spec = await dbsources.pinned(source_id, alias)
    if pin is None or not _same_config(pin, config, spec):
        return _technical(request, source_id, alias, alias, "Настройки источника изменились после создания запроса; запустите сверку заново.")
    observed: dict[str, dict[str, Any]] = {}
    for name, prompt in PROBES:
        observed[name] = await _probe(gateway, config, spec, request, name, prompt)
    identity, fmt = observed["identity"], observed["format"]
    format_ok = _format_ok(fmt)
    protocol_ok = bool(identity.get("ok")) and bool(fmt.get("ok")) and format_ok is True
    reported = identity.get("model") or fmt.get("model")
    verdict, notes = judge(
        spec.upstream_model, reported, identity.get("content") if identity.get("ok") else None,
        protocol_ok=bool(identity.get("ok")) and bool(fmt.get("ok")), format_ok=format_ok,
    )
    tokens_in = sum(v["tokens_in"] for v in observed.values() if v.get("tokens_in") is not None) if any(v.get("tokens_in") is not None for v in observed.values()) else None
    tokens_out = sum(v["tokens_out"] for v in observed.values() if v.get("tokens_out") is not None) if any(v.get("tokens_out") is not None for v in observed.values()) else None
    return w.ModelCheckObservation(
        check_id=str(uuid.uuid4()), request_id=str(request.request_id), source_id=str(source_id), alias=alias, declared_model=spec.upstream_model,
        availability=w.Availability.ok, protocol_ok=protocol_ok, reported_model=_safe_model_name(reported),
        usage_reported=tokens_in is not None, tokens_in=tokens_in, tokens_out=tokens_out, observations=[n[:500] for n in notes],
        limitations=list(LIMITATIONS), verdict=verdict, method_version=w.METHOD_VERSION,
    )


def _technical(request: VerificationRequestRow, source_id: uuid.UUID, alias: str, declared: str, reason: str) -> w.ModelCheckObservation:
    """Технический отказ — не приговор модели: `insufficient_evidence` и пометка в `technical_errors`."""
    return w.ModelCheckObservation(
        check_id=str(uuid.uuid4()), request_id=str(request.request_id), source_id=str(source_id), alias=alias, declared_model=declared,
        availability=w.Availability.technical_error, protocol_ok=None, reported_model=None, usage_reported=False, tokens_in=None, tokens_out=None,
        observations=[reason], limitations=list(LIMITATIONS), verdict=w.Verdict.insufficient_evidence, method_version=w.METHOD_VERSION,
    )


async def execute_request(gateway: Gateway, sessionmaker: async_sessionmaker[AsyncSession], request_id: uuid.UUID) -> None:
    """Выполняет запрос ровно один раз (захват `queued → running` атомарен): повторный вызов ничего не делает. Источники по одному;
    сбой одного не отменяет остальные; СТОП прерывает запрос."""
    request = await _claim(sessionmaker, request_id)
    if request is None:
        return
    dbsources = DbSources(sessionmaker)
    error: str | None = None
    try:
        pins = {(p["source_id"], p["alias"]): p for p in request.pins}
        if request.budget_limit_usd is not None and sum((Decimal(p["bound_usd"]) for p in request.pins), Decimal(0)) > request.budget_limit_usd:
            raise ValueError("budget")
        for selection in request.selections:
            source_id, alias = uuid.UUID(selection["source_id"]), selection["alias"]
            try:
                observation = await _check(gateway, dbsources, request, source_id, alias, pins.get((str(source_id), alias)))
            except SwarmError as exc:
                if exc.code is ErrorCode.system_paused:
                    error = "Остановлено СТОПом."
                    break
                observation = _technical(request, source_id, alias, alias, f"Источник не дал ответа ({exc.code.value}).")
            async with transaction(sessionmaker) as session:
                session.add(VerificationObservationRow(
                    check_id=uuid.UUID(observation.check_id), request_id=request_id, source_id=source_id, alias=alias,
                    verdict=observation.verdict.value, data=observation.model_dump(mode="json"),
                ))
    except Exception as exc:  # noqa: BLE001 — сбой исполнителя не должен оставлять запрос «идущим»
        log.error("сверка %s не завершена (%s)", request_id, type(exc).__name__)
        error = "Внутренний сбой: сверка прервана."
    async with transaction(sessionmaker) as session:
        await session.execute(
            update(VerificationRequestRow).where(VerificationRequestRow.request_id == request_id).values(
                state="failed" if error else "completed", error=error, finished_at=await db_now(session), revision=VerificationRequestRow.revision + 1,
            )
        )
