"""Вердикт `finding-researcher`: разбор итогового отчёта задачи и запись в карточку находки.

`finding_stages` читает `offer_revisions.assessment.verdict`, но писателя этого поля не было:
роль отрабатывала, отчёт уходил в `tasks.result.summary` и всё. Гейт claim не проходил никогда.

Почему разбор текста, а не новая команда. Итог задачи — уже существующий механизм любого
исполнителя (`tasks.finish_task` пишет `result.summary`); тем же путём `reviews` разбирает
вердикт ревьюера (`agents.report.parse_verdict`). Отдельная команда потребовала бы новой
capability, нового действия в протоколе и всё равно оставляла бы без вердикта задачи, где
модель команду не вызвала. Здесь разбор идёт от уже записанного итога, поэтому работает
для любого исполнителя и не расширяет права роли.

Куда пишем. Находка берётся из `tasks.params.finding_id` (её ставит
`royal_extras.finding_to_task`), иначе — из доказательств, которые задача привязала к
карточке (`task → evidence → finding_evidence`). Нет связи — задача помечается обработанной,
но карточка не трогается: вердикт без находки писать некуда.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import ExternalOperation, Task
from swarmdeck.core.models.findings import (
    EvidenceRow,
    FindingEvidenceRow,
    FindingRow,
    OfferRevisionRow,
)
from swarmdeck.services import findings as findings_service
from swarmdeck.services.common import db_now
from swarmdeck.services.finding_stages import Verdict
from swarmdeck.wire.c10_findings import VerificationStatus

#: Роль первого этапа пайплайна находки.
ROLE = "finding-researcher"
#: Метка в `tasks.params`: задача разобрана, повторно не берём.
MARK = "finding_verdict"
#: Старые задачи не ворошим: у вердикта есть срок, как и у самой находки.
LOOKBACK_DAYS = 7
BATCH = 25
MAX_REASONS = 5
MAX_STORED_REASONS = 16
# `OfferAssessment.reasons` — `Short` (512 байт UTF-8), а не 512 символов: кириллица занимает два байта.
_REASON_BYTES = 500

#: Вердикт в отчёте — отдельная строка. Принимаем русские подписи из промпта и английские коды.
_RU = {"стоящее": Verdict.worth, "пустышка": Verdict.empty, "нужны данные": Verdict.needs_data}
_EN = {"worth": Verdict.worth, "empty": Verdict.empty, "needs data": Verdict.needs_data}

# Между словом «вердикт» и значением — только пунктуация/разметка, но не слова:
# «не пустышка» тогда не превращается в «пустышку», а честно остаётся неразобранным.
_VERDICT_RE = re.compile(
    r"(?i)\bвердикт\b[^\wа-яё]{0,24}(?:\*\*|__)?[ \t]*(стоящее|пустышка|нужны[ \t]+данные)\b"
)
_VERDICT_EN_RE = re.compile(
    r"(?i)\b(?:verdict|вердикт)\b[^\wа-яё]{0,24}(?:\*\*|__)?[ \t]*(worth|empty|needs[ _-]?data)\b"
)
_BULLET = ("-", "*", "•")
_EDGE = " \t—–-:;,.()[]*_"  # разметка и пунктуация по краям строки, а не слова


def _clean(text: str) -> str:
    return text.strip(_EDGE)


@dataclass(frozen=True)
class ParsedReport:
    """Вердикт и причины из отчёта; `None` вместо разбора — отчёт без вердикта."""

    verdict: Verdict
    reasons: list[str]


def _clip(text: str) -> str:
    value = " ".join(text.split())
    encoded = value.encode("utf-8")
    if len(encoded) <= _REASON_BYTES:
        return value
    return encoded[:_REASON_BYTES].decode("utf-8", "ignore")


def _normalise(value: Any) -> str:
    return " ".join(str(value).strip().casefold().replace("_", " ").replace("-", " ").split())


def _value(raw: Any) -> Verdict | None:
    if not isinstance(raw, str):
        return None
    key = _normalise(raw)
    return _RU.get(key) or _EN.get(key)


def _json_report(summary: str) -> ParsedReport | None:
    """Отчёт мог прийти готовым JSON-объектом — берём вердикт оттуда, без угадывания."""
    raw = summary.strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    verdict = _value(data.get("verdict"))
    if verdict is None and isinstance(data.get("report"), dict):
        verdict = _value(data["report"].get("verdict"))
    if verdict is None:
        return None
    reasons = data.get("reasons")
    if not isinstance(reasons, list) and isinstance(data.get("report"), dict):
        reasons = data["report"].get("reasons")
    cleaned = [_clip(item) for item in reasons if isinstance(item, str) and item.strip()] if isinstance(reasons, list) else []
    return ParsedReport(verdict, cleaned[:MAX_REASONS] or [_default_reason(verdict)])


def _default_reason(verdict: Verdict) -> str:
    return f"вердикт проверяльщика: {verdict.value}"


def _reasons_after(text: str, end: int, verdict: Verdict) -> list[str]:
    """Причины из того, что написано после строки вердикта: хвост строки и пункты «- …»."""
    lines = text[end:].splitlines()
    reasons: list[str] = []
    head = _clean(lines[0]) if lines else ""
    if head and not head.startswith("#"):
        reasons.append(head)
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            if reasons:
                break
            continue
        if stripped.startswith("#"):
            if reasons:
                break
            continue
        if stripped.startswith(_BULLET):
            reasons.append(_clean(stripped[1:]))
        elif reasons:
            break
        else:
            reasons.append(_clean(stripped))
        if len(reasons) >= MAX_REASONS:
            break
    cleaned = [_clip(item) for item in reasons if item and not item.startswith("#")]
    return cleaned[:MAX_REASONS] or [_default_reason(verdict)]


def parse_report(summary: str | None) -> ParsedReport | None:
    """Вердикт из итога задачи; `None` — вердикта в отчёте нет (это не ошибка разбора).

    Берём **последнее** упоминание: отчёт заканчивается итоговым вердиктом, а в начале
    модели любят пересказывать задание. Неизвестные формулировки не угадываем."""
    raw = summary or ""
    parsed = _json_report(raw)
    if parsed is not None:
        return parsed
    matches: list[tuple[int, re.Match[str], dict[str, Verdict]]] = []
    for regex, mapping in ((_VERDICT_RE, _RU), (_VERDICT_EN_RE, _EN)):
        for match in regex.finditer(raw):
            matches.append((match.start(), match, mapping))
    if not matches:
        return None
    _, match, mapping = max(matches, key=lambda item: item[0])
    verdict = mapping[_normalise(match.group(1))]
    return ParsedReport(verdict, _reasons_after(raw, match.end(), verdict))


def _merged_reasons(existing: Any, incoming: list[str]) -> list[str]:
    result: list[str] = []
    for item in [*(existing if isinstance(existing, list) else []), *incoming]:
        if not isinstance(item, str):
            continue
        text = _clip(item)
        if text and text not in result:
            result.append(text)
    return result[-MAX_STORED_REASONS:]


async def apply_verdict(
    session: AsyncSession,
    finding: FindingRow,
    verdict: Verdict,
    reasons: list[str],
) -> bool:
    """Пишет вердикт в ревизию и состояние проверки карточки; True — что-то изменилось.

    `worth` — условия проверены: `confirmed_terms` (+ `verified_at`, этого требует
    `ck_findings_verified`). `needs_data` — уверенного ответа нет: `unconfirmed`.
    `empty` — карточка закрыта вердиктом; состояние проверки не трогаем, чтобы не
    стирать чужие отметки (на гейт claim всё равно влияет только `verdict`)."""
    revision = await session.get(OfferRevisionRow, finding.offer_revision_id, populate_existing=True)
    if revision is None:
        return False
    stored = revision.assessment if isinstance(revision.assessment, dict) else {}
    assessment = dict(stored)
    merged = _merged_reasons(assessment.get("reasons"), reasons)
    changed = assessment.get("verdict") != verdict.value or merged != list(assessment.get("reasons") or [])
    assessment["verdict"] = verdict.value
    assessment["reasons"] = merged
    revision.assessment = assessment

    now = await db_now(session)
    if verdict is Verdict.worth:
        status, verified_at = VerificationStatus.confirmed_terms.value, now
    elif verdict is Verdict.needs_data:
        status, verified_at = VerificationStatus.unconfirmed.value, None
    else:
        status, verified_at = finding.verification_status, finding.verified_at
    if (status, verified_at) != (finding.verification_status, finding.verified_at):
        finding.verification_status, finding.verified_at = status, verified_at
        changed = True
    if changed:
        finding.revision += 1
        await session.flush()
        await findings_service._emit_changed(session, finding)
    return changed


async def _linked_finding(session: AsyncSession, task: Task) -> FindingRow | None:
    """Находка задачи: явная ссылка из постановки, иначе единственная карточка её доказательств."""
    raw = (task.params or {}).get("finding_id")
    if raw is not None:
        try:
            finding_id = uuid.UUID(str(raw))
        except (TypeError, ValueError, AttributeError):
            return None
        finding = await session.get(FindingRow, finding_id, populate_existing=True)
        return finding if finding is not None and finding.owner_id == task.created_by else None
    rows = (await session.scalars(
        select(FindingRow.finding_id)
        .join(FindingEvidenceRow, FindingEvidenceRow.finding_id == FindingRow.finding_id)
        .join(EvidenceRow, EvidenceRow.evidence_id == FindingEvidenceRow.evidence_id)
        .join(ExternalOperation, ExternalOperation.operation_id == EvidenceRow.operation_id)
        .where(ExternalOperation.task_id == task.id, FindingRow.owner_id == task.created_by)
        .distinct()
        .limit(2)
    )).all()
    if len(rows) != 1:  # ноль — писать некуда; больше одной — один вердикт не про все карточки
        return None
    return await session.get(FindingRow, rows[0], populate_existing=True)


async def sync(
    session: AsyncSession,
    *,
    limit: int = BATCH,
    now: datetime | None = None,
) -> dict[str, int]:
    """Разобрать завершённые задачи роли и записать вердикты. Идемпотентно: задача помечается в `params`."""
    moment = now or await db_now(session)
    tasks = (await session.scalars(
        select(Task)
        .where(
            Task.role == ROLE,
            Task.state == "done",
            Task.result_outcome.in_(("completed", "partial")),
            Task.updated_at >= moment - timedelta(days=LOOKBACK_DAYS),
            ~Task.params.has_key(MARK),
        )
        .order_by(Task.updated_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )).all()
    counts = {"tasks": 0, "applied": 0, "unlinked": 0}
    for task in tasks:
        counts["tasks"] += 1
        finding = await _linked_finding(session, task)
        if finding is None:
            counts["unlinked"] += 1
            task.params = {
                **(task.params or {}),
                MARK: {"state": "unlinked", "verdict": None, "finding_id": None, "at": moment.isoformat()},
            }
            continue
        parsed = parse_report((task.result or {}).get("summary"))
        verdict = parsed.verdict if parsed is not None else Verdict.needs_data
        reasons = parsed.reasons if parsed is not None else ["в отчёте нет вердикта: нужен разбор владельца"]
        await apply_verdict(session, finding, verdict, reasons)
        counts["applied"] += 1
        task.params = {
            **(task.params or {}),
            MARK: {
                "state": "applied",
                "verdict": verdict.value,
                "finding_id": str(finding.finding_id),
                "at": moment.isoformat(),
            },
        }
    await session.flush()
    return counts
