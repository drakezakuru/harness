"""ПД-4: идемпотентность claim — ключ (сервис + аккаунт-почта + оффер), журнал попыток, продолжение с места, стык claim-verifier.

Почему отдельный модуль, а не точечная правка claim_pipeline: конвейер уже держит три зоны (пул прокси,
расходники, авторегистратор), а идемпотентность — сквозной механизм со своими состояниями и хранением,
который тестируется изолированно и подключается в конвейер одной защёлкой (`begin_claim` в `execute_claim`).

Хранение — по соседним моделям, новых таблиц и миграций не требуется:

- Защёлка от дублей и гонок — `external_operations` (C04): уникальный индекс
  `(workflow_scope, logical_action_key)`; `operations.prepare` атомарно решает гонку двух постановок
  с одним ключом (создана ровно одна операция, второй постановщик получает `created=False`).
  Регистрация на сайте — необратимое внешнее действие: kind=`registration`, safety=`nonrepeatable` (B30).
- Журнал шагов — артефакты (C17), как очередь сборщика (`integrator_queue`): JSON-версии с пином
  `kind='journal'`, `ref_id = uuid5(claim_key)`; чтение сливает ВСЕ закреплённые версии (union по записям),
  поэтому конкурентные записи двух писателей не теряются. Артефакты неизменны (CAS) — журнал append-only.

Секретов в ключе и журнале нет: ключ — sha256 от канонической тройки, записи журнала — шаги и факты
(письмо-носитель почты в ключ не входит значением, входит её хэш вместе с остальным; B1/B6/B7).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.models.artifacts import ArtifactPinRow, ArtifactRow
from swarmdeck.services import operations
from swarmdeck.services.artifacts import ArtifactStorage, pin_artifact, put_artifact
from swarmdeck.wire.c17_artifacts import ArtifactClassification, ArtifactState, PinKind
from swarmdeck.wire.enums import OperationKind, OperationSafety
from swarmdeck.wire.errors import ErrorCode, SwarmError

CLAIM_SCOPE = "claim"  # workflow_scope защёлки в external_operations
JOURNAL_KIND = "claim_journal"  # маркер payload артефакта журнала
# Канонический порядок шагов конвейера claim: маршрут решён → прокси/расходник зарезервированы →
# регистрация отправлена → подтверждение (почта/капча) → verifier подтвердил ключ → запись в реестр vault-keeper'а.
PIPELINE_STEPS = ("route", "reserve", "register", "confirm", "verify", "vault")
STEP_STATES = ("started", "step", "done", "failed", "blocked")
_STEP_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_JOURNAL_NS = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/claim-idempotency")
_MAX_COMPONENT_CHARS = 300


# ---- Ключ идемпотентности (чистые функции) -----------------------------------------------------------------


def _norm(value: str, field_name: str) -> str:
    """Канонизация компонента ключа: обрезка, схлопывание пробелов, нижний регистр, пробелы вокруг '|'
    (разделитель частей оффера) — иначе «та же почта» с другим регистром дала бы другой ключ
    и повторная регистрация прошла бы мимо защёлки."""
    text = re.sub(r"\s*\|\s*", "|", " ".join(str(value).split()).lower())
    if not text:
        raise SwarmError(ErrorCode.validation_error, f"пустой компонент ключа claim: {field_name}")
    return text[:_MAX_COMPONENT_CHARS]


def offer_ref(terms: Any) -> str:
    """Стабильная ссылка на оффер по его термам: совпадает с идентичностью оффера находок
    (service_id + offer_kind + plan_ref + campaign_ref), а не с URL — utm-метки не порождают «новый» оффер."""
    kind = getattr(terms.offer_kind, "value", terms.offer_kind)
    return "|".join(
        [str(terms.service_id), str(kind), str(terms.plan_ref or ""), str(terms.campaign_ref or "")]
    )


def claim_key(*, service: str, account: str, offer: str) -> str:
    """Ключ идемпотентности claim-задачи: sha256 от канонической тройки (сервис + аккаунт-почта + оффер)."""
    triple = "\n".join((_norm(service, "service"), _norm(account, "account"), _norm(offer, "offer")))
    return "claim:" + hashlib.sha256(triple.encode("utf-8")).hexdigest()


def key_ref_id(key: str) -> uuid.UUID:
    """Детерминированный UUID ключа — ref_id пина журнала (journal-артефакты ключа находятся по нему)."""
    if not isinstance(key, str) or not re.fullmatch(r"claim:[0-9a-f]{64}", key):
        raise SwarmError(ErrorCode.validation_error, "некорректный ключ claim")
    return uuid.uuid5(_JOURNAL_NS, key)


# ---- Защёлка от дублей и гонок (C04, без новых таблиц) ------------------------------------------------------


@dataclass(frozen=True)
class ClaimGate:
    """Итог постановки ключа: `created=True` — ключ поставлен впервые (этот вызов ведёт прогон);
    `created=False` — ключ уже есть, повторная постановка не создаёт новый прогон (B30)."""

    key: str
    operation_id: uuid.UUID
    created: bool
    state: str


async def begin_claim(session: AsyncSession, *, service: str, account: str, offer: str) -> ClaimGate:
    """Атомарно ставит ключ идемпотентности. Тот же ключ — та же операция: повтор безопасен и не дублирует
    прогон; гонку двух постановок решает уникальный индекс БД (создан ровно один)."""
    key = claim_key(service=service, account=account, offer=offer)
    arguments_hash = "sha256:" + hashlib.sha256(
        "\n".join((_norm(service, "service"), _norm(account, "account"), _norm(offer, "offer"))).encode("utf-8")
    ).hexdigest()
    prepared = await operations.prepare(
        session,
        kind=OperationKind.registration,
        safety=OperationSafety.nonrepeatable,
        logical_action_key=key,
        arguments_hash=arguments_hash,
        workflow_scope=CLAIM_SCOPE,
    )
    return ClaimGate(
        key=key,
        operation_id=prepared.operation.operation_id,
        created=prepared.created,
        state=prepared.operation.state,
    )


# ---- Журнал попыток (артефакты C17, append-only) ------------------------------------------------------------


@dataclass(frozen=True)
class JournalEntry:
    """Одна запись журнала попытки: кто (actor/claim_id), когда (at), до какого шага дошёл (step), итог (state).

    state: started — попытка начата; step — шаг успешно пройден (прогресс); done — вся связка завершена;
    failed — шаг провален; blocked — заблокировано (ждёт владельца/сверки). detail — факты шага без секретов.
    """

    seq: int
    step: str
    state: str
    at: str
    actor: str
    claim_id: str | None
    detail: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "step": self.step,
            "state": self.state,
            "at": self.at,
            "actor": self.actor,
            "claim_id": self.claim_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ClaimProgress:
    """Свод прогресса по ключу: что уже сделано, откуда продолжать, подтверждён ли ключ verifier'ом."""

    key: str
    status: str  # none | in_progress | done | failed | blocked
    entries: tuple[JournalEntry, ...]
    done_steps: tuple[str, ...]  # в каноническом порядке PIPELINE_STEPS
    next_step: str | None  # отсюда продолжается повтор, None — продолжать нечего
    verification: dict[str, Any] | None  # detail последней успешной записи verify


def _entry_fingerprint(entry: JournalEntry) -> tuple[Any, ...]:
    return (
        entry.seq,
        entry.step,
        entry.state,
        entry.at,
        entry.actor,
        entry.claim_id,
        json.dumps(entry.detail, ensure_ascii=False, sort_keys=True),
    )


def _parse_entries(payload: Any) -> list[JournalEntry]:
    if not isinstance(payload, dict) or payload.get("kind") != JOURNAL_KIND:
        return []
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return []
    parsed: list[JournalEntry] = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        try:
            seq = int(raw["seq"])
            step = str(raw["step"])
            state = str(raw["state"])
            at = str(raw["at"])
            actor = str(raw.get("actor") or "")
        except (KeyError, TypeError, ValueError):
            continue
        if state not in STEP_STATES or not _STEP_RE.fullmatch(step):
            continue
        claim_id = raw.get("claim_id")
        detail = raw.get("detail")
        parsed.append(
            JournalEntry(
                seq=seq,
                step=step,
                state=state,
                at=at,
                actor=actor,
                claim_id=str(claim_id) if isinstance(claim_id, str) and claim_id else None,
                detail=dict(detail) if isinstance(detail, dict) else {},
            )
        )
    return parsed


async def journal(session: AsyncSession, storage: ArtifactStorage, *, owner_id: uuid.UUID, key: str) -> list[JournalEntry]:
    """Все записи журнала ключа: чтение сливает ВСЕ закреплённые версии (union), поэтому конкурентные
    записи двух писателей не теряются; дубликаты (одна версия, записанная дважды) схлопываются."""
    ref_id = key_ref_id(key)
    rows = (
        await session.scalars(
            select(ArtifactRow)
            .join(ArtifactPinRow, ArtifactPinRow.artifact_id == ArtifactRow.artifact_id)
            .where(
                ArtifactPinRow.owner_id == owner_id,
                ArtifactPinRow.kind == PinKind.journal.value,
                ArtifactPinRow.ref_id == ref_id,
                ArtifactRow.owner_id == owner_id,
                ArtifactRow.state == ArtifactState.available.value,
            )
            .order_by(ArtifactRow.created_at, ArtifactRow.artifact_id)
        )
    ).all()
    merged: dict[tuple[Any, ...], JournalEntry] = {}
    for row in rows:
        with storage.open_verified(
            owner_id=row.owner_id,
            classification=row.classification,
            digest=row.content_digest,
            expected_bytes=row.bytes,
        ) as blob:
            try:
                payload = json.loads(blob.read().decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
        if not isinstance(payload, dict) or payload.get("claim_key") != key:  # чужой ключ — не наш журнал
            continue
        for entry in _parse_entries(payload):
            merged.setdefault(_entry_fingerprint(entry), entry)
    return sorted(merged.values(), key=lambda e: (e.seq, e.at, e.step))


async def progress(session: AsyncSession, storage: ArtifactStorage, *, owner_id: uuid.UUID, key: str) -> ClaimProgress:
    """Свод по ключу: пройденные шаги, следующий шаг (повтор — продолжение с него, а не с нуля), итог."""
    entries = await journal(session, storage, owner_id=owner_id, key=key)
    done = {e.step for e in entries if e.state in ("step", "done")}
    done_steps = tuple(step for step in PIPELINE_STEPS if step in done)
    if not entries:
        status = "none"
    else:
        last = entries[-1]
        status = {"started": "in_progress", "step": "in_progress"}.get(last.state, last.state)
    verification: dict[str, Any] | None = None
    for entry in reversed(entries):
        if entry.step == "verify" and entry.state == "done":
            verification = dict(entry.detail)
            break
    if status == "done":
        next_step = None
    elif status == "none":
        next_step = PIPELINE_STEPS[0]
    else:
        next_step = next((step for step in PIPELINE_STEPS if step not in done), None)
    return ClaimProgress(
        key=key,
        status=status,
        entries=tuple(entries),
        done_steps=done_steps,
        next_step=next_step,
        verification=verification,
    )


def resume_hint(state: ClaimProgress) -> str:
    """Человеко- и агенто-читаемая точка продолжения для повторного прогона (в текст цели браузерного агента)."""
    if state.status == "none":
        return "запуск с нуля: пройденных шагов нет"
    if state.status == "done":
        return "уже получено (done): повторный прогон не нужен"
    done = ", ".join(state.done_steps) if state.done_steps else "—"
    nxt = state.next_step or "все шаги пройдены, ждём итог"
    return f"продолжить с шага «{nxt}»; уже пройдены: {done}; итог прошлого прогона: {state.status}"


async def append_step(
    sm: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    key: str,
    step: str,
    state: str,
    actor: str = "claim-pipeline",
    claim_id: uuid.UUID | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Добавляет запись в журнал ключа (новая версия артефакта + пин). Своя короткая транзакция:
    вызывается ПОСЛЕ фиксации шага, а не внутри чужой (put_artifact не работает из чужой транзакции)."""
    if state not in STEP_STATES:
        raise SwarmError(ErrorCode.validation_error, f"state не из {STEP_STATES}")
    if not _STEP_RE.fullmatch(step):
        raise SwarmError(ErrorCode.validation_error, "step")
    if not actor or not actor.strip() or len(actor) > 80:
        raise SwarmError(ErrorCode.validation_error, "actor")
    note = dict(detail or {})
    if len(json.dumps(note, ensure_ascii=False)) > 4000:
        raise SwarmError(ErrorCode.validation_error, "detail слишком велик")
    async with sm() as session:
        current = await journal(session, storage, owner_id=owner_id, key=key)
    seq = max((e.seq for e in current), default=0) + 1
    entry = JournalEntry(
        seq=seq,
        step=step,
        state=state,
        at=datetime.now(UTC).isoformat(),
        actor=actor.strip(),
        claim_id=str(claim_id) if claim_id is not None else None,
        detail=note,
    )
    payload = {
        "kind": JOURNAL_KIND,
        "claim_key": key,
        "entries": [*(e.as_dict() for e in current), entry.as_dict()],
    }
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    async with sm() as session:
        artifact = await put_artifact(
            session,
            storage,
            owner_id=owner_id,
            created_by=created_by,
            content=content,
            mime_type="application/json",
            classification=ArtifactClassification.owner_private,
        )
        await pin_artifact(
            session, owner_id=owner_id, artifact_id=artifact.artifact_id, kind=PinKind.journal, ref_id=key_ref_id(key)
        )
        await session.commit()
    return entry.as_dict()


# ---- Стык claim-verifier → vault-keeper ---------------------------------------------------------------------


async def record_verification(
    sm: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    key: str,
    alive: bool,
    credits: str | None = None,
    evidence_ref: str | None = None,
    actor: str = "claim-verifier",
) -> dict[str, Any]:
    """Фиксирует факт «ключ жив, кредиты начислены» ДО записи в реестр: без этой записи vault-keeper
    ключ не регистрирует (см. `verified_fact`). alive=False — честный провал проверки (state=failed)."""
    detail: dict[str, Any] = {"alive": bool(alive)}
    if credits:
        detail["credits"] = str(credits)[:120]
    if evidence_ref:
        detail["evidence_ref"] = str(evidence_ref)[:120]
    return await append_step(
        sm,
        storage,
        owner_id=owner_id,
        created_by=created_by,
        key=key,
        step="verify",
        state="done" if alive else "failed",
        actor=actor,
        detail=detail,
    )


async def verified_fact(
    session: AsyncSession, storage: ArtifactStorage, *, owner_id: uuid.UUID, key: str
) -> dict[str, Any] | None:
    """Интерфейс для vault-keeper'а: факт подтверждения ключа или None. Реестр пополняется ТОЛЬКО при
    непустом ответе — «ключ жив, кредиты начислены» зафиксировано verifier'ом до записи в реестр."""
    state = await progress(session, storage, owner_id=owner_id, key=key)
    if state.verification is None or state.verification.get("alive") is not True:
        return None
    entry = next(e for e in reversed(state.entries) if e.step == "verify" and e.state == "done")
    return {
        "claim_key": key,
        "alive": True,
        "credits": state.verification.get("credits"),
        "evidence_ref": state.verification.get("evidence_ref"),
        "verified_at": entry.at,
        "verified_by": entry.actor,
    }
