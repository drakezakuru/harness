"""qa-runner: запуск прогонов тестов по зонам, разбор падений и ведомости (единый формат).

Сервис ТОЛЬКО запускает и классифицирует: ничего не чинит и патчей не предлагает (зона coder'а).
Итог каждого прогона сверяется с прошлой ведомостью: падение делится на новое/старое, смена
«падал ↔ проходил» при неизменной ревизии кода — flaky (карточка harness-keeper'у, не coder'у);
деградация длительности прогона > SLOWDOWN_THRESHOLD — тоже находка. Ведомости хранятся
артефактами (services/artifacts.py): JSON одного ведомственного документа на прогон, последняя
ведомость читается оттуда же. Успех выводится из разобранного вывода, а не из одного
кода возврата (B40).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.process_group import capture_owned_session, terminate_owned
from dontdo.guards.secrets import redact_text
from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.services import swarm_scratch
from swarmdeck.services.artifacts import (
    ArtifactStorage,
    get_artifact_meta,
    open_artifact,
    put_artifact,
)
from swarmdeck.wire.c17_artifacts import ArtifactState
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.qa_runner")

STATEMENT_VERSION = 1
SLOWDOWN_THRESHOLD = 0.20  # деградация длительности прогона к прошлой ведомости (>20% — находка)
OUTPUT_TAIL_CHARS = 4000  # хвост вывода команды в ведомости (обрезанный, с вырезанными секретами)
MAX_REASON_CHARS = 500
TIMEOUT_DRAIN_SECONDS = 2.0
# «Производитель» ведомостей в артефактах: по (owner_id, created_by, mime_type) ищется прошлая ведомость.
PRODUCER_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/qa-runner")


# --- Конфигурация прогонов (настройки, не логика) -------------------------------------------------


@dataclass(frozen=True)
class RunSpec:
    """Один прогон: имя зоны, команда и как её разбирать. cwd и env привязываются к repo_root."""

    name: str
    command: tuple[str, ...]
    cwd: str = "."  # относительно repo_root
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: float = 3600.0
    parser: str = "pytest"  # "pytest" | "generic" (вывод без pytest-сводки: панель)
    zone: str = "backend"


def default_runs(repo_root: Path, *, python: str = "/opt/testvenv/bin/python") -> tuple[RunSpec, ...]:
    """Прогоны проекта по умолчанию: pytest юнит-зоны, полный прогон с PostgreSQL, панель.

    Полный прогон идёт с SWARMDECK_REQUIRE_PG=1 и PYTHONPATH=<root>:<root>/backend — как принято
    в проекте; панель — тремя шагами pnpm (typecheck, test, build). Список — обычная настройка:
    вызывающий волен передать свой tuple[RunSpec, ...] (например, только одну зону после сборки).
    """
    root = str(repo_root)
    pythonpath = os.pathsep.join((root, str(repo_root / "backend")))
    return (
        RunSpec(
            name="backend-unit",
            command=(python, "-m", "pytest", "backend/tests/unit", "-q"),
            env={"PYTHONPATH": pythonpath},
            zone="backend",
        ),
        RunSpec(
            name="backend-full-pg",
            command=(python, "-m", "pytest", "backend/tests", "-q"),
            env={"PYTHONPATH": pythonpath, "SWARMDECK_REQUIRE_PG": "1"},
            timeout_seconds=7200.0,
            zone="backend",
        ),
        RunSpec(name="panel-typecheck", command=("pnpm", "typecheck"), cwd="panel", parser="generic", zone="panel"),
        RunSpec(name="panel-test", command=("pnpm", "test"), cwd="panel", parser="generic", zone="panel"),
        RunSpec(name="panel-build", command=("pnpm", "build"), cwd="panel", parser="generic", zone="panel"),
    )


# --- Модель результата и ведомости -----------------------------------------------------------------


@dataclass(frozen=True)
class Failure:
    """Одно падение: тест или команда; status — классификация против прошлой ведомости."""

    subject: str  # id теста (path::test) или имя прогона для командного сбоя
    zone: str  # зона кода: backend / panel / unknown
    reason: str  # первая причина из вывода (дословно, урезанная)
    source_files: tuple[str, ...] = ()  # проверяемый код (best-effort по имени теста)
    status: str = "new"  # new | old | flaky


@dataclass(frozen=True)
class RunResult:
    """Итог одного прогона: разобранный вывод, а не только код возврата (B40)."""

    spec_name: str
    command: tuple[str, ...]
    zone: str
    exit_code: int | None  # None — команда не стартовала/таймаут до выхода
    timed_out: bool
    duration_seconds: float  # замер wall-time самим сервисом
    passed: int | None
    failed: int | None
    errors: int | None
    skipped: int | None
    failures: tuple[Failure, ...]
    output_tail: str

    @property
    def green(self) -> bool:
        """Зелёный — только когда вывод прочитан и падений в нём нет; код возврата — подтверждение, не источник."""
        if self.timed_out or self.exit_code != 0:
            return False
        if self.failed is None and self.errors is None:
            return not self.failures  # generic-парсер: падений не вычитано — доверяем коду 0 + пустому разбору
        return (self.failed or 0) == 0 and (self.errors or 0) == 0 and not self.failures


@dataclass(frozen=True)
class Finding:
    """Находка ведомости: что случилось и кому карточка (сервис только маршрутизирует, не чинит)."""

    kind: str  # new_failure | old_failure | flaky | flaky_recovered | slowdown | command_failed | unparsed
    subject: str
    zone: str
    detail: str
    route: str  # harness-keeper | conductor | integrator


@dataclass(frozen=True)
class Statement:
    """Ведомость прогона (единый формат: период / что проверено / находки / действия / предложения)."""

    run_id: str
    started_at: str
    finished_at: str
    code_revision: str | None  # ревизия кода прогона: совпадение с прошлой = код не менялся (для flaky)
    verdict: str  # green | red
    runs: tuple[RunResult, ...]
    findings: tuple[Finding, ...]
    actions: tuple[str, ...]
    proposals: tuple[str, ...]
    version: int = STATEMENT_VERSION


# --- Разбор вывода -----------------------------------------------------------------------------------

_FAILED_LINE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+?)(?:\s+-\s+(.*))?$", re.M)
# Сводка pytest — ТОЛЬКО строгая строка: счётчики из известных слов + «in Xs»
# («=== 1 failed, 5 passed in 12.34s ===» в обычном режиме, «1 failed, 5 passed in 12.34s» в -q).
# Строки того же вида внутри тела вывода (логи/диффы теста, который сам проверяет парсер)
# сводкой не считаются — иначе ложный «red» прогона (ревью К-1).
_SUMMARY_WORDS = "failed|passed|skipped|error|errors|xfailed|xpassed|deselected|warning|warnings"
_SUMMARY_SEGMENT = rf"\d+\s+(?:{_SUMMARY_WORDS})"
_SUMMARY_COUNTS = rf"{_SUMMARY_SEGMENT}(?:\s*,\s*{_SUMMARY_SEGMENT})*"
_SUMMARY_DECORATED = re.compile(rf"^=+\s*({_SUMMARY_COUNTS})\s+in\s+(\d+(?:\.\d+)?)s\s*=+\s*$", re.M)
_SUMMARY_BARE = re.compile(rf"^({_SUMMARY_COUNTS})\s+in\s+(\d+(?:\.\d+)?)s\s*$")
_COUNT = re.compile(r"(\d+)\s+([a-zA-Z]+)")
_GENERIC_FAILED = re.compile(r"\b([1-9]\d*)\s+(?:failed|failures)\b", re.I)
_KNOWN_COUNTS = {"failed", "passed", "skipped", "error", "errors", "xfailed", "xpassed", "deselected"}


def _first_reason(line_reason: str | None, output: str, subject: str) -> str:
    """Первая причина падения: текст после « - » в short summary; иначе первая строка тела FAILURES по тесту."""
    if line_reason:
        return line_reason.strip()[:MAX_REASON_CHARS]
    marker = re.compile(rf"^_+\s*{re.escape(subject.split('::')[-1])}.*?_+\s*$", re.M)
    match = marker.search(output)
    if match is not None:
        for line in output[match.end():].splitlines():
            line = line.strip()
            if line and not line.startswith(("=", "_")):
                return line[:MAX_REASON_CHARS]
    return ""


def _guess_source_files(test_path: str, repo_root: Path) -> tuple[str, ...]:
    """Зона проверяемого кода по имени теста: test_foo.py → swarmdeck/**/foo.py (best-effort, без сбоев)."""
    stem = Path(test_path).name
    if not (stem.startswith("test_") and stem.endswith(".py")):
        return ()
    target = stem[len("test_"):]
    try:
        base = repo_root / "backend" / "swarmdeck"
        found = sorted(p.relative_to(repo_root).as_posix() for p in base.rglob(target) if p.is_file())
    except OSError:
        return ()
    return tuple(found[:5])


def zone_of(test_path: str) -> str:
    if "panel" in test_path.split("/"):
        return "panel"
    if "backend" in test_path.split("/") or test_path.startswith("tests/"):
        return "backend"
    return "unknown"


def _summary_body(output: str) -> str | None:
    """Тело последней строки-сводки pytest («2 failed, 28 passed»); None — сводки в выводе нет.

    Декорированная строка («=== … ===») признаётся в любом месте вывода (pytest печатает её
    один раз, в конец), голая — только будучи финальной непустой строкой вывода: совпадения
    внутри логов и диффов тестов сводкой не считаются. Из кандидатов берётся последний по
    позиции в выводе.
    """
    candidates: list[tuple[int, str]] = [(m.start(), m.group(1)) for m in _SUMMARY_DECORATED.finditer(output)]
    tail = output.rstrip()
    if tail:
        last_line = tail.rsplit("\n", 1)[-1]
        bare = _SUMMARY_BARE.match(last_line)
        if bare is not None:
            candidates.append((len(tail) - len(last_line), bare.group(1)))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def parse_pytest_output(spec: RunSpec, output: str, repo_root: Path) -> tuple[tuple[Failure, ...], dict[str, int | None]]:
    """Вывод pytest → (падения, счётчики сводки). Сводка не найдена — счётчики None (это находка «unparsed»)."""
    failures: list[Failure] = []
    for match in _FAILED_LINE.finditer(output):
        subject = match.group(1)
        path = subject.split("::")[0]
        failures.append(
            Failure(
                subject=subject,
                zone=zone_of(path),
                reason=_first_reason(match.group(2), output, subject),
                source_files=_guess_source_files(path, repo_root),
            )
        )
    counts: dict[str, int | None] = {"passed": None, "failed": None, "errors": None, "skipped": None}
    body = _summary_body(output)
    if body is not None:
        for number, word in _COUNT.findall(body):
            if word in _KNOWN_COUNTS:
                key = "errors" if word in ("error", "errors") else word
                counts[key] = (counts[key] or 0) + int(number)
    return tuple(failures), counts


def parse_generic_output(spec: RunSpec, output: str) -> tuple[tuple[Failure, ...], dict[str, int | None]]:
    """Команда без pytest-сводки (панель): падение = ненулевой разбор «N failed» в выводе; subject — имя прогона."""
    counts: dict[str, int | None] = {"passed": None, "failed": None, "errors": None, "skipped": None}
    hit = _GENERIC_FAILED.search(output)
    if hit is None:
        return (), counts
    reason = ""
    for line in output.splitlines():
        if _GENERIC_FAILED.search(line):
            reason = line.strip()[:MAX_REASON_CHARS]
            break
    counts["failed"] = int(hit.group(1))
    return (Failure(subject=spec.name, zone=spec.zone, reason=reason),), counts


# --- Запуск команд ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CompletedRun:
    exit_code: int | None
    output: str
    timed_out: bool
    duration_seconds: float


class CommandRunner(Protocol):
    """Исполнитель одного прогона (в тестах подменяется; реальный — SubprocessRunner)."""

    async def __call__(self, spec: RunSpec, cwd: Path) -> CompletedRun: ...


class SubprocessRunner:
    """Команда без shell в отдельном disk scratch namespace, с исходным cwd и таймаутом."""

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic

    async def __call__(self, spec: RunSpec, cwd: Path) -> CompletedRun:
        started = self._monotonic()
        try:
            scratch = swarm_scratch.allocate(swarm_scratch.workspace_for(cwd), operation="qa")
            env = scratch.namespace_env({**os.environ, **dict(spec.env)})
            argv = scratch.namespace_argv(list(spec.command), cwd=cwd)
        except Exception as exc:  # preparation failure must not run the command on host /tmp
            return CompletedRun(
                None, f"scratch: {type(exc).__name__}: {exc}", False, self._monotonic() - started
            )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            return CompletedRun(None, f"запуск не удался: {type(exc).__name__}: {exc}", False, self._monotonic() - started)
        try:
            session = capture_owned_session(proc.pid, workspace=cwd)
        except Exception:
            session = None
        communication = asyncio.create_task(proc.communicate())
        try:
            out, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=spec.timeout_seconds)
            return CompletedRun(
                proc.returncode, out.decode("utf-8", errors="replace"), False, self._monotonic() - started
            )
        except TimeoutError:
            cleanup_note = ""
            try:
                if session is None:
                    raise RuntimeError("launcher identity unavailable")
                cleanup = await asyncio.to_thread(
                    terminate_owned, proc.pid, expected_start_ticks=session.leader.start_ticks, workspace=cwd, session=session
                )
                if not cleanup.get("confirmed"):
                    cleanup_note = "\n[остановка дерева процессов не подтверждена]"
            except Exception as exc:
                cleanup_note = f"\n[остановка дерева процессов не подтверждена: {type(exc).__name__}]"
            try:
                out, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=TIMEOUT_DRAIN_SECONDS)
            except TimeoutError:
                communication.cancel()
                await asyncio.gather(communication, return_exceptions=True)
                out = b""
                cleanup_note += "\n[вывод после таймаута не дочитан]"
            tail = out.decode("utf-8", errors="replace")[-OUTPUT_TAIL_CHARS:]
            return CompletedRun(
                None, f"{tail}\n[таймаут {spec.timeout_seconds:.0f}s]{cleanup_note}", True, self._monotonic() - started
            )
        finally:
            if session is not None:
                session.close()


# --- Классификация против прошлой ведомости ------------------------------------------------------------


def classify_failures(
    failures: Sequence[Failure],
    previous: Statement | None,
    *,
    code_revision: str | None,
) -> tuple[tuple[Failure, ...], tuple[Finding, ...]]:
    """new/old/flaky по прошлой ведомости; flaky_recovered — падал и прошёл при той же ревизии кода."""
    previous_failed = {f.subject for run in previous.runs for f in run.failures} if previous else set()
    same_code = previous is not None and code_revision is not None and previous.code_revision == code_revision
    classified: list[Failure] = []
    findings: list[Finding] = []
    for failure in failures:
        if failure.subject in previous_failed:
            status = "old"
        elif same_code:
            status = "flaky"  # проходил в прошлом прогоне при неизменном коде — тест нестабилен
        else:
            status = "new"
        classified.append(
            Failure(
                subject=failure.subject,
                zone=failure.zone,
                reason=failure.reason,
                source_files=failure.source_files,
                status=status,
            )
        )
        kind = {"old": "old_failure", "new": "new_failure", "flaky": "flaky"}[status]
        findings.append(
            Finding(
                kind=kind,
                subject=failure.subject,
                zone=failure.zone,
                detail=failure.reason,
                route="harness-keeper" if status == "flaky" else "conductor",
            )
        )
    if same_code and previous is not None:
        current_failed = {f.subject for f in failures}
        for subject in sorted(previous_failed - current_failed):
            findings.append(
                Finding(
                    kind="flaky_recovered",
                    subject=subject,
                    zone=zone_of(subject.split("::")[0]),
                    detail="падал в прошлой ведомости и прошёл сейчас при неизменном коде",
                    route="harness-keeper",
                )
            )
    return tuple(classified), tuple(findings)


def detect_slowdowns(
    runs: Sequence[RunResult], previous: Statement | None, *, threshold: float = SLOWDOWN_THRESHOLD
) -> tuple[Finding, ...]:
    """Деградация длительности прогона к той же зоне прошлой ведомости (> threshold — находка)."""
    if previous is None:
        return ()
    previous_durations = {run.spec_name: run.duration_seconds for run in previous.runs}
    findings: list[Finding] = []
    for run in runs:
        before = previous_durations.get(run.spec_name)
        if before and before > 0 and run.duration_seconds > before * (1 + threshold):
            findings.append(
                Finding(
                    kind="slowdown",
                    subject=run.spec_name,
                    zone=run.zone,
                    detail=f"длительность {run.duration_seconds:.1f}s против {before:.1f}s в прошлой ведомости",
                    route="conductor",
                )
            )
    return tuple(findings)


# --- Сериализация ведомости ----------------------------------------------------------------------------


def statement_to_dict(statement: Statement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "run_id": statement.run_id,
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
        "code_revision": statement.code_revision,
        "verdict": statement.verdict,
        "runs": [
            {
                "spec_name": run.spec_name,
                "command": list(run.command),
                "zone": run.zone,
                "exit_code": run.exit_code,
                "timed_out": run.timed_out,
                "duration_seconds": run.duration_seconds,
                "passed": run.passed,
                "failed": run.failed,
                "errors": run.errors,
                "skipped": run.skipped,
                "failures": [
                    {
                        "subject": f.subject,
                        "zone": f.zone,
                        "reason": f.reason,
                        "source_files": list(f.source_files),
                        "status": f.status,
                    }
                    for f in run.failures
                ],
                "output_tail": run.output_tail,
            }
            for run in statement.runs
        ],
        "findings": [
            {"kind": f.kind, "subject": f.subject, "zone": f.zone, "detail": f.detail, "route": f.route}
            for f in statement.findings
        ],
        "actions": list(statement.actions),
        "proposals": list(statement.proposals),
    }


def statement_from_dict(data: Mapping[str, Any]) -> Statement:
    """Ведомость из JSON-артефакта; чужой формат отклоняется (validation_error), мусор не чиним."""
    if not isinstance(data, Mapping) or data.get("version") != STATEMENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    runs = []
    for item in data.get("runs") or ():
        runs.append(
            RunResult(
                spec_name=str(item["spec_name"]),
                command=tuple(str(c) for c in item.get("command") or ()),
                zone=str(item.get("zone") or "unknown"),
                exit_code=item.get("exit_code"),
                timed_out=bool(item.get("timed_out")),
                duration_seconds=float(item.get("duration_seconds") or 0.0),
                passed=item.get("passed"),
                failed=item.get("failed"),
                errors=item.get("errors"),
                skipped=item.get("skipped"),
                failures=tuple(
                    Failure(
                        subject=str(f["subject"]),
                        zone=str(f.get("zone") or "unknown"),
                        reason=str(f.get("reason") or ""),
                        source_files=tuple(str(p) for p in f.get("source_files") or ()),
                        status=str(f.get("status") or "new"),
                    )
                    for f in item.get("failures") or ()
                ),
                output_tail=str(item.get("output_tail") or ""),
            )
        )
    return Statement(
        run_id=str(data["run_id"]),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]),
        code_revision=data.get("code_revision"),
        verdict=str(data["verdict"]),
        runs=tuple(runs),
        findings=tuple(
            Finding(
                kind=str(f["kind"]),
                subject=str(f["subject"]),
                zone=str(f.get("zone") or "unknown"),
                detail=str(f.get("detail") or ""),
                route=str(f.get("route") or "conductor"),
            )
            for f in data.get("findings") or ()
        ),
        actions=tuple(str(a) for a in data.get("actions") or ()),
        proposals=tuple(str(p) for p in data.get("proposals") or ()),
    )


def render_statement_markdown(statement: Statement) -> str:
    """Человекочитаемая ведомость в едином формате: период / что проверено / находки / действия / предложения."""
    lines = [
        f"# Ведомость qa-runner — {statement.verdict.upper()}",
        "",
        "## Период",
        f"- начало: {statement.started_at}",
        f"- конец: {statement.finished_at}",
        f"- ревизия кода: {statement.code_revision or 'не задана'}",
        "",
        "## Что проверено",
    ]
    for run in statement.runs:
        counts = ", ".join(
            f"{name}={value}"
            for name, value in (("passed", run.passed), ("failed", run.failed), ("errors", run.errors), ("skipped", run.skipped))
            if value is not None
        )
        verdict = "green" if run.green else "red"
        lines.append(
            f"- `{run.spec_name}` ({' '.join(run.command)}): **{verdict}**, {run.duration_seconds:.1f}s"
            + (f", {counts}" if counts else "")
            + (", ТАЙМАУТ" if run.timed_out else "")
        )
    lines.append("")
    lines.append("## Находки")
    if not statement.findings:
        lines.append("- нет")
    for finding in statement.findings:
        lines.append(f"- [{finding.kind}] `{finding.subject}` ({finding.zone}) → {finding.route}: {finding.detail}")
    lines.append("")
    lines.append("## Действия")
    for action in statement.actions or ("нет",):
        lines.append(f"- {action}")
    lines.append("")
    lines.append("## Предложения")
    for proposal in statement.proposals or ("нет",):
        lines.append(f"- {proposal}")
    lines.append("")
    return "\n".join(lines)


# --- Хранение ведомостей (артефакты) --------------------------------------------------------------------


class StatementStore(Protocol):
    """История ведомостей: последняя — для сравнения, новая — на сохранение."""

    async def load_latest(self) -> Statement | None: ...

    async def save(self, statement: Statement) -> str | None: ...


class ArtifactStatementStore:
    """Ведомости как артефакты owner_private (application/json) от имени PRODUCER_ID.

    Последняя ведомость — новейший артефакт этого производителя; читается с проверкой digest
    (open_artifact). Сбой хранения не ломает прогон: save возвращает None (как gateway_evidence).
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        storage: ArtifactStorage,
        *,
        owner_id: uuid.UUID | str,
        producer_id: uuid.UUID = PRODUCER_ID,
    ) -> None:
        self._sm = sessionmaker
        self._storage = storage
        self._owner = uuid.UUID(str(owner_id))
        self._producer = producer_id

    async def load_latest(self) -> Statement | None:
        async with self._sm() as session:
            row = await session.scalar(
                select(ArtifactRow)
                .where(
                    ArtifactRow.owner_id == self._owner,
                    ArtifactRow.created_by == self._producer,
                    ArtifactRow.mime_type == "application/json",
                    ArtifactRow.state == ArtifactState.available.value,
                )
                .order_by(ArtifactRow.created_at.desc(), ArtifactRow.artifact_id.desc())
                .limit(1)
            )
            if row is None:
                return None
            meta = await get_artifact_meta(session, owner_id=self._owner, artifact_id=row.artifact_id)
        with open_artifact(self._storage, meta) as blob:
            data = json.loads(blob.read().decode("utf-8"))
        return statement_from_dict(data)

    async def save(self, statement: Statement) -> str | None:
        try:
            content = json.dumps(statement_to_dict(statement), ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            async with self._sm() as session:
                artifact = await put_artifact(
                    session,
                    self._storage,
                    owner_id=self._owner,
                    created_by=self._producer,
                    content=content,
                    mime_type="application/json",
                    emit_event=False,
                )
                await session.commit()
            return artifact.artifact_id
        except Exception as exc:  # noqa: BLE001 — сбой хранения не должен ронять сам прогон
            log.warning("ведомость qa-runner не сохранена (%s)", type(exc).__name__, exc_info=True)
            return None


# --- Оркестрация ----------------------------------------------------------------------------------------


def _safe_tail(text: str) -> str:
    """Хвост вывода для ведомости: урезанный и с вырезанными секретами (B5/B7)."""
    redacted, _kinds = redact_text(text[-OUTPUT_TAIL_CHARS:])
    return redacted


async def run_suites(
    specs: Sequence[RunSpec],
    *,
    repo_root: Path,
    runner: CommandRunner,
    store: StatementStore | None = None,
    code_revision: str | None = None,
    now: Callable[[], datetime] | None = None,
) -> Statement:
    """Прогон списка команд → ведомость: разбор, классификация против прошлой, сохранение артефактом.

    code_revision — любая метка неизменности кода (git rev, digest копии): совпадение с прошлой
    ведомостью включает детект flaky. Хранилища нет — ведомость просто возвращается вызывающему.
    """
    clock = now or (lambda: datetime.now(UTC))
    started_at = clock()
    previous = await store.load_latest() if store is not None else None

    runs: list[RunResult] = []
    findings: list[Finding] = []
    for spec in specs:
        completed = await runner(spec, repo_root / spec.cwd)
        output = completed.output
        if spec.parser == "pytest":
            failures, counts = parse_pytest_output(spec, output, repo_root)
        else:
            failures, counts = parse_generic_output(spec, output)
        classified, failure_findings = classify_failures(failures, previous, code_revision=code_revision)
        findings.extend(failure_findings)
        if completed.exit_code is None:
            findings.append(
                Finding(
                    kind="command_failed",
                    subject=spec.name,
                    zone=spec.zone,
                    detail="таймаут" if completed.timed_out else "команда не стартовала",
                    route="integrator",
                )
            )
        elif spec.parser == "pytest" and completed.exit_code == 0 and counts["failed"] is None and counts["passed"] is None:
            findings.append(  # exit 0, но сводка не прочитана: успех не подтверждён выводом (B40)
                Finding(
                    kind="unparsed",
                    subject=spec.name,
                    zone=spec.zone,
                    detail="код возврата 0, но сводка pytest в выводе не найдена",
                    route="conductor",
                )
            )
        runs.append(
            RunResult(
                spec_name=spec.name,
                command=spec.command,
                zone=spec.zone,
                exit_code=completed.exit_code,
                timed_out=completed.timed_out,
                duration_seconds=completed.duration_seconds,
                passed=counts["passed"],
                failed=counts["failed"],
                errors=counts["errors"],
                skipped=counts["skipped"],
                failures=classified,
                output_tail=_safe_tail(output),
            )
        )
    findings.extend(detect_slowdowns(runs, previous))

    verdict = "green" if all(run.green for run in runs) and not any(f.kind in ("command_failed", "unparsed") for f in findings) else "red"
    flaky = [f for f in findings if f.kind in ("flaky", "flaky_recovered")]
    new_failures = [f for f in findings if f.kind == "new_failure"]
    slowdowns = [f for f in findings if f.kind == "slowdown"]
    actions = [
        f"прогонов: {len(runs)}, падений: {sum(len(r.failures) for r in runs)}, вердикт: {verdict}",
    ]
    if flaky:
        actions.append(f"карточка harness-keeper'у: flaky {len(flaky)} (код не менялся между прогонами)")
    if new_failures:
        actions.append(f"новые падения ({len(new_failures)}) — Главному для постановки coder'у")
    if slowdowns:
        actions.append(f"деградация длительности ({len(slowdowns)}) — в ведомость метрик роли")
    proposals: list[str] = []
    if flaky:
        proposals.append("harness-keeper: карантин flaky-тестов, чтобы не блокировали очередь сборки")
    if slowdowns:
        proposals.append("разобрать деградацию длительности прогонов до следующего ночного полного прогона")

    statement = Statement(
        run_id=uuid.uuid4().hex,
        started_at=started_at.isoformat(),
        finished_at=clock().isoformat(),
        code_revision=code_revision,
        verdict=verdict,
        runs=tuple(runs),
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
    )
    if store is not None:
        artifact_id = await store.save(statement)
        if artifact_id is not None:
            statement = Statement(
                run_id=statement.run_id,
                started_at=statement.started_at,
                finished_at=statement.finished_at,
                code_revision=statement.code_revision,
                verdict=statement.verdict,
                runs=statement.runs,
                findings=statement.findings,
                actions=(*statement.actions, f"ведомость сохранена артефактом {artifact_id}"),
                proposals=statement.proposals,
            )
    return statement


__all__ = [
    "ArtifactStatementStore",
    "CompletedRun",
    "CommandRunner",
    "Failure",
    "Finding",
    "PRODUCER_ID",
    "RunResult",
    "RunSpec",
    "SLOWDOWN_THRESHOLD",
    "Statement",
    "StatementStore",
    "SubprocessRunner",
    "classify_failures",
    "default_runs",
    "detect_slowdowns",
    "parse_generic_output",
    "parse_pytest_output",
    "render_statement_markdown",
    "run_suites",
    "statement_from_dict",
    "statement_to_dict",
    "zone_of",
]
