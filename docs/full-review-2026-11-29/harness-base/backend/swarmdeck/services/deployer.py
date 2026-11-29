"""deployer: деплой и откат прода ТОЛЬКО по одобрению владельца (ПД-2 из РОЛИ-2026-10-17, → B41).

Сценарий по согласию (C05): без действующего `ApprovalKind.deploy` на эту сборку (цель, версия,
`payload_hash`) — отказ до любого запуска, ничего не стартует; согласие расходуется на одну
операцию. Согласие на принятие патча разрешением на deploy не является (B41).

Шаги деплоя: миграции (дословно из ведомости integrator'а; команда — каноническая строка
`deploy/update-server.sh`, секрет DSN читает shell на хосте, не этот процесс) → переключение
прода (`deploy/update-server.sh`; якорь B40 — «active» в выводе `systemctl is-active`) →
дымовые проверки (health-эндпоинты) → ведомость деплоя (что встало, версии, вывод дословно).

Красная дымовая — стоп и доклад: по умолчанию дальше ничего не трогаем (ПД-2). Авто-откат —
только если владелец заранее оговорил его флагом `auto_rollback` в спецификации: флаг входит в
`payload_hash` согласия, то есть владелец видел и подписал именно это. Откат — `roy rollback`
механика `deploy/restore-server.sh` (обратных миграций нет: откат — из копии). Ручной откат —
тоже только по своему согласию (`operation="rollback"` даёт другой `payload_hash`: согласие на
деплой откатом не воспользуешь).

Деплоер код не пишет и конфиг не правит: на входе — артефакты сборки (метка, версии, список
миграций), на выходе — ведомость. Ведомости хранятся артефактами (C17), формат единый:
период / что проверено / находки / действия / предложения владельцу. Хвосты вывода урезаны,
секреты вырезаны (B5/B7).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.secrets import redact_text
from swarmdeck.core.db import transaction
from swarmdeck.services import approvals
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.wire.c05_approval import ApprovalKind
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.deployer")

STATEMENT_VERSION = 1
OUTPUT_TAIL_CHARS = 4000  # хвост вывода шага в ведомости (урезанный, с вырезанными секретами)
BODY_SNIPPET_CHARS = 300  # фрагмент тела ответа в детали красной дымовой
MAX_BUILD_REF_CHARS = 200
MAX_MIGRATION_CHARS = 500
MAX_MIGRATIONS = 100
MAX_VERSION_PARTS = 50
# «Производитель» ведомостей деплоя в артефактах (свой, не qa-runner): по (owner, created_by, mime).
PRODUCER_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/deployer")

APP_ROOT = "/srv/swarmdeck/app"

# Команды deploy/ дословно. DSN миграций НЕ читается этим процессом: подстановку делает shell
# на хосте из файла 600 (правило роя: в коде — пути к секретам, не значения).
MIGRATIONS_COMMAND: tuple[str, ...] = (
    "bash",
    "-c",
    f"set -euo pipefail; cd {APP_ROOT}/backend && "
    'SWARMDECK_MIGRATION_DSN="$(cat /etc/swarmdeck/secrets/migration.dsn)" '
    "SWARMDECK_MIGRATOR_ROLE=swarmdeck_migrator .venv/bin/alembic upgrade head",
)
SWITCH_COMMAND: tuple[str, ...] = ("bash", f"{APP_ROOT}/deploy/update-server.sh")
ROLLBACK_COMMAND: tuple[str, ...] = ("bash", f"{APP_ROOT}/deploy/restore-server.sh")

GREEN = "green"
RED = "red"
ROLLED_BACK = "rolled_back"
VERDICTS = frozenset({GREEN, RED, ROLLED_BACK})

OP_DEPLOY = "deploy"
OP_ROLLBACK = "rollback"


# --- Спецификация: что ставим (артефакты сборки, не код) -------------------------------------------


@dataclass(frozen=True)
class DeploySpec:
    """Что ставим: метка сборки integrator'а, миграции дословно из его ведомости, версии компонентов.

    `auto_rollback` — заранее оговорённый владельцем авто-откат при красной дымовой (ПД-2);
    флаг входит в payload согласия: одобрено именно это. `rollback_archive` — конкретная копия
    для отката; None — свежайшая (поведение restore-server.sh по умолчанию).
    """

    release_id: str  # uuid релиза — цель согласия
    target_revision: int  # версия цели на момент согласия
    build_ref: str  # метка сборки (git rev / id ведомости сборки)
    migrations: tuple[str, ...] = ()  # миграции дословно из ведомости integrator'а (для записи)
    versions: tuple[tuple[str, str], ...] = ()  # компонент → версия (backend, panel, …)
    auto_rollback: bool = False
    rollback_archive: str | None = None

    def __post_init__(self) -> None:
        try:
            uuid.UUID(str(self.release_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        if isinstance(self.target_revision, bool) or not isinstance(self.target_revision, int) or self.target_revision < 0:
            raise SwarmError(ErrorCode.validation_error)
        if not isinstance(self.build_ref, str) or not self.build_ref.strip() or len(self.build_ref) > MAX_BUILD_REF_CHARS:
            raise SwarmError(ErrorCode.validation_error)
        if (
            not isinstance(self.migrations, tuple)
            or len(self.migrations) > MAX_MIGRATIONS
            or any(not isinstance(item, str) or not item.strip() or len(item) > MAX_MIGRATION_CHARS for item in self.migrations)
        ):
            raise SwarmError(ErrorCode.validation_error)
        if (
            not isinstance(self.versions, tuple)
            or len(self.versions) > MAX_VERSION_PARTS
            or any(
                not isinstance(pair, tuple)
                or len(pair) != 2
                or not all(isinstance(part, str) and part.strip() for part in pair)
                for pair in self.versions
            )
        ):
            raise SwarmError(ErrorCode.validation_error)
        if not isinstance(self.auto_rollback, bool):
            raise SwarmError(ErrorCode.validation_error)
        if self.rollback_archive is not None and (
            not isinstance(self.rollback_archive, str)
            or not self.rollback_archive.strip()
            or self.rollback_archive.strip().startswith("-")  # не даём подсунуть опцию скриптам deploy/
        ):
            raise SwarmError(ErrorCode.validation_error)

    def payload(self, operation: str) -> dict[str, Any]:
        """Содержимое, подписанное согласием; operation разделяет деплой и откат (разные хэши)."""
        return {
            "operation": operation,
            "release_id": str(uuid.UUID(str(self.release_id))),
            "build_ref": self.build_ref.strip(),
            "migrations": [item.strip() for item in self.migrations],
            "versions": [[component.strip(), version.strip()] for component, version in self.versions],
            "auto_rollback": self.auto_rollback,
            "rollback_archive": None if self.rollback_archive is None else self.rollback_archive.strip(),
        }

    def approval_target(self, operation: str) -> approvals.ActionTarget:
        """Цель согласия C05: deploy над конкретным релизом, его версией и содержимым."""
        if operation not in (OP_DEPLOY, OP_ROLLBACK):
            raise SwarmError(ErrorCode.validation_error)
        target_id = uuid.UUID(str(self.release_id))
        return approvals.ActionTarget(
            ApprovalKind.deploy,
            target_id,
            self.target_revision,
            approvals.hash_action(ApprovalKind.deploy, target_id, self.target_revision, self.payload(operation)),
        )


# --- План: команды deploy/ и дымовые проверки (настройки, не логика) ---------------------------------


@dataclass(frozen=True)
class CommandStep:
    """Один командный шаг: argv без shell-подстановок (кроме явной bash -c строки), таймаут,
    необязательный якорь B40 — без него в выводе успех шага не засчитывается."""

    name: str
    command: tuple[str, ...]
    timeout_seconds: float
    expect_fragment: str | None = None


@dataclass(frozen=True)
class SmokeCheck:
    """Одна дымовая проверка: GET url, ждём статус и (опционально) фрагмент тела.

    Адреса — конфигурация деплоера (умолчание — loopback healthz), а не вход извне; схема
    только http/https.
    """

    name: str
    url: str
    expect_status: int = 200
    expect_fragment: str | None = None
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise SwarmError(ErrorCode.validation_error)
        if not isinstance(self.url, str) or not self.url.startswith(("http://", "https://")):
            raise SwarmError(ErrorCode.validation_error)
        if isinstance(self.expect_status, bool) or not 100 <= self.expect_status <= 599:
            raise SwarmError(ErrorCode.validation_error)
        if self.timeout_seconds <= 0:
            raise SwarmError(ErrorCode.validation_error)


@dataclass(frozen=True)
class DeployPlan:
    """Порядок деплоя поверх deploy/: миграции → переключение → дымовые; откат — restore-server.sh.

    Умолчания повторяют серверный порядок из deploy/update-server.sh (обратных миграций нет:
    откат — из копии). Якорь переключения — «active» из `systemctl is-active swarmdeck` в конце
    update-server.sh (B40: успех подтверждается выводом, не одним кодом возврата).
    """

    migrations: CommandStep = field(
        default_factory=lambda: CommandStep("migrations", MIGRATIONS_COMMAND, timeout_seconds=1800.0)
    )
    switch: CommandStep = field(
        default_factory=lambda: CommandStep("switch", SWITCH_COMMAND, timeout_seconds=3600.0, expect_fragment="active")
    )
    rollback: CommandStep = field(
        default_factory=lambda: CommandStep("rollback", ROLLBACK_COMMAND, timeout_seconds=3600.0)
    )
    smoke_checks: tuple[SmokeCheck, ...] = field(
        default_factory=lambda: (
            SmokeCheck("api-healthz", "http://127.0.0.1:8000/healthz", expect_status=200, expect_fragment='"status":"ok"'),
        )
    )

    def rollback_argv(self, spec: DeploySpec) -> tuple[str, ...]:
        """argv отката: restore-server.sh [ФАЙЛ_КОПИИ]; без копии скрипт берёт свежайшую."""
        if spec.rollback_archive is not None:
            return (*self.rollback.command, spec.rollback_archive.strip())
        return self.rollback.command


# --- Исполнители (в тестах подменяются; реальные — subprocess и httpx) --------------------------------


@dataclass(frozen=True)
class CompletedRun:
    exit_code: int | None  # None — команда не стартовала/таймаут до выхода
    output: str
    timed_out: bool
    duration_seconds: float


class CommandRunner(Protocol):
    """Исполнитель одного командного шага (реальный — SubprocessRunner)."""

    async def __call__(self, command: tuple[str, ...], *, timeout_seconds: float) -> CompletedRun: ...


class SubprocessRunner:
    """Запуск argv в своём процессе: без shell, убийство по таймауту, дочитывание вывода."""

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic

    async def __call__(self, command: tuple[str, ...], *, timeout_seconds: float) -> CompletedRun:
        started = self._monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=os.environ.copy(),
            )
        except OSError as exc:
            return CompletedRun(None, f"запуск не удался: {type(exc).__name__}: {exc}", False, self._monotonic() - started)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            return CompletedRun(
                proc.returncode, out.decode("utf-8", errors="replace"), False, self._monotonic() - started
            )
        except TimeoutError:
            proc.kill()
            out, _ = await proc.communicate()  # дочитываем, чтобы процесс не остался зомби
            tail = out.decode("utf-8", errors="replace")[-OUTPUT_TAIL_CHARS:]
            return CompletedRun(None, f"{tail}\n[таймаут {timeout_seconds:.0f}s]", True, self._monotonic() - started)


@dataclass(frozen=True)
class SmokeResult:
    name: str
    url: str
    ok: bool
    status: int | None  # None — ответа не было
    detail: str  # дословно: статус / фрагмент / класс ошибки (без секретов)
    duration_seconds: float


class SmokeChecker(Protocol):
    """Исполнитель одной дымовой проверки (реальный — HttpSmokeChecker)."""

    async def __call__(self, check: SmokeCheck) -> SmokeResult: ...


class HttpSmokeChecker:
    """GET без следования редиректов; в деталь — статус и урезанный фрагмент тела с вырезанными секретами."""

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._monotonic = monotonic

    async def __call__(self, check: SmokeCheck) -> SmokeResult:
        started = self._monotonic()
        try:
            async with httpx.AsyncClient(timeout=check.timeout_seconds, follow_redirects=False) as client:
                response = await client.get(check.url)
        except (httpx.HTTPError, ValueError) as exc:
            return SmokeResult(
                check.name, check.url, False, None, f"нет ответа: {type(exc).__name__}", self._monotonic() - started
            )
        duration = self._monotonic() - started
        status = response.status_code
        if status != check.expect_status:
            return SmokeResult(check.name, check.url, False, status, f"HTTP {status}, ждали {check.expect_status}", duration)
        if check.expect_fragment is not None:
            body = response.text[:BODY_SNIPPET_CHARS]
            if check.expect_fragment not in body:
                snippet, _kinds = redact_text(body)
                return SmokeResult(
                    check.name, check.url, False, status, f"HTTP {status}, фрагмента нет в ответе: «{snippet}»", duration
                )
        return SmokeResult(check.name, check.url, True, status, f"HTTP {status}", duration)


# --- Гейт согласия (C05): без одобрения владельца ничего не запускается --------------------------------


class ApprovalGate(Protocol):
    """Расходование согласия владельца на ровно это действие и одну операцию."""

    async def consume(
        self, *, approval_id: uuid.UUID, target: approvals.ActionTarget, operation_id: uuid.UUID
    ) -> None: ...


class OwnerApprovalGate:
    """Реальный гейт: approvals.consume под владельца; согласие расходуется ДО первого шага."""

    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], owner_id: uuid.UUID | str) -> None:
        self._sm = sessionmaker
        self._owner = uuid.UUID(str(owner_id))

    async def consume(
        self, *, approval_id: uuid.UUID, target: approvals.ActionTarget, operation_id: uuid.UUID
    ) -> None:
        async with transaction(self._sm) as session:
            await approvals.consume(
                session,
                owner_id=self._owner,
                approval_id=approval_id,
                target=target,
                operation_id=operation_id,
            )


# --- Результат шагов и ведомость ------------------------------------------------------------------------


@dataclass(frozen=True)
class StepResult:
    """Итог командного шага: код возврата + дословный хвост вывода (урезанный, секреты вырезаны)."""

    name: str  # migrations | switch | rollback
    command: tuple[str, ...]
    ok: bool
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    output_tail: str


@dataclass(frozen=True)
class DeployStatement:
    """Ведомость деплоя/отката (единый формат: период / что проверено / находки / действия / предложения)."""

    deploy_id: str
    operation: str  # deploy | rollback
    approval_id: str
    build_ref: str
    migrations: tuple[str, ...]
    versions: tuple[tuple[str, str], ...]
    auto_rollback: bool
    verdict: str  # green | red | rolled_back
    steps: tuple[StepResult, ...]
    smoke: tuple[SmokeResult, ...]
    post_rollback_smoke: tuple[SmokeResult, ...]
    findings: tuple[str, ...]
    actions: tuple[str, ...]
    proposals: tuple[str, ...]
    started_at: str
    finished_at: str
    version: int = STATEMENT_VERSION


def _safe_tail(text: str) -> str:
    """Хвост вывода для ведомости: урезанный и с вырезанными секретами (B5/B7)."""
    redacted, _kinds = redact_text(text[-OUTPUT_TAIL_CHARS:])
    return redacted


async def _run_command(runner: CommandRunner, step: CommandStep, command: tuple[str, ...]) -> StepResult:
    completed = await runner(command, timeout_seconds=step.timeout_seconds)
    ok = (
        not completed.timed_out
        and completed.exit_code == 0
        and (step.expect_fragment is None or step.expect_fragment in completed.output)
    )
    return StepResult(
        name=step.name,
        command=command,
        ok=ok,
        exit_code=completed.exit_code,
        timed_out=completed.timed_out,
        duration_seconds=completed.duration_seconds,
        output_tail=_safe_tail(completed.output),
    )


def _all_green(smoke: Sequence[SmokeResult]) -> bool:
    """Дымовая зелёная, только когда проверки заданы и все прошли (пустой список — не подтверждение, B40)."""
    return bool(smoke) and all(item.ok for item in smoke)


def _failed_smoke(smoke: Sequence[SmokeResult]) -> list[str]:
    return [f"{item.name} ({item.url}): {item.detail}" for item in smoke if not item.ok]


# --- Сериализация ведомости ----------------------------------------------------------------------------


def statement_to_dict(statement: DeployStatement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "deploy_id": statement.deploy_id,
        "operation": statement.operation,
        "approval_id": statement.approval_id,
        "build_ref": statement.build_ref,
        "migrations": list(statement.migrations),
        "versions": [list(pair) for pair in statement.versions],
        "auto_rollback": statement.auto_rollback,
        "verdict": statement.verdict,
        "steps": [
            {
                "name": step.name,
                "command": list(step.command),
                "ok": step.ok,
                "exit_code": step.exit_code,
                "timed_out": step.timed_out,
                "duration_seconds": step.duration_seconds,
                "output_tail": step.output_tail,
            }
            for step in statement.steps
        ],
        "smoke": [
            {
                "name": item.name,
                "url": item.url,
                "ok": item.ok,
                "status": item.status,
                "detail": item.detail,
                "duration_seconds": item.duration_seconds,
            }
            for item in statement.smoke
        ],
        "post_rollback_smoke": [
            {
                "name": item.name,
                "url": item.url,
                "ok": item.ok,
                "status": item.status,
                "detail": item.detail,
                "duration_seconds": item.duration_seconds,
            }
            for item in statement.post_rollback_smoke
        ],
        "findings": list(statement.findings),
        "actions": list(statement.actions),
        "proposals": list(statement.proposals),
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
    }


def _smoke_from_dict(item: Mapping[str, Any]) -> SmokeResult:
    return SmokeResult(
        name=str(item["name"]),
        url=str(item["url"]),
        ok=bool(item["ok"]),
        status=item.get("status"),
        detail=str(item.get("detail") or ""),
        duration_seconds=float(item.get("duration_seconds") or 0.0),
    )


def statement_from_dict(data: Mapping[str, Any]) -> DeployStatement:
    """Ведомость из JSON-артефакта; чужой формат отклоняется (validation_error), мусор не чиним."""
    if not isinstance(data, Mapping) or data.get("version") != STATEMENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    return DeployStatement(
        deploy_id=str(data["deploy_id"]),
        operation=str(data["operation"]),
        approval_id=str(data["approval_id"]),
        build_ref=str(data["build_ref"]),
        migrations=tuple(str(item) for item in data.get("migrations") or ()),
        versions=tuple((str(pair[0]), str(pair[1])) for pair in data.get("versions") or ()),
        auto_rollback=bool(data.get("auto_rollback")),
        verdict=str(data["verdict"]),
        steps=tuple(
            StepResult(
                name=str(step["name"]),
                command=tuple(str(part) for part in step.get("command") or ()),
                ok=bool(step["ok"]),
                exit_code=step.get("exit_code"),
                timed_out=bool(step.get("timed_out")),
                duration_seconds=float(step.get("duration_seconds") or 0.0),
                output_tail=str(step.get("output_tail") or ""),
            )
            for step in data.get("steps") or ()
        ),
        smoke=tuple(_smoke_from_dict(item) for item in data.get("smoke") or ()),
        post_rollback_smoke=tuple(_smoke_from_dict(item) for item in data.get("post_rollback_smoke") or ()),
        findings=tuple(str(item) for item in data.get("findings") or ()),
        actions=tuple(str(item) for item in data.get("actions") or ()),
        proposals=tuple(str(item) for item in data.get("proposals") or ()),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]),
    )


def render_statement_markdown(statement: DeployStatement) -> str:
    """Человекочитаемая ведомость в едином формате: период / что проверено / находки / действия / предложения."""
    title = {"deploy": "деплоя", "rollback": "отката"}.get(statement.operation, statement.operation)
    lines = [
        f"# Ведомость {title} — {statement.verdict.upper()}",
        "",
        "## Период",
        f"- начало: {statement.started_at}",
        f"- конец: {statement.finished_at}",
        f"- операция: {statement.operation}, сборка: {statement.build_ref}",
        f"- согласие владельца: {statement.approval_id} (израсходовано на операцию {statement.deploy_id})",
        f"- авто-откат заранее оговорён: {'да' if statement.auto_rollback else 'нет'}",
        "",
        "## Что встало (по заявке сборки)",
        f"- сборка: {statement.build_ref}",
    ]
    if statement.versions:
        lines.extend(f"- {component}: {version}" for component, version in statement.versions)
    else:
        lines.append("- версии компонентов не заявлены")
    if statement.migrations:
        lines.append("- миграции (дословно из ведомости integrator'а):")
        lines.extend(f"  - {migration}" for migration in statement.migrations)
    else:
        lines.append("- миграций не заявлено")
    lines.append("")
    lines.append("## Что проверено")
    for step in statement.steps:
        outcome = "ok" if step.ok else "FAIL"
        lines.append(
            f"- шаг `{step.name}` ({' '.join(step.command)}): **{outcome}**, "
            f"exit={step.exit_code}, {step.duration_seconds:.1f}s"
            + (", ТАЙМАУТ" if step.timed_out else "")
        )
        if step.output_tail.strip():
            lines.append(f"  - вывод (хвост, дословно): «{step.output_tail.strip()}»")
    for item in statement.smoke:
        lines.append(
            f"- дымовая `{item.name}` ({item.url}): **{'ok' if item.ok else 'FAIL'}**, "
            f"{item.detail}, {item.duration_seconds:.1f}s"
        )
    for item in statement.post_rollback_smoke:
        lines.append(
            f"- дымовая после отката `{item.name}` ({item.url}): **{'ok' if item.ok else 'FAIL'}**, {item.detail}"
        )
    lines.append("")
    lines.append("## Находки")
    lines.extend(f"- {finding}" for finding in statement.findings or ("нет",))
    lines.append("")
    lines.append("## Действия")
    lines.extend(f"- {action}" for action in statement.actions or ("нет",))
    lines.append("")
    lines.append("## Предложения владельцу")
    lines.extend(f"- {proposal}" for proposal in statement.proposals or ("нет",))
    lines.append("")
    return "\n".join(lines)


# --- Хранение ведомостей (артефакты) --------------------------------------------------------------------


class DeployStatementStore(Protocol):
    """Приём ведомостей на сохранение; реальный — ArtifactDeployStore."""

    async def save(self, statement: DeployStatement) -> str | None: ...


class ArtifactDeployStore:
    """Ведомости деплоя как артефакты owner_private (application/json) от имени PRODUCER_ID.

    Сбой хранения не ломает деплой: save возвращает None (как gateway_evidence / qa_runner).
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

    async def save(self, statement: DeployStatement) -> str | None:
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
                    classification=ArtifactClassification.owner_private,
                    emit_event=False,
                )
                await session.commit()
            return artifact.artifact_id
        except Exception as exc:  # noqa: BLE001 — сбой хранения не должен ронять сам деплой
            log.warning("ведомость деплоя не сохранена (%s)", type(exc).__name__, exc_info=True)
            return None


# --- Оркестрация ----------------------------------------------------------------------------------------


async def _finish(
    *,
    spec: DeploySpec,
    operation: str,
    approval_id: uuid.UUID,
    deploy_id: uuid.UUID,
    verdict: str,
    steps: Sequence[StepResult],
    smoke: Sequence[SmokeResult],
    post_rollback_smoke: Sequence[SmokeResult],
    findings: Sequence[str],
    actions: Sequence[str],
    proposals: Sequence[str],
    store: DeployStatementStore | None,
    clock: Callable[[], datetime],
    started_at: datetime,
) -> DeployStatement:
    statement = DeployStatement(
        deploy_id=deploy_id.hex,
        operation=operation,
        approval_id=str(approval_id),
        build_ref=spec.build_ref.strip(),
        migrations=tuple(item.strip() for item in spec.migrations),
        versions=tuple((component.strip(), version.strip()) for component, version in spec.versions),
        auto_rollback=spec.auto_rollback,
        verdict=verdict,
        steps=tuple(steps),
        smoke=tuple(smoke),
        post_rollback_smoke=tuple(post_rollback_smoke),
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
        started_at=started_at.isoformat(),
        finished_at=clock().isoformat(),
    )
    if store is not None:
        artifact_id = await store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement, findings=(*statement.findings, f"ведомость сохранена артефактом {artifact_id}")
            )
    return statement


async def run_deploy(
    spec: DeploySpec,
    *,
    approval_id: uuid.UUID | str,
    gate: ApprovalGate,
    runner: CommandRunner,
    smoke: SmokeChecker,
    store: DeployStatementStore | None = None,
    plan: DeployPlan | None = None,
    now: Callable[[], datetime] | None = None,
) -> DeployStatement:
    """Деплой по одобрению владельца: согласие → миграции → переключение → дымовые → ведомость.

    Без действующего согласия на эту сборку — отказ (approval_required) до любого запуска.
    Сбой миграций/переключения или красная дымовая — стоп и ведомость; авто-откат только при
    заранее оговорённом `spec.auto_rollback` (ПД-2).
    """
    plan = plan or DeployPlan()
    clock = now or (lambda: datetime.now(UTC))
    started_at = clock()
    deploy_id = uuid.uuid4()
    approval_uuid = uuid.UUID(str(approval_id))

    # Гейт ПД-2/B41: расходуем согласие ДО первого запуска; отказ — исключением, ничего не стартовало.
    await gate.consume(
        approval_id=approval_uuid, target=spec.approval_target(OP_DEPLOY), operation_id=deploy_id
    )

    steps: list[StepResult] = []
    migrations = await _run_command(runner, plan.migrations, plan.migrations.command)
    steps.append(migrations)
    if not migrations.ok:
        return await _finish(
            spec=spec, operation=OP_DEPLOY, approval_id=approval_uuid, deploy_id=deploy_id, verdict=RED,
            steps=steps, smoke=(), post_rollback_smoke=(),
            findings=[f"миграции не применились: exit={migrations.exit_code}"
                      + (", таймаут" if migrations.timed_out else "")],
            actions=["деплой остановлен до переключения: прод на прежней версии",
                     f"согласие {approval_uuid} израсходовано на эту попытку"],
            proposals=["разбор миграций — coder'у через Главного; повторный деплой — новое согласие владельца"],
            store=store, clock=clock, started_at=started_at,
        )

    switch = await _run_command(runner, plan.switch, plan.switch.command)
    steps.append(switch)
    if not switch.ok:
        return await _finish(
            spec=spec, operation=OP_DEPLOY, approval_id=approval_uuid, deploy_id=deploy_id, verdict=RED,
            steps=steps, smoke=(), post_rollback_smoke=(),
            findings=[f"переключение прода не завершилось: exit={switch.exit_code}"
                      + (", таймаут" if switch.timed_out else "")
                      + ("" if switch.exit_code != 0 else ", якорь «active» в выводе не найден")],
            actions=["СТОП: состояние прода не подтверждено; откат не выполнялся (не оговорён)",
                     "дымовые проверки не запускались"],
            proposals=["владельцу: слово на откат (deployer, operation=rollback) или разбор на месте; "
                       "алерт идёт сразу, тихие часы к инциденту не применяются"],
            store=store, clock=clock, started_at=started_at,
        )

    smoke_results = [await smoke(check) for check in plan.smoke_checks]
    if _all_green(smoke_results):
        return await _finish(
            spec=spec, operation=OP_DEPLOY, approval_id=approval_uuid, deploy_id=deploy_id, verdict=GREEN,
            steps=steps, smoke=smoke_results, post_rollback_smoke=(),
            findings=[f"миграции применены ({len(spec.migrations)} заявлено)"
                      if spec.migrations else "миграций не заявлено",
                      f"дымовые проверки зелёные: {len(smoke_results)}/{len(smoke_results)}"],
            actions=[f"деплой {spec.build_ref.strip()} завершён, прод переключён"],
            proposals=["приёмщику: accept-live по чек-листу; кнопка «откатить?» остаётся активной "
                       "(откат — отдельное слово владельца)"],
            store=store, clock=clock, started_at=started_at,
        )

    failed = _failed_smoke(smoke_results)
    if not spec.auto_rollback:
        return await _finish(
            spec=spec, operation=OP_DEPLOY, approval_id=approval_uuid, deploy_id=deploy_id, verdict=RED,
            steps=steps, smoke=smoke_results, post_rollback_smoke=(),
            findings=["красная дымовая после переключения:", *failed],
            actions=["СТОП: прод на новой версии, дымовая красная; авто-откат НЕ оговорён (ПД-2) — "
                     "дальше ничего не трогаем", "доклад владельцу ушёл сразу (тихие часы к инциденту не применяются)"],
            proposals=["владельцу: слово на откат (deployer, operation=rollback) или разбор на месте"],
            store=store, clock=clock, started_at=started_at,
        )

    rollback = await _run_command(runner, plan.rollback, plan.rollback_argv(spec))
    steps.append(rollback)
    post_smoke = [await smoke(check) for check in plan.smoke_checks]
    recovered = rollback.ok and _all_green(post_smoke)
    return await _finish(
        spec=spec, operation=OP_DEPLOY, approval_id=approval_uuid, deploy_id=deploy_id,
        verdict=ROLLED_BACK if recovered else RED,
        steps=steps, smoke=smoke_results, post_rollback_smoke=post_smoke,
        findings=["красная дымовая после переключения:", *failed,
                  "авто-откат был заранее оговорён флагом в согласии (ПД-2)",
                  "откат выполнен, прод возвращён на прежнюю версию" if rollback.ok
                  else f"ОТКАТ НЕ УДАЛСЯ: exit={rollback.exit_code}"],
        actions=[f"restore-server.sh отработал (exit={rollback.exit_code})",
                 "дымовая после отката зелёная" if _all_green(post_smoke) else "дымовая после отката КРАСНАЯ"],
        proposals=["приёмщику: подтвердить восстановление; разбор причин — Главному для hotfix-роя"]
        if recovered else
        ["ЭСКАЛАЦИЯ владельцу: прод в неопределённом состоянии, нужен разбор на месте; "
         "повторный откат — новое согласие"],
        store=store, clock=clock, started_at=started_at,
    )


async def run_rollback(
    spec: DeploySpec,
    *,
    approval_id: uuid.UUID | str,
    gate: ApprovalGate,
    runner: CommandRunner,
    smoke: SmokeChecker,
    store: DeployStatementStore | None = None,
    plan: DeployPlan | None = None,
    now: Callable[[], datetime] | None = None,
) -> DeployStatement:
    """Откат прода по отдельному слову владельца (ПД-2): согласие → restore-server.sh → дымовые → ведомость.

    Согласие на откат — своё (operation="rollback" даёт другой payload_hash): согласие на деплой
    для отката не действует. `spec.rollback_archive` задаёт конкретную копию, иначе — свежайшая.
    """
    plan = plan or DeployPlan()
    clock = now or (lambda: datetime.now(UTC))
    started_at = clock()
    deploy_id = uuid.uuid4()
    approval_uuid = uuid.UUID(str(approval_id))

    await gate.consume(
        approval_id=approval_uuid, target=spec.approval_target(OP_ROLLBACK), operation_id=deploy_id
    )

    rollback = await _run_command(runner, plan.rollback, plan.rollback_argv(spec))
    smoke_results = [await smoke(check) for check in plan.smoke_checks]
    recovered = rollback.ok and _all_green(smoke_results)
    return await _finish(
        spec=spec, operation=OP_ROLLBACK, approval_id=approval_uuid, deploy_id=deploy_id,
        verdict=ROLLED_BACK if recovered else RED,
        steps=(rollback,), smoke=smoke_results, post_rollback_smoke=(),
        findings=[f"restore-server.sh: exit={rollback.exit_code}" + (", таймаут" if rollback.timed_out else ""),
                  *(["дымовые проверки зелёные"] if _all_green(smoke_results) else ["красная дымовая после отката:", *_failed_smoke(smoke_results)])],
        actions=["прод возвращён на прежнюю версию из копии"
                 + (f" ({spec.rollback_archive.strip()})" if spec.rollback_archive else " (свежайшая)")]
        if rollback.ok else ["откат не завершился: прод в неопределённом состоянии"],
        proposals=["приёмщику: accept-live по чек-листу; система на паузе до сверки владельцем (restore-server.sh)"]
        if recovered else
        ["ЭСКАЛАЦИЯ владельцу: откат не восстановил прод, нужен разбор на месте"],
        store=store, clock=clock, started_at=started_at,
    )


__all__ = [
    "APP_ROOT",
    "ApprovalGate",
    "ArtifactDeployStore",
    "CommandRunner",
    "CommandStep",
    "CompletedRun",
    "DeployPlan",
    "DeploySpec",
    "DeployStatement",
    "DeployStatementStore",
    "GREEN",
    "HttpSmokeChecker",
    "MIGRATIONS_COMMAND",
    "OP_DEPLOY",
    "OP_ROLLBACK",
    "OUTPUT_TAIL_CHARS",
    "OwnerApprovalGate",
    "PRODUCER_ID",
    "RED",
    "ROLLED_BACK",
    "ROLLBACK_COMMAND",
    "STATEMENT_VERSION",
    "SWITCH_COMMAND",
    "SmokeCheck",
    "SmokeChecker",
    "SmokeResult",
    "StepResult",
    "SubprocessRunner",
    "VERDICTS",
    "render_statement_markdown",
    "run_deploy",
    "run_rollback",
    "statement_from_dict",
    "statement_to_dict",
]
