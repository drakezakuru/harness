"""Merge-queue сборщика (integrator): приём отчётов агентов, очередь «одна ветка за раз», ведомость сборки.

Единица работы — отчёт агента по контракту `deploy/roy-preamble.txt` (п. 5) плюс список файлов заявки.
Неполный отчёт отклоняется на входе с перечнем недостающих разделов. Конфликт зон файлов решается
«кто раньше встал в очередь»: младшая заявка уходит в `deferred` с причиной, без суждения о важности.

Хранение — артефакты (C17), новых таблиц нет: каждая версия заявки — JSON-артефакт владельца,
помеченный pin'ом `operation` с известным `ref_id`; текущее состояние заявки — её последняя версия,
цепочка версий связана через `derived_from`. Ведомости сборки — markdown-артефакты под своим `ref_id`
(их читает librarian). Запись идёт через `put_artifact`, поэтому функции сами открывают сессию
(`put_artifact` отказывает внутри чужой транзакции); читает очередь один integrator, гонок нет.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.models.artifacts import ArtifactPinRow, ArtifactRow
from swarmdeck.services.artifacts import ArtifactStorage, pin_artifact, put_artifact
from swarmdeck.services.roy_wave_gate import first_claim_conflict
from swarmdeck.wire.c17_artifacts import ArtifactClassification, ArtifactState, PinKind
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time

ENTRY_KIND = "integrator_queue_entry"
QUEUE_REF_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/integrator-queue")
LEDGER_REF_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/integrator-ledger")

PENDING = "pending"
APPLYING = "applying"
DONE = "done"
REJECTED = "rejected"
DEFERRED = "deferred"
STATUSES = frozenset({PENDING, APPLYING, DONE, REJECTED, DEFERRED})
ACTIVE = frozenset({PENDING, APPLYING, DEFERRED})  # финальные (done/rejected) зоны файлов уже не держат

MAX_FILES = 200
MAX_PATH_CHARS = 500
MAX_AGENT_CHARS = 200
MAX_REASON_CHARS = 2000

# Обязательные разделы отчёта по контракту roy-preamble п. 5: (название для перечня, ключи заголовков).
REQUIRED_SECTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Что сделано (по пунктам задания)", ("что сделано",)),
    ("Полный список созданных и изменённых файлов", ("файл",)),
    ("Точки подключения дословно", ("точки подключения",)),
    ("Нужные миграции", ("миграци",)),
    ("Команды проверки и их итог", ("проверк",)),
    ("Что не вышло и почему", ("не вышло", "не удалось")),
)
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$", re.MULTILINE)


@dataclass(frozen=True)
class _Version:
    """Одна записанная версия заявки: тело JSON-артефакта плюс метаданные строки."""

    payload: dict[str, Any]
    artifact_id: str
    recorded_at: datetime


@dataclass(frozen=True)
class QueueEntry:
    """Текущее состояние заявки: последняя версия + момент постановки в очередь."""

    entry_id: str
    agent: str
    status: str
    files: tuple[str, ...]
    missing: tuple[str, ...]
    reason: str | None
    checks: tuple[dict[str, str], ...]
    version: int
    artifact_id: str
    task_id: str | None
    submitted_at: datetime
    updated_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "agent": self.agent,
            "status": self.status,
            "files": list(self.files),
            "missing": list(self.missing),
            "reason": self.reason,
            "checks": [dict(check) for check in self.checks],
            "version": self.version,
            "artifact_id": self.artifact_id,
            "task_id": self.task_id,
            "submitted_at": format_time(self.submitted_at),
            "updated_at": format_time(self.updated_at),
        }


def _sections(report: str) -> list[tuple[str, str]]:
    """(заголовок в нижнем регистре, тело) по markdown-заголовкам отчёта. Тело раздела — всё до
    следующего заголовка того же или более высокого уровня: подзаголовки — часть раздела."""
    matches = list(_HEADING_RE.finditer(report))
    found = []
    for index, match in enumerate(matches):
        level = len(match.group(1))
        end = len(report)
        for following in matches[index + 1:]:
            if len(following.group(1)) <= level:
                end = following.start()
                break
        found.append((match.group(2).lower(), report[match.end():end].strip()))
    return found


def validate_report_contract(report: str) -> list[str]:
    """Перечень недостающего в отчёте по контракту roy-preamble п. 5; пустой список — отчёт полный."""
    if not isinstance(report, str):
        raise SwarmError(ErrorCode.validation_error)
    sections = _sections(report)
    gaps: list[str] = []
    for title, keys in REQUIRED_SECTIONS:
        bodies = [body for heading, body in sections if any(key in heading for key in keys)]
        if not bodies:
            gaps.append(f"нет раздела «{title}»")
        elif not any(bodies):
            gaps.append(f"раздел «{title}» пуст")
    return gaps


def normalize_files(files: Any) -> tuple[str, ...]:
    """Относительные пути от корня репозитория: без абсолютных и «..»; дубли схлопываются, порядок хранится."""
    if not isinstance(files, (list, tuple)) or not files or len(files) > MAX_FILES:
        raise SwarmError(ErrorCode.validation_error)
    normalized: list[str] = []
    for item in files:
        if not isinstance(item, str):
            raise SwarmError(ErrorCode.validation_error)
        path = item.strip().replace("\\", "/")
        parts = PurePosixPath(path).parts
        if not path or len(path) > MAX_PATH_CHARS or path.startswith("/") or ".." in parts:
            raise SwarmError(ErrorCode.validation_error)
        if path not in normalized:
            normalized.append(path)
    return tuple(normalized)


def _first_conflict(files: tuple[str, ...], entries: list[QueueEntry]) -> tuple[QueueEntry, list[str]] | None:
    """Первая (самая ранняя) активная заявка с пересечением зон; «кто раньше встал в очередь».

    Само правило «файл за одним агентом» живёт в `roy_wave_gate.first_claim_conflict` —
    один источник правды для очереди и волнового гейта.
    """
    active = [(entry.entry_id, entry.files) for entry in entries if entry.status in ACTIVE]
    found = first_claim_conflict(files, active)
    if found is None:
        return None
    entry_id, shared = found
    for entry in entries:
        if entry.entry_id == entry_id:
            return entry, list(shared)
    return None


def _conflict_reason(blocker: QueueEntry | str, shared: Sequence[str]) -> str:
    label = blocker.entry_id if isinstance(blocker, QueueEntry) else blocker
    return (
        f"конфликт зон с более ранней заявкой {label} (кто раньше встал в очередь): "
        + ", ".join(shared)
    )[:MAX_REASON_CHARS]


def preflight(files: Any, active: Sequence[tuple[str, Sequence[str]]]) -> dict[str, Any]:
    """Предполётная проверка до запуска волны, без записи в очередь.

    `active` — уже принятые заявки в порядке поступления: `(метка, пути)`. Первая заявка
    на файл — `pending`; если файл уже чужой — `deferred` с причиной и меткой владельца.
    """
    norm_files = normalize_files(files)
    found = first_claim_conflict(norm_files, active)
    if found is None:
        return {"status": PENDING, "reason": None, "files": list(norm_files), "blocker": None}
    blocker, shared = found
    return {
        "status": DEFERRED,
        "reason": _conflict_reason(blocker, shared),
        "files": list(norm_files),
        "blocker": blocker,
    }


async def _load_entries(
    session: AsyncSession, storage: ArtifactStorage, owner_id: uuid.UUID
) -> list[QueueEntry]:
    """Состояние очереди: по каждой заявке — последняя версия; порядок — постановка в очередь."""
    rows = (
        await session.scalars(
            select(ArtifactRow)
            .join(ArtifactPinRow, ArtifactPinRow.artifact_id == ArtifactRow.artifact_id)
            .where(
                ArtifactPinRow.owner_id == owner_id,
                ArtifactPinRow.kind == PinKind.operation.value,
                ArtifactPinRow.ref_id == QUEUE_REF_ID,
                ArtifactRow.owner_id == owner_id,
                ArtifactRow.state == ArtifactState.available.value,
            )
            .order_by(ArtifactRow.created_at, ArtifactRow.artifact_id)
        )
    ).all()
    versions: dict[str, list[_Version]] = {}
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
        if not isinstance(payload, dict) or payload.get("kind") != ENTRY_KIND:
            continue
        entry_id = payload.get("entry_id")
        if isinstance(entry_id, str):
            versions.setdefault(entry_id, []).append(_Version(payload, str(row.artifact_id), row.created_at))
    entries: list[QueueEntry] = []
    for entry_id, chain in versions.items():
        chain.sort(key=lambda item: (item.payload.get("seq", 0), item.recorded_at, item.artifact_id))
        current = chain[-1].payload
        checks = current.get("checks")
        entries.append(
            QueueEntry(
                entry_id=entry_id,
                agent=str(current.get("agent") or ""),
                status=str(current.get("status") or ""),
                files=tuple(current.get("files") or ()),
                missing=tuple(current.get("missing") or ()),
                reason=current.get("reason"),
                checks=tuple(dict(check) for check in checks) if isinstance(checks, list) else (),
                version=int(current.get("seq") or 1),
                artifact_id=chain[-1].artifact_id,
                task_id=current.get("task_id"),
                submitted_at=chain[0].recorded_at,
                updated_at=chain[-1].recorded_at,
            )
        )
    entries.sort(key=lambda entry: (entry.submitted_at, entry.entry_id))
    return entries


async def _put_version(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    payload: dict[str, Any],
    ref_id: uuid.UUID,
    derived_from: str | None = None,
    mime_type: str = "application/json",
) -> str:
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    async with sessionmaker() as session:
        artifact = await put_artifact(
            session,
            storage,
            owner_id=owner_id,
            created_by=created_by,
            content=content,
            mime_type=mime_type,
            classification=ArtifactClassification.owner_private,
            derived_from=derived_from,
        )
        await pin_artifact(
            session, owner_id=owner_id, artifact_id=artifact.artifact_id, kind=PinKind.operation, ref_id=ref_id
        )
        await session.commit()
        return artifact.artifact_id


async def _transition(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    entry: QueueEntry,
    status: str,
    reason: str | None = None,
    checks: tuple[dict[str, str], ...] | None = None,
) -> QueueEntry:
    payload: dict[str, Any] = {
        "kind": ENTRY_KIND,
        "entry_id": entry.entry_id,
        "seq": entry.version + 1,
        "agent": entry.agent,
        "status": status,
        "files": list(entry.files),
        "missing": list(entry.missing),
        "reason": reason,
        "checks": list(entry.checks if checks is None else checks),
        "task_id": entry.task_id,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    artifact_id = await _put_version(
        sessionmaker,
        storage,
        owner_id=owner_id,
        created_by=created_by,
        payload=payload,
        ref_id=QUEUE_REF_ID,
        derived_from=entry.artifact_id,
    )
    now = datetime.now(UTC)
    return QueueEntry(
        entry_id=entry.entry_id,
        agent=entry.agent,
        status=status,
        files=entry.files,
        missing=entry.missing,
        reason=reason,
        checks=entry.checks if checks is None else checks,
        version=entry.version + 1,
        artifact_id=artifact_id,
        task_id=entry.task_id,
        submitted_at=entry.submitted_at,
        updated_at=now,
    )


async def submit(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    agent: str,
    report: str,
    files: Any,
    task_id: uuid.UUID | str | None = None,
) -> dict[str, Any]:
    """Приём заявки: отчёт по контракту + список файлов. Неполный отчёт — `rejected` с перечнем;
    пересечение зон с более ранней активной заявкой — `deferred` с причиной; иначе — `pending`."""
    if not isinstance(agent, str) or not agent.strip() or len(agent) > MAX_AGENT_CHARS:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(report, str) or not report.strip():
        raise SwarmError(ErrorCode.validation_error)
    norm_files = normalize_files(files)
    missing = validate_report_contract(report)
    task = None if task_id is None else str(task_id)

    async with sessionmaker() as session:
        entries = await _load_entries(session, storage, owner_id)

    reason: str | None = None
    if missing:
        status = REJECTED
        reason = ("неполный отчёт: " + "; ".join(missing))[:MAX_REASON_CHARS]
    elif conflict := _first_conflict(norm_files, entries):
        blocker, shared = conflict
        status = DEFERRED
        reason = _conflict_reason(blocker, shared)
    else:
        status = PENDING

    entry_id = uuid.uuid4().hex
    payload: dict[str, Any] = {
        "kind": ENTRY_KIND,
        "entry_id": entry_id,
        "seq": 1,
        "agent": agent.strip(),
        "status": status,
        "files": list(norm_files),
        "missing": missing,
        "reason": reason,
        "checks": [],
        "task_id": task,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    await _put_version(
        sessionmaker, storage, owner_id=owner_id, created_by=created_by, payload=payload, ref_id=QUEUE_REF_ID
    )
    async with sessionmaker() as session:
        for entry in await _load_entries(session, storage, owner_id):
            if entry.entry_id == entry_id:
                return entry.as_dict()
    raise SwarmError(ErrorCode.dependency_unavailable)


async def list_entries(
    sessionmaker: async_sessionmaker[AsyncSession], storage: ArtifactStorage, *, owner_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Очередь целиком в порядке постановки (для ведомости и панели)."""
    async with sessionmaker() as session:
        return [entry.as_dict() for entry in await _load_entries(session, storage, owner_id)]


async def _find(
    sessionmaker: async_sessionmaker[AsyncSession], storage: ArtifactStorage, owner_id: uuid.UUID, entry_id: str
) -> QueueEntry:
    async with sessionmaker() as session:
        for entry in await _load_entries(session, storage, owner_id):
            if entry.entry_id == entry_id:
                return entry
    raise SwarmError(ErrorCode.not_found)


async def begin_next(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
) -> dict[str, Any]:
    """Берёт в работу самую раннюю `pending`; одна ветка за раз: пока есть `applying`, следующую не начинаем."""
    async with sessionmaker() as session:
        entries = await _load_entries(session, storage, owner_id)
    if any(entry.status == APPLYING for entry in entries):
        raise SwarmError(ErrorCode.state_conflict)
    pending = [entry for entry in entries if entry.status == PENDING]
    if not pending:
        raise SwarmError(ErrorCode.not_found)
    entry = await _transition(
        sessionmaker, storage, owner_id=owner_id, created_by=created_by, entry=pending[0], status=APPLYING
    )
    return entry.as_dict()


def _checks(value: Any) -> tuple[dict[str, str], ...]:
    """Дословные итоги проверок: список `{command, outcome}`, outcome — как вывела команда (B40)."""
    if not isinstance(value, (list, tuple)) or not value:
        raise SwarmError(ErrorCode.validation_error)
    checks = []
    for item in value:
        if not isinstance(item, dict) or set(item) != {"command", "outcome"}:
            raise SwarmError(ErrorCode.validation_error)
        command, outcome = item["command"], item["outcome"]
        if not isinstance(command, str) or not command.strip() or not isinstance(outcome, str) or not outcome.strip():
            raise SwarmError(ErrorCode.validation_error)
        checks.append({"command": command.strip(), "outcome": outcome.strip()})
    return tuple(checks)


async def mark_done(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    entry_id: str,
    checks: Any,
) -> dict[str, Any]:
    """Заявка собрана и проверки зелёные: `applying` → `done`, итоги проверок кладутся дословно."""
    entry = await _find(sessionmaker, storage, owner_id, entry_id)
    if entry.status != APPLYING:
        raise SwarmError(ErrorCode.state_conflict)
    updated = await _transition(
        sessionmaker,
        storage,
        owner_id=owner_id,
        created_by=created_by,
        entry=entry,
        status=DONE,
        checks=_checks(checks),
    )
    return updated.as_dict()


async def reject(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    entry_id: str,
    reasons: Any,
) -> dict[str, Any]:
    """Отклонение активной заявки (например, проверки упали): причины — перечнем, дословно."""
    if not isinstance(reasons, (list, tuple)) or not reasons or not all(
        isinstance(reason, str) and reason.strip() for reason in reasons
    ):
        raise SwarmError(ErrorCode.validation_error)
    entry = await _find(sessionmaker, storage, owner_id, entry_id)
    if entry.status not in ACTIVE:
        raise SwarmError(ErrorCode.state_conflict)
    reason = "; ".join(reason.strip() for reason in reasons)[:MAX_REASON_CHARS]
    updated = await _transition(
        sessionmaker, storage, owner_id=owner_id, created_by=created_by, entry=entry, status=REJECTED, reason=reason
    )
    return updated.as_dict()


async def promote(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
) -> list[str]:
    """Продвижение отложенных: `deferred` без конфликта зон с более ранними активными → `pending`.
    Дёргается после каждого done/reject и обходом по событию «сборка»."""
    async with sessionmaker() as session:
        entries = await _load_entries(session, storage, owner_id)
    promoted: list[str] = []
    for index, entry in enumerate(entries):
        if entry.status != DEFERRED:
            continue
        # конфликт — только с более ранними заявками («кто раньше встал в очередь»); младшие не держат зону
        if _first_conflict(entry.files, entries[:index]) is None:
            entries[index] = await _transition(
                sessionmaker, storage, owner_id=owner_id, created_by=created_by, entry=entry, status=PENDING
            )
            promoted.append(entry.entry_id)
    return promoted


def format_ledger(period: str, entries: list[QueueEntry]) -> str:
    """Ведомость сборки в едином формате: период / что проверено / находки / действия / предложения владельцу."""
    counts = {status: sum(1 for entry in entries if entry.status == status) for status in sorted(STATUSES)}
    done = [entry for entry in entries if entry.status == DONE]
    rejected = [entry for entry in entries if entry.status == REJECTED]
    deferred = [entry for entry in entries if entry.status == DEFERRED]

    def row(entry: QueueEntry) -> str:
        note = entry.reason or ""
        if entry.checks:
            note = (note + "; " if note else "") + "проверки: " + "; ".join(
                f"`{check['command']}` → {check['outcome']}" for check in entry.checks
            )
        return f"- `{entry.entry_id[:8]}` ({entry.agent}), файлов: {len(entry.files)}" + (f" — {note}" if note else "")

    findings = [f"- всего заявок: {len(entries)}; " + ", ".join(f"{key}: {counts[key]}" for key in sorted(counts))]
    findings += [row(entry) for entry in entries]
    actions = (
        [f"- приняты к сборке (done): {', '.join(f'`{entry.entry_id[:8]}`' for entry in done)}" if done else "- принятых нет"]
        + [f"- отклонены: {', '.join(f'`{entry.entry_id[:8]}`' for entry in rejected)}" if rejected else "- отклонённых нет"]
        + [f"- отложены (конфликт зон): {', '.join(f'`{entry.entry_id[:8]}`' for entry in deferred)}" if deferred else "- отложенных нет"]
    )
    proposals: list[str] = []
    if done:
        proposals.append(
            "- собранные заявки готовы к выкладке; миграции — дословно из их отчётов, deploy — только по слову владельца"
        )
    if deferred:
        proposals.append("- отложенные заявки ждут очереди; ускорение — перераздача зон файлов между агентами")
    if rejected:
        proposals.append("- отклонённые заявки вернуть авторам с перечнем недостающего")
    if not proposals:
        proposals.append("- очередь пуста, предложений нет")

    return "\n".join(
        [
            "# Ведомость сборки",
            "",
            f"Период: {period}",
            "",
            "## Что проверено",
            "- контракт отчёта каждой заявки (разделы по roy-preamble п. 5), зоны файлов, итоги проверок",
            "",
            "## Находки",
            *findings,
            "",
            "## Действия",
            *actions,
            "",
            "## Предложения владельцу",
            *proposals,
            "",
        ]
    )


async def build_ledger(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
    period: str,
    store: bool = True,
) -> dict[str, Any]:
    """Ведомость сборки; при `store` пишется markdown-артефактом (читает librarian)."""
    if not isinstance(period, str) or not period.strip():
        raise SwarmError(ErrorCode.validation_error)
    async with sessionmaker() as session:
        entries = await _load_entries(session, storage, owner_id)
    text = format_ledger(period.strip(), entries)
    artifact_id = None
    if store:
        async with sessionmaker() as session:
            artifact = await put_artifact(
                session,
                storage,
                owner_id=owner_id,
                created_by=created_by,
                content=text.encode("utf-8"),
                mime_type="text/markdown",
                classification=ArtifactClassification.owner_private,
            )
            await pin_artifact(
                session,
                owner_id=owner_id,
                artifact_id=artifact.artifact_id,
                kind=PinKind.operation,
                ref_id=LEDGER_REF_ID,
            )
            await session.commit()
            artifact_id = artifact.artifact_id
    return {"period": period.strip(), "text": text, "artifact_id": artifact_id, "entries": len(entries)}


async def sweep(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: ArtifactStorage,
    *,
    owner_id: uuid.UUID,
    created_by: uuid.UUID,
) -> dict[str, Any]:
    """Обход по событию «сборка» (jobs.py): продвигает отложенные и возвращает счётчики очереди."""
    promoted = await promote(sessionmaker, storage, owner_id=owner_id, created_by=created_by)
    async with sessionmaker() as session:
        entries = await _load_entries(session, storage, owner_id)
    counts = {status: sum(1 for entry in entries if entry.status == status) for status in sorted(STATUSES)}
    return {"promoted": len(promoted), "counts": counts}


__all__ = [
    "ACTIVE",
    "APPLYING",
    "DEFERRED",
    "DONE",
    "LEDGER_REF_ID",
    "PENDING",
    "QUEUE_REF_ID",
    "REJECTED",
    "REQUIRED_SECTIONS",
    "STATUSES",
    "QueueEntry",
    "begin_next",
    "build_ledger",
    "format_ledger",
    "list_entries",
    "mark_done",
    "normalize_files",
    "preflight",
    "promote",
    "reject",
    "submit",
    "sweep",
    "validate_report_contract",
]
