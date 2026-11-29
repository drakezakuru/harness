"""приёмщик (acceptance): живая приёмка прода после деплоя (РОЛИ-2026-10-17, тир 4; ПД-2).

После деплоя (deployer, зелёная дымовая) приёмщик гоняет `deploy/accept-live.py` на проде —
живую приёмку без побочных эффектов (только чтение и отказы; сам скрипт задач не создаёт).
Прогон разбирается в ведомость приёмки: **чек-лист версионируется** — в ведомости фиксируются
версия чек-листа (`Checklist.version`), версия деплоя (`deploy_ref` из ведомости деплоера),
что именно проверялось (сценарий/проверка дословно из таблицы скрипта) и итог каждой строки.
Новая редакция чек-листа — новая `CHECKLIST_VERSION`: от руки проверки не вычёркиваются.

Вердикт green — только когда прогон завершился кодом 0, все строки таблицы OK и чек-лист
покрыт целиком (ни один ожидаемый сценарий не пропал из вывода): пустой или обрезанный вывод
успехом не считается (B40). Владельцу уходит короткий отчёт простым языком через почтальона.

Вердикт red (хоть одна строка FAIL, прогон не стартовал/упал/таймаут, сценарии пропали) —
инцидентный алерт владельцу через почтальона с кнопками **«Откатить» / «Оставить»**
(ПД-2: тихие часы к инциденту не применяются; сам приёмщик ничего не откатывает — откат
делает deployer и только по слову владельца; до ответа прод не трогает никто). Кнопки —
точка сшивки с ботом: callback_data `postman:accept:rollback:<id8>` / `postman:accept:keep:<id8>`
(контракт как у `postman:q:`/`postman:open:`; обработчик — слой бота, см. отчёт).

Сервис в прод не лезет руками: единственное внешнее действие — запуск скрипта приёмки через
инжектируемый runner (реальный — `deployer.SubprocessRunner`, в тестах — заглушка). Секреты
не читаются: пароль владельца скрипт берёт из файла 600 сам; вывод прогона в ведомость
попадает урезанным и вычищенным `redact_text` (B5/B7). Ведомости хранятся артефактами (C17)
в едином формате: период / что проверено / находки / действия / предложения владельцу.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from dontdo.guards.secrets import redact_text
from swarmdeck.services import postman
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.services.deployer import (
    APP_ROOT,
    OUTPUT_TAIL_CHARS,
    CommandRunner,
    CompletedRun,
)
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.acceptance")

STATEMENT_VERSION = 1
CHECKLIST_VERSION = 1  # редакция чек-листа; меняется только кодом, вместе с EXPECTED_SCENARIOS
# Сценарии, которые обязан покрыть прогон accept-live.py (по его коду на 2026-10-17: k9/k11/k2/k3/k5/k6/b9/k15/p14).
# Пропавший сценарий = чек-лист не покрыт = красный; лишний сценарий = дрейф чек-листа (находка, не красный).
EXPECTED_SCENARIOS: tuple[str, ...] = ("B9", "P14", "P16", "К2", "К3", "К5", "К6", "К9", "К11", "К15")
MAX_SCENARIO_CHARS = 16
MAX_DEPLOY_REF_CHARS = 200
ACCEPT_LIVE_TIMEOUT = 1800.0  # ~50 HTTP-проверок по 20 с worst-case + запас
ALERT_SOURCE = "acceptance"
# «Производитель» ведомостей приёмки в артефактах (свой, не deployer): по (owner, created_by, mime).
PRODUCER_ID = uuid.uuid5(uuid.NAMESPACE_URL, "swarmdeck/acceptance")

# Команда дословно: живой скрипт приёмки на проде. Пароль владельца читает сам скрипт
# из /etc/swarmdeck/secrets/owner_password (права 600) — этот процесс секрет не видит.
ACCEPT_LIVE_COMMAND: tuple[str, ...] = ("python3", f"{APP_ROOT}/deploy/accept-live.py")

GREEN = "green"
RED = "red"
VERDICTS = frozenset({GREEN, RED})

# Префиксы callback_data кнопок вердикта (≤64 байт — жёсткий лимит Bot API; проверяет и postman).
BUTTON_ROLLBACK_PREFIX = "postman:accept:rollback:"
BUTTON_KEEP_PREFIX = "postman:accept:keep:"


# --- Чек-лист (версионируемый) -----------------------------------------------------------------------


@dataclass(frozen=True)
class Checklist:
    """Редакция чек-листа приёмки: версия + сценарии, которые прогон обязан покрыть."""

    version: int
    scenarios: tuple[str, ...]

    def __post_init__(self) -> None:
        if isinstance(self.version, bool) or not isinstance(self.version, int) or self.version < 1:
            raise SwarmError(ErrorCode.validation_error)
        if (
            not isinstance(self.scenarios, tuple)
            or not self.scenarios
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > MAX_SCENARIO_CHARS
                for item in self.scenarios
            )
            or len({item for item in self.scenarios}) != len(self.scenarios)
        ):
            raise SwarmError(ErrorCode.validation_error)


CURRENT_CHECKLIST = Checklist(version=CHECKLIST_VERSION, scenarios=EXPECTED_SCENARIOS)


# --- Разбор вывода accept-live.py ---------------------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    """Одна строка таблицы прогона: сценарий, проверка, итог, деталь (всё дословно из вывода)."""

    scenario: str
    name: str
    ok: bool
    detail: str = ""


def parse_accept_live_output(output: str) -> tuple[CheckResult, ...]:
    """Разбор таблицы `| сценарий | проверка | результат | деталь |` из вывода accept-live.py.

    Шапка и разделитель пропускаются; строки не таблицы (в т.ч. «итого: …») игнорируются.
    Итог засчитывается только по явному «OK» — любая другая пометка строкой считается красной.
    """
    checks: list[CheckResult] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) != 4:
            continue
        scenario, name, mark, detail = cells
        if not scenario or set(scenario) <= {"-", " ", ":"}:  # разделитель |---|---|
            continue
        if scenario.lower() == "сценарий":  # шапка таблицы
            continue
        checks.append(CheckResult(scenario=scenario, name=name, ok=mark == "OK", detail=detail))
    return tuple(checks)


def checklist_drift(
    checks: tuple[CheckResult, ...], checklist: Checklist
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(пропавшие сценарии, лишние сценарии) фактического вывода против чек-листа."""
    seen = {check.scenario for check in checks}
    expected = set(checklist.scenarios)
    missing = tuple(item for item in checklist.scenarios if item not in seen)
    extra = tuple(sorted(seen - expected))
    return missing, extra


# --- Ведомость приёмки ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class AcceptanceStatement:
    """Ведомость приёмки (единый формат: период / что проверено / находки / действия / предложения).

    Версионируемость: `version` — версия формата ведомости, `checklist_version` — редакция
    чек-листа, `deploy_ref` — версия (метка сборки) принимаемого деплоя.
    """

    acceptance_id: str
    deploy_ref: str
    checklist_version: int
    verdict: str  # green | red
    checks: tuple[CheckResult, ...]
    missing_scenarios: tuple[str, ...]
    extra_scenarios: tuple[str, ...]
    exit_code: int | None
    timed_out: bool
    duration_seconds: float
    output_tail: str
    artifact_id: str | None
    alert_message_id: str | None
    findings: tuple[str, ...]
    actions: tuple[str, ...]
    proposals: tuple[str, ...]
    started_at: str
    finished_at: str
    version: int = STATEMENT_VERSION


def _validate_deploy_ref(deploy_ref: Any) -> str:
    """Версия деплоя (метка сборки из ведомости деплоера): непустая строка разумной длины."""
    if not isinstance(deploy_ref, str) or not deploy_ref.strip() or len(deploy_ref) > MAX_DEPLOY_REF_CHARS:
        raise SwarmError(ErrorCode.validation_error)
    return deploy_ref.strip()


def _safe_tail(text: str) -> str:
    """Хвост вывода прогона для ведомости: урезанный и с вырезанными секретами (B5/B7)."""
    redacted, _kinds = redact_text(text[-OUTPUT_TAIL_CHARS:])
    return redacted


# --- Сериализация ведомости ----------------------------------------------------------------------------


def _check_to_dict(check: CheckResult) -> dict[str, Any]:
    return {"scenario": check.scenario, "name": check.name, "ok": check.ok, "detail": check.detail}


def _check_from_dict(item: Mapping[str, Any]) -> CheckResult:
    return CheckResult(
        scenario=str(item["scenario"]),
        name=str(item["name"]),
        ok=bool(item["ok"]),
        detail=str(item.get("detail") or ""),
    )


def statement_to_dict(statement: AcceptanceStatement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "acceptance_id": statement.acceptance_id,
        "deploy_ref": statement.deploy_ref,
        "checklist_version": statement.checklist_version,
        "verdict": statement.verdict,
        "checks": [_check_to_dict(check) for check in statement.checks],
        "missing_scenarios": list(statement.missing_scenarios),
        "extra_scenarios": list(statement.extra_scenarios),
        "exit_code": statement.exit_code,
        "timed_out": statement.timed_out,
        "duration_seconds": statement.duration_seconds,
        "output_tail": statement.output_tail,
        "artifact_id": statement.artifact_id,
        "alert_message_id": statement.alert_message_id,
        "findings": list(statement.findings),
        "actions": list(statement.actions),
        "proposals": list(statement.proposals),
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
    }


def statement_from_dict(data: Mapping[str, Any]) -> AcceptanceStatement:
    """Ведомость из JSON-артефакта; чужой формат отклоняется (validation_error), мусор не чиним."""
    if not isinstance(data, Mapping) or data.get("version") != STATEMENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    return AcceptanceStatement(
        acceptance_id=str(data["acceptance_id"]),
        deploy_ref=str(data["deploy_ref"]),
        checklist_version=int(data["checklist_version"]),
        verdict=str(data["verdict"]),
        checks=tuple(_check_from_dict(item) for item in data.get("checks") or ()),
        missing_scenarios=tuple(str(item) for item in data.get("missing_scenarios") or ()),
        extra_scenarios=tuple(str(item) for item in data.get("extra_scenarios") or ()),
        exit_code=data.get("exit_code"),
        timed_out=bool(data.get("timed_out")),
        duration_seconds=float(data.get("duration_seconds") or 0.0),
        output_tail=str(data.get("output_tail") or ""),
        artifact_id=None if data.get("artifact_id") is None else str(data["artifact_id"]),
        alert_message_id=None if data.get("alert_message_id") is None else str(data["alert_message_id"]),
        findings=tuple(str(item) for item in data.get("findings") or ()),
        actions=tuple(str(item) for item in data.get("actions") or ()),
        proposals=tuple(str(item) for item in data.get("proposals") or ()),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]),
    )


def render_statement_markdown(statement: AcceptanceStatement) -> str:
    """Человекочитаемая ведомость в едином формате: период / что проверено / находки / действия / предложения."""
    lines = [
        f"# Ведомость приёмки — {statement.verdict.upper()}",
        "",
        "## Период",
        f"- начало: {statement.started_at}",
        f"- конец: {statement.finished_at}",
        f"- версия деплоя: {statement.deploy_ref}",
        f"- версия чек-листа: {statement.checklist_version}",
        "",
        "## Что проверено",
        f"- прогон `{' '.join(ACCEPT_LIVE_COMMAND)}`: exit={statement.exit_code}, "
        f"{statement.duration_seconds:.1f}s" + (", ТАЙМАУТ" if statement.timed_out else ""),
        f"- строк проверок: {len(statement.checks)}, прошли: {sum(1 for c in statement.checks if c.ok)}",
    ]
    for check in statement.checks:
        lines.append(
            f"- {check.scenario} | {check.name}: **{'OK' if check.ok else 'FAIL'}**"
            + (f" ({check.detail})" if check.detail else "")
        )
    if statement.missing_scenarios:
        lines.append(f"- сценарии чек-листа НЕ покрыты прогоном: {', '.join(statement.missing_scenarios)}")
    if statement.extra_scenarios:
        lines.append(f"- сценарии вне чек-листа (дрейф): {', '.join(statement.extra_scenarios)}")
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


class AcceptanceStatementStore(Protocol):
    """Приём ведомостей приёмки на сохранение; реальный — ArtifactAcceptanceStore."""

    async def save(self, statement: AcceptanceStatement) -> str | None: ...


class ArtifactAcceptanceStore:
    """Ведомости приёмки как артефакты owner_private (application/json) от имени PRODUCER_ID.

    Сбой хранения не ломает приёмку: save возвращает None (как gateway_evidence / deployer).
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

    async def save(self, statement: AcceptanceStatement) -> str | None:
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
        except Exception as exc:  # noqa: BLE001 — сбой хранения не должен ронять саму приёмку
            log.warning("ведомость приёмки не сохранена (%s)", type(exc).__name__, exc_info=True)
            return None


# --- Сообщения владельцу (простым языком; отправка — через почтальона) -----------------------------------


def decision_buttons(acceptance_id: str) -> list[list[postman.PostmanButton]]:
    """Кнопки вердикта при красном проде: «Откатить» / «Оставить» (ПД-2 — слово владельца).

    callback_data — точка сшивки с ботом: `postman:accept:rollback:<id8>` ставит согласие
    на откат (deployer, operation=rollback), `postman:accept:keep:<id8>` фиксирует решение
    «оставить». Сам приёмщик откат не выполняет никогда.
    """
    token = str(acceptance_id)[:8]
    return [
        [
            postman.PostmanButton("Откатить", callback_data=f"{BUTTON_ROLLBACK_PREFIX}{token}"),
            postman.PostmanButton("Оставить", callback_data=f"{BUTTON_KEEP_PREFIX}{token}"),
        ]
    ]


def format_green_text(statement: AcceptanceStatement) -> str:
    """Отчёт владельцу простым языком при зелёной приёмке."""
    passed = sum(1 for check in statement.checks if check.ok)
    total = len(statement.checks)
    lines = [
        f"<b>Приёмка прода: всё работает</b> (версия {statement.deploy_ref})",
        f"Проверено по чек-листу v{statement.checklist_version}: {passed} из {total} проверок прошли — "
        "вход в панель, ключи, расход, находки, откаты и остальное в норме.",
        "Ничего делать не нужно.",
    ]
    return "\n".join(lines)


def format_red_text(statement: AcceptanceStatement) -> str:
    """Алерт владельцу простым языком при красной приёмке (без простыни логов)."""
    failed = [check for check in statement.checks if not check.ok]
    lines = [
        f"<b>Приёмка прода: ЕСТЬ ПРОБЛЕМА</b> (версия {statement.deploy_ref})",
    ]
    if statement.timed_out or statement.exit_code is None:
        lines.append("Сам прогон приёмки не завершился (таймаут или не стартовал) — состояние прода не подтверждено.")
    elif not statement.checks:
        lines.append("Прогон не выдал ни одной проверки — состояние прода не подтверждено.")
    for check in failed[:5]:
        lines.append(f"• не прошла проверка «{check.scenario}: {check.name}»")
    if len(failed) > 5:
        lines.append(f"• …и ещё {len(failed) - 5} — полный список в ведомости приёмки.")
    if statement.missing_scenarios:
        lines.append(f"• часть чек-листа не выполнилась: {', '.join(statement.missing_scenarios)}.")
    lines.append(
        "Прод пока никто не трогает. Решите: «Откатить» — вернуть прежнюю версию "
        "(выполнит деплоер по вашему согласию), «Оставить» — остаёмся на новой, разбор назначит Главный."
    )
    return "\n".join(lines)


EnqueueFn = Callable[..., Awaitable[Any]]  # сигнатура postman.enqueue


# --- Оркестрация ----------------------------------------------------------------------------------------


def _verdict(run: CompletedRun, checks: tuple[CheckResult, ...], missing: tuple[str, ...]) -> str:
    """green — только по факту: код 0, все строки OK, чек-лист покрыт целиком (B40)."""
    if run.timed_out or run.exit_code is None or run.exit_code != 0:
        return RED
    if not checks or any(not check.ok for check in checks) or missing:
        return RED
    return GREEN


async def run_acceptance(
    session: AsyncSession,
    *,
    deploy_ref: str,
    runner: CommandRunner,
    store: AcceptanceStatementStore | None = None,
    enqueue: EnqueueFn = postman.enqueue,
    checklist: Checklist = CURRENT_CHECKLIST,
    now: Callable[[], datetime] | None = None,
) -> AcceptanceStatement:
    """Одна приёмка прода: accept-live.py → разбор таблицы → ведомость → отчёт/алерт владельцу.

    Владельцу уходит ровно одно сообщение через почтальона: green → короткий отчёт (info),
    red → инцидентный алерт с кнопками «Откатить»/«Оставить» (тихие часы не применяются).
    Дедуп — по (вердикт, версия деплоя) в окне почтальона: повторная приёмка той же сборки
    не спамит. Сообщение ставится в транзакции вызывающего (commit — на стороне job'а).
    """
    deploy_ref = _validate_deploy_ref(deploy_ref)
    clock = now or (lambda: datetime.now(UTC))
    started_at = clock()
    acceptance_id = uuid.uuid4()

    run = await runner(ACCEPT_LIVE_COMMAND, timeout_seconds=ACCEPT_LIVE_TIMEOUT)
    checks = parse_accept_live_output(run.output)
    missing, extra = checklist_drift(checks, checklist)
    verdict = _verdict(run, checks, missing)
    finished_at = clock()

    failed = [check for check in checks if not check.ok]
    findings: list[str] = []
    if run.timed_out or run.exit_code is None:
        findings.append(
            f"прогон accept-live не завершился: exit={run.exit_code}" + (", таймаут" if run.timed_out else "")
        )
    elif run.exit_code != 0 and not failed:
        findings.append(f"прогон accept-live завершился кодом {run.exit_code} без красных строк — вывод неполный")
    if failed:
        findings.append(f"не прошли проверки ({len(failed)} из {len(checks)}): "
                        + ", ".join(f"{check.scenario} «{check.name}»" for check in failed[:10]))
    if missing:
        findings.append("чек-лист покрыт не целиком, нет сценариев: " + ", ".join(missing))
    if extra:
        findings.append("дрейф чек-листа — прогон выдал сценарии вне списка: " + ", ".join(extra))

    if verdict is GREEN:
        actions = [f"прод на версии {deploy_ref} принят: {len(checks)}/{len(checks)} проверок зелёные"]
        proposals = ["нет — штатная приёмка"] if not extra else [
            "обновить чек-лист (CHECKLIST_VERSION) под новые сценарии accept-live.py"
        ]
    else:
        actions = [
            "прод НЕ принят; до слова владельца ничего не трогаем (ПД-2)",
            "владельцу ушёл инцидентный алерт с кнопками «Откатить»/«Оставить» (тихие часы не применяются)",
        ]
        proposals = [
            "владельцу: «Откатить» — откат делает deployer по отдельному согласию; "
            "«Оставить» — разбор красных строк coder'у через Главного",
        ]
        if extra:
            proposals.append("обновить чек-лист (CHECKLIST_VERSION) под новые сценарии accept-live.py")

    statement = AcceptanceStatement(
        acceptance_id=acceptance_id.hex,
        deploy_ref=deploy_ref,
        checklist_version=checklist.version,
        verdict=verdict,
        checks=checks,
        missing_scenarios=missing,
        extra_scenarios=extra,
        exit_code=run.exit_code,
        timed_out=run.timed_out,
        duration_seconds=run.duration_seconds,
        output_tail=_safe_tail(run.output),
        artifact_id=None,
        alert_message_id=None,
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
        started_at=started_at.isoformat(),
        finished_at=finished_at.isoformat(),
    )

    if store is not None:
        artifact_id = await store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement,
                artifact_id=artifact_id,
                findings=(*statement.findings, f"ведомость сохранена артефактом {artifact_id}"),
            )

    if verdict is GREEN:
        result = await enqueue(
            session,
            source=ALERT_SOURCE,
            priority=postman.Priority.info,
            text=format_green_text(statement),
            dedupe_key=f"acceptance:green:{deploy_ref}",
            incident=False,
            at=finished_at,
        )
    else:
        result = await enqueue(
            session,
            source=ALERT_SOURCE,
            priority=postman.Priority.alert,
            text=format_red_text(statement),
            buttons=decision_buttons(statement.acceptance_id),
            dedupe_key=f"acceptance:red:{deploy_ref}",
            incident=True,
            at=finished_at,
        )
    message_id = result.message_id if result.accepted else None
    statement = replace(statement, alert_message_id=message_id)
    if not result.accepted:
        log.info("приёмка %s: сообщение владельцу задедуплено (окно почтальона)", statement.acceptance_id)
    return statement


__all__ = [
    "ACCEPT_LIVE_COMMAND",
    "ACCEPT_LIVE_TIMEOUT",
    "ALERT_SOURCE",
    "ArtifactAcceptanceStore",
    "BUTTON_KEEP_PREFIX",
    "BUTTON_ROLLBACK_PREFIX",
    "CHECKLIST_VERSION",
    "CURRENT_CHECKLIST",
    "EXPECTED_SCENARIOS",
    "GREEN",
    "AcceptanceStatement",
    "AcceptanceStatementStore",
    "Checklist",
    "CheckResult",
    "PRODUCER_ID",
    "RED",
    "STATEMENT_VERSION",
    "VERDICTS",
    "checklist_drift",
    "decision_buttons",
    "format_green_text",
    "format_red_text",
    "parse_accept_live_output",
    "render_statement_markdown",
    "run_acceptance",
    "statement_from_dict",
    "statement_to_dict",
]
