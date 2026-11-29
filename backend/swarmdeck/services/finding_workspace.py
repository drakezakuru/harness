"""Папка находки: `<root>/<finding_id>/` — оффер, доказательства, попытки claim и задачи агентов.

Корень: `SWARMDECK_FINDINGS_DIR`, иначе `<SWARMDECK_ARTIFACT_DIR>/findings`. Оба не заданы — папки не ведутся
(функции возвращают `None`), работа роя не ломается. Сюда попадают только уже очищенные данные: секреты
отсекаются выше по стеку (`assert_no_secrets` в `ingest_finding`), ключи в источнике заменяются флагом.

Запись атомарная (tmp рядом + `os.replace`), каталог `0700`, файлы `0600`. Повторная синхронизация без
изменений ничего не переписывает: отпечаток лежит в `.sync.json`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.claims import ClaimAttempt
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.findings import (
    EvidenceRow,
    FindingEvidenceRow,
    FindingRow,
    OfferRevisionRow,
)

MAX_PREVIEW_BYTES = 20_000
MAX_FILES = 200
_SLUG = re.compile(r"[^a-zA-Z0-9._-]+")
_FINGERPRINT = ".sync.json"
_DOCUMENTS = ("README.md", "offer.md", "offer.json", "attempts/claim.json", "waits.json")


def workspace_root() -> Path | None:
    explicit = os.environ.get("SWARMDECK_FINDINGS_DIR", "").strip()
    if explicit:
        return Path(explicit)
    artifacts = os.environ.get("SWARMDECK_ARTIFACT_DIR", "").strip()
    if artifacts:
        return Path(artifacts) / "findings"
    return None


def finding_dir(finding_id: uuid.UUID | str) -> Path | None:
    root = workspace_root()
    if root is None:
        return None
    return root / str(uuid.UUID(str(finding_id)))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    handle, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _slug(value: str, fallback: str = "item") -> str:
    cleaned = _SLUG.sub("-", value).strip("-.")
    return (cleaned or fallback)[:80]


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str)


def render_offer_md(offer: Mapping[str, Any]) -> str:
    terms = offer.get("terms") or {}
    assessment = offer.get("assessment") or {}
    lines = [f"# {terms.get('service_name') or 'Находка'}", ""]
    if terms.get("description"):
        lines += ["## Что дают", "", str(terms["description"]), ""]
    amounts = []
    for amount in terms.get("amounts") or []:
        if not isinstance(amount, Mapping):
            continue
        value = amount.get("amount")
        unit = amount.get("unit") or ""
        period = amount.get("period")
        suffix = "" if period in (None, "unknown") else f"/{period}"
        amounts.append(f"- {value if value is not None else 'сумма неизвестна'} {unit}{suffix}".rstrip())
    lines += ["## Сколько", "", *(amounts or ["- суммы неизвестны"]), ""]
    lines += [
        "## Условия",
        "",
        f"- карта: {terms.get('card_requirement') or 'неизвестно'}",
        f"- нужна регистрация: {terms.get('signup_required')}",
        f"- срок: {terms.get('expires_at') or 'без срока'}",
        f"- официальный URL: {terms.get('canonical_url') or '—'}",
        "",
        "## Оценка",
        "",
        f"- ценность: {assessment.get('worth_score')}",
        f"- усилие: {assessment.get('effort_score')}",
        "",
        "## Состояние",
        "",
        f"- статус карточки: {offer.get('status')}",
        f"- проверка: {offer.get('verification_status')}",
        f"- ревизия предложения: {offer.get('offer_revision_id')}",
        f"- изменение: {offer.get('change_summary') or '—'}",
        "",
    ]
    return "\n".join(lines)


def render_readme(offer: Mapping[str, Any], evidence: Sequence[Mapping[str, Any]],
                  attempts: Sequence[Mapping[str, Any]], tasks: Sequence[Mapping[str, Any]],
                  waits: Sequence[Mapping[str, Any]]) -> str:
    terms = offer.get("terms") or {}
    lines = [
        f"# Находка {offer.get('finding_id')}",
        "",
        f"**Оффер:** {terms.get('service_name') or '—'}",
        f"**URL:** {terms.get('canonical_url') or '—'}",
        f"**Статус:** {offer.get('status')} / проверка: {offer.get('verification_status')}",
        "",
        "## Файлы",
        "",
        "- `offer.md` — что дают и на каких условиях",
        "- `offer.json` — машинные данные карточки",
        "- `evidence/` — доказательства из источников",
        "- `attempts/claim.json` — попытки получения",
        "- `tasks/` — задачи агентов и их итог",
        "- `waits.json` — вопросы агентов и ответы",
        "",
        f"## Доказательства: {len(evidence)}",
        "",
    ]
    for item in evidence[:20]:
        lines.append(f"- {_iso(item.get('observed_at')) or '—'} · {item.get('observation_status') or '—'} · {item.get('url') or '—'}")
    lines += ["", f"## Попытки получения: {len(attempts)}", ""]
    for item in attempts:
        lines.append(f"- {_iso(item.get('created_at')) or '—'} · {item.get('state')} · {item.get('route')} · {item.get('note') or '—'}")
    lines += ["", f"## Задачи агентов: {len(tasks)}", ""]
    for item in tasks:
        lines.append(
            f"- `{item.get('id')}` · {item.get('state')} · {item.get('result_outcome') or '—'} · {(item.get('goal') or '')[:120]}"
        )
    if waits:
        lines += ["", f"## Вопросы агентов: {len(waits)}", ""]
        for item in waits:
            answer = item.get("answer") or {}
            lines.append(
                f"- {item.get('created_at') or '—'} · {(item.get('question') or '')[:160]} → "
                f"{answer.get('text') or answer.get('choice_id') or ('ответа нет' if not item.get('satisfied') else '—')}"
            )
    lines.append("")
    return "\n".join(lines)


def _fingerprint(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def write_finding(
    finding_id: uuid.UUID | str,
    *,
    offer: Mapping[str, Any],
    evidence: Sequence[Mapping[str, Any]] = (),
    attempts: Sequence[Mapping[str, Any]] = (),
    tasks: Sequence[Mapping[str, Any]] = (),
    waits: Sequence[Mapping[str, Any]] = (),
) -> Path | None:
    """Записать папку находки. Ошибки файловой системы не поднимаются наружу: синхронизация не должна ронять задачу."""
    directory = finding_dir(finding_id)
    if directory is None:
        return None
    payload = {
        "offer": offer,
        "evidence": list(evidence),
        "attempts": list(attempts),
        "tasks": list(tasks),
        "waits": list(waits),
    }
    digest = _fingerprint(payload)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        fingerprint_file = directory / _FINGERPRINT
        if fingerprint_file.is_file() and fingerprint_file.read_text(encoding="utf-8").strip() == digest:
            return directory
        _atomic_write(directory / "offer.json", _json(offer))
        _atomic_write(directory / "offer.md", render_offer_md(offer))
        _atomic_write(directory / "README.md", render_readme(offer, evidence, attempts, tasks, waits))
        _atomic_write(directory / "attempts" / "claim.json", _json(list(attempts)))
        _atomic_write(directory / "waits.json", _json(list(waits)))
        evidence_dir = directory / "evidence"
        evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(evidence_dir, 0o700)
        wanted: set[str] = set()
        for index, item in enumerate(evidence, start=1):
            name = f"{index:02d}-{_slug(str(item.get('source_kind') or 'evidence'))}.md"
            wanted.add(name)
            body = [
                f"# Доказательство {index}",
                "",
                f"- URL: {item.get('url') or '—'}",
                f"- источник: {item.get('source_kind') or '—'}",
                f"- наблюдение: {item.get('observation_status') or '—'}",
                f"- классификация: {item.get('classification') or '—'}",
                f"- время: {_iso(item.get('observed_at')) or '—'}",
                f"- селектор: {item.get('quote_locator') or '—'}",
                "",
                "## Цитата",
                "",
                str(item.get("quote") or "—"),
                "",
                "## Интерпретация",
                "",
                str(item.get("interpretation") or "—"),
                "",
            ]
            _atomic_write(evidence_dir / name, "\n".join(body))
        for stale in evidence_dir.iterdir():
            if stale.is_file() and stale.name not in wanted:
                stale.unlink(missing_ok=True)
        tasks_dir = directory / "tasks"
        tasks_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(tasks_dir, 0o700)
        wanted_tasks: set[str] = set()
        for item in tasks:
            name = f"{_slug(str(item.get('id')), 'task')}.json"
            wanted_tasks.add(name)
            _atomic_write(tasks_dir / name, _json(item))
        for stale in tasks_dir.iterdir():
            if stale.is_file() and stale.name not in wanted_tasks:
                stale.unlink(missing_ok=True)
        _atomic_write(fingerprint_file, digest + "\n")
        return directory
    except OSError:
        return None


def read_index(finding_id: uuid.UUID | str) -> dict[str, Any]:
    """Содержимое папки для панели: список файлов и превью основных документов."""
    directory = finding_dir(finding_id)
    if directory is None:
        return {"enabled": False, "folder": None, "files": [], "documents": {}}
    files: list[dict[str, Any]] = []
    if directory.is_dir():
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or path.name == _FINGERPRINT:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append(
                {
                    "path": str(path.relative_to(directory)),
                    "bytes": stat.st_size,
                    "modified_at": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                }
            )
            if len(files) >= MAX_FILES:
                break
    documents: dict[str, str] = {}
    for name in _DOCUMENTS:
        path = directory / name
        try:
            documents[name] = path.read_text(encoding="utf-8", errors="replace")[:MAX_PREVIEW_BYTES]
        except OSError:
            continue
    return {"enabled": True, "folder": str(directory), "files": files, "documents": documents}


async def _offer_payload(session: AsyncSession, finding: FindingRow) -> dict[str, Any]:
    revision = await session.get(OfferRevisionRow, finding.offer_revision_id, populate_existing=True)
    terms = dict(revision.terms) if revision is not None else {}
    assessment = dict(revision.assessment) if revision is not None else {}
    return {
        "finding_id": str(finding.finding_id),
        "revision": finding.revision,
        "status": finding.status,
        "favorite": finding.favorite,
        "verification_status": finding.verification_status,
        "verified_at": _iso(finding.verified_at),
        "offer_identity_id": str(finding.offer_identity_id),
        "offer_revision_id": str(finding.offer_revision_id),
        "change_summary": None if revision is None else revision.change_summary,
        "terms": terms,
        "assessment": assessment,
    }


async def _evidence_payload(session: AsyncSession, finding_id: uuid.UUID) -> list[dict[str, Any]]:
    rows = (
        await session.scalars(
            select(EvidenceRow)
            .join(FindingEvidenceRow, FindingEvidenceRow.evidence_id == EvidenceRow.evidence_id)
            .where(FindingEvidenceRow.finding_id == finding_id)
            .order_by(EvidenceRow.observed_at, EvidenceRow.evidence_id)
        )
    ).all()
    return [
        {
            "evidence_id": str(row.evidence_id),
            "url": row.url,
            "source_kind": row.source_kind,
            "observation_status": row.observation_status,
            "classification": row.classification,
            "observed_at": _iso(row.observed_at),
            "quote": row.quote,
            "quote_locator": row.quote_locator,
            "interpretation": row.interpretation,
            "credentials_redacted": row.credentials_redacted,
        }
        for row in rows
    ]


async def sync_one(session: AsyncSession, finding: FindingRow) -> Path | None:
    offer = await _offer_payload(session, finding)
    evidence = await _evidence_payload(session, finding.finding_id)
    attempts = (
        await session.scalars(
            select(ClaimAttempt).where(ClaimAttempt.finding_id == finding.finding_id).order_by(ClaimAttempt.created_at)
        )
    ).all()
    attempts_payload = [
        {
            "claim_id": str(row.claim_id),
            "state": row.state,
            "route": row.route,
            "reasons": list(row.reasons or []),
            "task_id": None if row.task_id is None else str(row.task_id),
            "proxy_id": None if row.proxy_id is None else str(row.proxy_id),
            "consumable_id": None if row.consumable_id is None else str(row.consumable_id),
            "note": row.note,
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
        }
        for row in attempts
    ]
    task_ids = [row.task_id for row in attempts if row.task_id is not None]
    tasks_payload: list[dict[str, Any]] = []
    waits_payload: list[dict[str, Any]] = []
    if task_ids:
        task_rows = (await session.scalars(select(Task).where(Task.id.in_(task_ids)))).all()
        tasks_payload = [
            {
                "id": str(row.id),
                "state": row.state,
                "role": row.role,
                "goal": row.goal,
                "result_outcome": row.result_outcome,
                "result": row.result,
                "created_at": _iso(row.created_at),
                "updated_at": _iso(row.updated_at),
            }
            for row in task_rows
        ]
        from swarmdeck.core.models.core import (
            TaskWait,  # локально: модель нужна только ради ожиданий
        )

        wait_rows = (
            await session.scalars(select(TaskWait).where(TaskWait.task_id.in_(task_ids)).order_by(TaskWait.created_at))
        ).all()
        waits_payload = [
            {
                "wait_id": str(row.wait_id),
                "task_id": str(row.task_id),
                "reason": row.reason,
                "question": row.question,
                "choices": row.choices,
                "answer": row.answer,
                "satisfied": row.satisfied,
                "created_at": _iso(row.created_at),
                "satisfied_at": _iso(row.satisfied_at),
            }
            for row in wait_rows
        ]
    return write_finding(
        finding.finding_id,
        offer=offer,
        evidence=evidence,
        attempts=attempts_payload,
        tasks=tasks_payload,
        waits=waits_payload,
    )


async def sync_all(session: AsyncSession, *, limit: int = 500) -> dict[str, int]:
    """Синхронизировать папки находок. Идемпотентно: неизменившиеся не перезаписываются."""
    if workspace_root() is None:
        return {"enabled": 0, "written": 0, "failed": 0}
    rows = (
        await session.scalars(
            select(FindingRow).order_by(FindingRow.last_seen_at.desc().nullslast(), FindingRow.finding_id).limit(limit)
        )
    ).all()
    written = failed = 0
    for row in rows:
        try:
            result = await sync_one(session, row)
            written += 1 if result is not None else 0
        except Exception:  # noqa: BLE001 — одна сломанная карточка не останавливает обход
            failed += 1
    return {"enabled": 1, "written": written, "failed": failed}
