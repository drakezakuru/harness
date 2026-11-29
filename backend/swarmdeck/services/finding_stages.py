"""Три этапа обработки находки: проверить → забрать → сверить.

Решение владельца 2026-10-20: пайплайн находки разделён на три роли, и каждая
следующая начинается только после успеха предыдущей.

1. `finding-researcher` — выясняет всё по офферу, ничего не регистрирует.
   Вердикт: `стоящее` / `пустышка` / `нужны данные`.
2. `finding-claimer` — идёт и забирает. Стартует **только** при вердикте `стоящее`.
3. `finding-auditor` — сверяет результат. Стартует только после `получено`.

Гейт — не формальность: без него забиратель пойдёт по пустышке и потратит
расходники (почту, карту, прокси) на оффер, который ничего не даёт.

Состояние этапов хранится в `findings.verification_status` (проверка) и
`findings.status` (получение), без новых таблиц:

| Этап | Где состояние | Значения |
|---|---|---|
| researcher | `verification_status` | `unconfirmed` → `confirmed_terms` / `changed_terms` |
| claimer | `status` | `new` → `taken` / `skip` |
| auditor | результат claimer + `verified_at` | заполняется при сверке |

Вердикт researcher читается из `offer_revisions.assessment`: поле `verdict`
(`worth` / `empty` / `needs_data`). Если вердикта нет — этап не пройден.
Пишет его `services/finding_verdicts` из итогового отчёта задачи роли
(джоба `findings_verdicts`): разбор текста, а не новая команда агента.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.wire.c10_findings import FindingStatus, VerificationStatus


class Stage(StrEnum):
    research = "research"
    claim = "claim"
    audit = "audit"


class Verdict(StrEnum):
    """Вердикт проверяльщика (`finding-researcher`)."""

    worth = "worth"  # стоящее — можно забирать
    empty = "empty"  # пустышка — не тратить ресурсы
    needs_data = "needs_data"  # не хватило данных для решения


#: Русские подписи для панели и отчётов (в БД — английские коды).
VERDICT_LABEL = {
    Verdict.worth: "стоящее",
    Verdict.empty: "пустышка",
    Verdict.needs_data: "нужны данные",
}


@dataclass(frozen=True)
class GateDecision:
    """Можно ли начинать этап. `reason` пуст, если можно."""

    allowed: bool
    reason: str | None = None
    missing: str | None = None  # чего не хватает: какой этап или какое поле

    def as_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "reason": self.reason, "missing": self.missing}


def _verdict_of(assessment: dict[str, Any] | None) -> Verdict | None:
    """Вердикт из `assessment.verdict`; неизвестное значение — этап не пройден."""
    raw = (assessment or {}).get("verdict")
    if not isinstance(raw, str):
        return None
    try:
        return Verdict(raw)
    except ValueError:
        return None


async def _finding_row(session: AsyncSession, finding_id: uuid.UUID) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text(
                "SELECT f.status, f.verification_status, f.verified_at, r.assessment "
                "FROM findings f "
                "LEFT JOIN offer_revisions r ON r.offer_revision_id = f.offer_revision_id "
                "WHERE f.finding_id = :fid"
            ),
            {"fid": finding_id},
        )
    ).mappings().first()
    return None if row is None else dict(row)


async def can_claim(session: AsyncSession, finding_id: uuid.UUID) -> GateDecision:
    """Гейт этапа 2: забирать можно только после вердикта `стоящее`."""
    row = await _finding_row(session, finding_id)
    if row is None:
        return GateDecision(False, "находка не найдена", "finding")
    verdict = _verdict_of(row.get("assessment"))
    if verdict is None:
        return GateDecision(
            False,
            "проверяльщик ещё не дал вердикт: без него забирать нельзя",
            "research",
        )
    if verdict is Verdict.empty:
        return GateDecision(False, "проверяльщик признал оффер пустышкой", "verdict")
    if verdict is Verdict.needs_data:
        return GateDecision(
            False,
            "проверяльщику не хватило данных — нужен ответ владельца",
            "verdict",
        )
    if row.get("status") == FindingStatus.taken.value:
        return GateDecision(False, "оффер уже получен", "already_taken")
    if row.get("status") == FindingStatus.skip.value:
        return GateDecision(False, "находка помечена «пропустить»", "skipped")
    return GateDecision(True)


async def can_audit(session: AsyncSession, finding_id: uuid.UUID) -> GateDecision:
    """Гейт этапа 3: сверять можно только то, что забиратель считает полученным."""
    row = await _finding_row(session, finding_id)
    if row is None:
        return GateDecision(False, "находка не найдена", "finding")
    if row.get("status") != FindingStatus.taken.value:
        return GateDecision(
            False,
            "забиратель ещё не отметил получение",
            "claim",
        )
    if row.get("verified_at") is not None:
        return GateDecision(False, "результат уже сверен аудитором", "already_audited")
    return GateDecision(True)


async def can_research(session: AsyncSession, finding_id: uuid.UUID) -> GateDecision:
    """Гейт этапа 1: проверять можно всё, кроме уже пройденного и закрытого."""
    row = await _finding_row(session, finding_id)
    if row is None:
        return GateDecision(False, "находка не найдена", "finding")
    if row.get("status") == FindingStatus.skip.value:
        return GateDecision(False, "находка помечена «пропустить»", "skipped")
    if row.get("verification_status") == VerificationStatus.confirmed_terms.value:
        return GateDecision(False, "условия уже подтверждены", "already_researched")
    return GateDecision(True)


#: Гейт по этапу — единая точка для роя и панели.
GATES = {
    Stage.research: can_research,
    Stage.claim: can_claim,
    Stage.audit: can_audit,
}


async def gate_for(session: AsyncSession, stage: Stage | str, finding_id: uuid.UUID) -> GateDecision:
    try:
        resolved = Stage(stage)
    except ValueError:
        return GateDecision(False, f"неизвестный этап: {stage}", "stage")
    return await GATES[resolved](session, finding_id)


#: Роль, которая выполняет этап.
STAGE_ROLE = {
    Stage.research: "finding-researcher",
    Stage.claim: "finding-claimer",
    Stage.audit: "finding-auditor",
}
