"""harness-keeper (Тир 4): хозяин стенда тестов — карантин флаки-тестов, свежесть PG-шаблона, ведомость.

Роль harness-keeper (`архитектура/РОЛИ-2026-10-17.md`; сид — `agents/prompts/role__harness-keeper.md`)
формулирует решения и ведомость; сервис — механика без LLM и без LLM-вызовов:

- реестр карантина (файл JSON): тест (nodeid), причина, дата постановки, кто поставил.
  Постановка идемпотентна — повторный admit того же nodeid новой записи не плодит (дедуп);
- применение карантина к прогону: `deselect_args`/`apply_quarantine` дают список
  `--deselect <nodeid>` для прогонов qa-runner (только pytest-парсер; generic-прогоны
  панели флагов pytest не понимают). Карантинные тесты не блокируют merge-очередь;
  отдельный карантинный прогон настраивает вызывающий (точки подключения — в отчёте роя);
- свежесть PG-шаблона: отметка даты (mtime файла-отметки или timestamptz из таблицы)
  против max_age; протухший шаблон, отметка в будущем или отсутствие отметки — красная
  находка: тесты на таком шаблоне меряют не ту схему или неизвестно какую;
- ведомость единого формата (период / что проверено / находки / действия / предложения).

Ничего не чинит в тестах сам: только карантин и ведомость; починка флаки — coder через
Главного. Причины из вывода прогонов проходят redact_text (B5): в реестр и ведомость
секретоподобное не попадает.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import psycopg

from dontdo.guards.secrets import redact_text
from swarmdeck.services.qa_runner import RunSpec
from swarmdeck.services.qa_runner import Statement as QaStatement
from swarmdeck.wire.errors import ErrorCode, FieldError, SwarmError

log = logging.getLogger("swarmdeck.harness_keeper")

REGISTRY_VERSION = 1
STATEMENT_VERSION = 1
MAX_SUBJECT_CHARS = 1000  # nodeid целиком (path::test[params])
MAX_REASON_CHARS = 500  # как у qa_runner: первая причина, урезанная
MAX_ACTOR_CHARS = 128
TEMPLATE_MAX_AGE = timedelta(days=1)  # шаблон старше суток — тесты меряют вчерашнюю схему
QUARANTINE_REVIEW_AGE = timedelta(days=7)  # неделя в карантине без починки — находка
_CLOCK_SLACK = timedelta(minutes=5)  # допуск на расхождение часов для «отметки в будущем»

DEFAULT_REGISTRY_PATH = Path("backend/tests/quarantine.json")  # относительно repo_root
DEFAULT_TEMPLATE_QUERY = "SELECT refreshed_at FROM harness_template_meta WHERE name = 'pg_test_template'"


# --- Реестр карантина ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class QuarantineEntry:
    """Один тест в карантине: кто, почему, когда и кем поставлен."""

    test: str  # nodeid pytest: path::test[params]
    reason: str
    quarantined_at: str  # ISO (UTC)
    quarantined_by: str  # кто поставил: qa-runner / harness-keeper / owner


class QuarantineStore(Protocol):
    """Хранилище реестра карантина (файл — FileQuarantineStore; артефакты — по образцу qa_runner)."""

    def load(self) -> tuple[QuarantineEntry, ...]: ...

    def save(self, entries: Sequence[QuarantineEntry]) -> None: ...


def _entry_from_dict(item: Mapping[str, Any]) -> QuarantineEntry:
    return QuarantineEntry(
        test=str(item["test"]),
        reason=str(item.get("reason") or ""),
        quarantined_at=str(item["quarantined_at"]),
        quarantined_by=str(item.get("quarantined_by") or ""),
    )


def _entry_to_dict(entry: QuarantineEntry) -> dict[str, Any]:
    return {
        "test": entry.test,
        "reason": entry.reason,
        "quarantined_at": entry.quarantined_at,
        "quarantined_by": entry.quarantined_by,
    }


class FileQuarantineStore:
    """Реестр JSON-файлом {"version": 1, "entries": [...]}; запись атомарна (tmp + replace).

    Нет файла — пустой реестр. Чужая версия, битый JSON или битая запись — SwarmError
    (validation_error): мусор не чиним и молча не проглатываем (registry_unreadable в ведомости).
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> tuple[QuarantineEntry, ...]:
        try:
            raw = self._path.read_text("utf-8")
        except FileNotFoundError:
            return ()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SwarmError(ErrorCode.validation_error) from exc
        if not isinstance(data, Mapping) or data.get("version") != REGISTRY_VERSION:
            raise SwarmError(ErrorCode.validation_error)
        try:
            return tuple(_entry_from_dict(item) for item in data.get("entries") or ())
        except (KeyError, TypeError, AttributeError) as exc:
            raise SwarmError(ErrorCode.validation_error) from exc

    def save(self, entries: Sequence[QuarantineEntry]) -> None:
        content = json.dumps(
            {"version": REGISTRY_VERSION, "entries": [_entry_to_dict(e) for e in entries]},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        tmp.write_text(content + "\n", "utf-8")
        os.replace(tmp, self._path)


def _validation_error(field: str) -> SwarmError:
    return SwarmError(ErrorCode.validation_error, field_errors=[FieldError(field=field, code="invalid")])


def _clean_subject(test: str) -> str:
    """Nodeid для реестра и --deselect: без краевых пробелов и управляющих символов; внутренние
    пробелы параметризованных id сохраняются — pytest сопоставляет nodeid посимвольно."""
    subject = str(test).strip()
    if not subject or len(subject) > MAX_SUBJECT_CHARS or any(ord(c) < 32 for c in subject):
        raise _validation_error("test")
    return subject


def _clean_reason(reason: str) -> str:
    """Причина для реестра: урезанная, однострочная, с вырезанными секретами (B5)."""
    redacted, _kinds = redact_text(" ".join(str(reason).split()))
    return redacted[:MAX_REASON_CHARS] or "причина не указана"


def _clean_actor(actor: str) -> str:
    who = str(actor).strip()
    if not who or len(who) > MAX_ACTOR_CHARS:
        raise _validation_error("by")
    return who


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise _validation_error("now")
    return moment.astimezone(UTC)


def _as_utc(moment: datetime) -> datetime:
    """Дата из данных (запись реестра карантина, отметка шаблона): наивная читается как UTC.

    Сравнение наивной даты из хранилища с aware-«сейчас» не должно ронять обход TypeError
    (ревью К-3). Параметр `now` при этом по-прежнему обязан быть aware (см. _aware).
    """
    if moment.tzinfo is None or moment.utcoffset() is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def admit(
    store: QuarantineStore,
    test: str,
    reason: str,
    *,
    by: str,
    now: datetime,
) -> tuple[QuarantineEntry, bool]:
    """Постановка в карантин, идемпотентно по nodeid: повтор — (существующая запись, False)."""
    subject = _clean_subject(test)
    entries = list(store.load())
    for entry in entries:
        if entry.test == subject:
            return entry, False
    entry = QuarantineEntry(
        test=subject,
        reason=_clean_reason(reason),
        quarantined_at=_aware(now).isoformat(),
        quarantined_by=_clean_actor(by),
    )
    entries.append(entry)
    store.save(entries)
    return entry, True


def release(store: QuarantineStore, test: str) -> bool:
    """Снятие с карантина после починки (чинит coder, keeper только ведёт реестр). True — был и снят."""
    subject = _clean_subject(test)
    entries = list(store.load())
    kept = [entry for entry in entries if entry.test != subject]
    if len(kept) == len(entries):
        return False
    store.save(kept)
    return True


_QA_FLAKY_KINDS = frozenset({"flaky", "flaky_recovered"})


def admit_from_qa_statement(
    store: QuarantineStore,
    statement: QaStatement,
    *,
    by: str = "qa-runner",
    now: datetime | None = None,
) -> tuple[tuple[QuarantineEntry, bool], ...]:
    """Карточки qa-runner'а (findings с route="harness-keeper": flaky/flaky_recovered) → карантин.

    Возвращает (запись, создана_ли) по каждой принятой находке; дедуп — как у admit.
    Прочие находки (new/old/slowdown/...) — не зона harness-keeper'а, пропускаются.
    """
    clock = now or datetime.now(UTC)
    results = []
    for finding in statement.findings:
        if finding.route != "harness-keeper" or finding.kind not in _QA_FLAKY_KINDS:
            continue
        reason = f"{finding.kind}: {finding.detail}" if finding.detail else finding.kind
        results.append(admit(store, finding.subject, reason, by=by, now=clock))
    return tuple(results)


# --- Применение карантина к прогону (--deselect для qa_runner) -------------------------------------------


def deselect_list(entries: Sequence[QuarantineEntry]) -> tuple[str, ...]:
    """Nodeid активного карантина, отсортированные — содержимое для --deselect."""
    return tuple(sorted({entry.test for entry in entries}))


def deselect_args(entries: Sequence[QuarantineEntry]) -> tuple[str, ...]:
    """Плоские аргументы pytest: ("--deselect", nodeid, ...) — для подстановки в команду прогона."""
    return tuple(arg for test in deselect_list(entries) for arg in ("--deselect", test))


def apply_quarantine(
    specs: Sequence[RunSpec], entries: Sequence[QuarantineEntry]
) -> tuple[RunSpec, ...]:
    """Прогоны qa-runner с применённым карантином: --deselect добавляется командам pytest-зон.

    Generic-прогоны (панель) флагов pytest не понимают и не меняются. Пустой карантин —
    список прогонов без изменений.
    """
    if not entries:
        return tuple(specs)
    args = deselect_args(entries)
    return tuple(
        replace(spec, command=(*spec.command, *args)) if spec.parser == "pytest" else spec
        for spec in specs
    )


# --- Свежесть PG-шаблона (дата файла/таблицы) -------------------------------------------------------------


@dataclass(frozen=True)
class TemplateStatus:
    """Отметка даты PG-шаблона; refreshed_at None — отметки нет или она не прочитана."""

    source: str  # откуда отметка: file:<путь> / table
    refreshed_at: datetime | None
    detail: str = ""


class TemplateProbe(Protocol):
    """Источник отметки даты шаблона (в тестах подменяется; реальные — File/Sql ниже)."""

    def __call__(self) -> TemplateStatus: ...


class FileTemplateProbe:
    """Отметка даты — mtime файла-отметки (его трогает тот, кто обновляет шаблон)."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    def __call__(self) -> TemplateStatus:
        source = f"file:{self._path}"
        try:
            stat = self._path.stat()
        except OSError as exc:
            return TemplateStatus(source, None, f"файл-отметка не читается: {type(exc).__name__}")
        return TemplateStatus(source, datetime.fromtimestamp(stat.st_mtime, UTC))


class SqlTemplateProbe:
    """Отметка даты из таблицы: запрос возвращает одну строку с одним timestamptz.

    DSN остаётся в замыкании и никуда не печатается (source ведомости — просто "table").
    Таблицы может не быть или отметка не записана — оба случая честно дают refreshed_at=None
    (станет находкой template_mark_missing), а не исключение. Тип ответа не timestamptz —
    тоже None с detail: чужую схему не угадываем.
    """

    def __init__(
        self,
        conninfo: str,
        *,
        query: str = DEFAULT_TEMPLATE_QUERY,
        connect: Callable[..., Any] = psycopg.connect,
    ) -> None:
        self._conninfo = conninfo
        self._query = query
        self._connect = connect

    def __call__(self) -> TemplateStatus:
        try:
            with self._connect(self._conninfo) as conn:
                row = conn.execute(self._query).fetchone()
        except psycopg.Error as exc:
            return TemplateStatus("table", None, f"запрос отметки не удался: {type(exc).__name__}")
        value = row[0] if row else None
        if value is None:
            return TemplateStatus("table", None, "отметка не записана")
        if not isinstance(value, datetime):
            return TemplateStatus("table", None, f"неожиданный тип отметки: {type(value).__name__}")
        return TemplateStatus("table", value if value.tzinfo else value.replace(tzinfo=UTC))


def assess_template(
    status: TemplateStatus,
    now: datetime,
    *,
    max_age: timedelta = TEMPLATE_MAX_AGE,
) -> tuple[Finding, ...]:
    """Свежесть шаблона → находки. Нет отметки, отметка в будущем или протухла — красная находка.

    Даты нормализуются к UTC перед сравнением: наивная отметка (например, от чужого probe)
    читается как UTC, а не роняет сравнение TypeError (ревью К-3).
    """
    if status.refreshed_at is None:
        return (
            Finding(
                kind="template_mark_missing",
                subject=status.source,
                detail=status.detail or "отметки даты нет: «наверное свежий» не считается",
                route="conductor",
            ),
        )
    mark = _as_utc(status.refreshed_at)
    moment = _as_utc(now)
    if mark > moment + _CLOCK_SLACK:
        return (
            Finding(
                kind="template_mark_in_future",
                subject=status.source,
                detail=f"отметка {mark.isoformat()} в будущем относительно {moment.isoformat()}",
                route="conductor",
            ),
        )
    age = moment - mark
    if age > max_age:
        return (
            Finding(
                kind="template_stale",
                subject=status.source,
                detail=(
                    f"шаблон обновлён {mark.isoformat()} "
                    f"({age.days} дн. назад при лимите {max_age.days} дн.)"
                ),
                route="conductor",
            ),
        )
    return ()


# --- Ведомость (единый формат) ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """Находка ведомости: что случилось и кому карточка (keeper только докладывает, не чинит)."""

    kind: str  # registry_unreadable | quarantine_aged | template_mark_missing | template_mark_in_future | template_stale
    subject: str
    detail: str
    route: str  # conductor (Главный ставит coder'у / обновляет шаблон)


@dataclass(frozen=True)
class Statement:
    """Ведомость harness-keeper (единый формат: период / что проверено / находки / действия / предложения)."""

    run_id: str
    started_at: str
    finished_at: str
    verdict: str  # green | red
    checked: tuple[str, ...]
    findings: tuple[Finding, ...]
    actions: tuple[str, ...]
    proposals: tuple[str, ...]
    extras: Mapping[str, Any] = field(default_factory=dict)
    version: int = STATEMENT_VERSION


_RED_KINDS = frozenset(
    {"registry_unreadable", "template_mark_missing", "template_mark_in_future", "template_stale"}
)


def _verdict(findings: Sequence[Finding]) -> str:
    return "red" if any(f.kind in _RED_KINDS for f in findings) else "green"


def statement_to_dict(statement: Statement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "run_id": statement.run_id,
        "started_at": statement.started_at,
        "finished_at": statement.finished_at,
        "verdict": statement.verdict,
        "checked": list(statement.checked),
        "findings": [
            {"kind": f.kind, "subject": f.subject, "detail": f.detail, "route": f.route}
            for f in statement.findings
        ],
        "actions": list(statement.actions),
        "proposals": list(statement.proposals),
        "extras": dict(statement.extras),
    }


def statement_from_dict(data: Mapping[str, Any]) -> Statement:
    """Ведомость из JSON; чужой формат отклоняется (validation_error), мусор не чиним."""
    if not isinstance(data, Mapping) or data.get("version") != STATEMENT_VERSION:
        raise SwarmError(ErrorCode.validation_error)
    return Statement(
        run_id=str(data["run_id"]),
        started_at=str(data["started_at"]),
        finished_at=str(data["finished_at"]),
        verdict=str(data["verdict"]),
        checked=tuple(str(c) for c in data.get("checked") or ()),
        findings=tuple(
            Finding(
                kind=str(f["kind"]),
                subject=str(f["subject"]),
                detail=str(f.get("detail") or ""),
                route=str(f.get("route") or "conductor"),
            )
            for f in data.get("findings") or ()
        ),
        actions=tuple(str(a) for a in data.get("actions") or ()),
        proposals=tuple(str(p) for p in data.get("proposals") or ()),
        extras=dict(data.get("extras") or {}),
    )


def render_statement_markdown(statement: Statement) -> str:
    """Человекочитаемая ведомость в едином формате + реестр карантина и отметка шаблона, когда есть."""
    lines = [
        f"# Ведомость harness-keeper — {statement.verdict.upper()}",
        "",
        "## Период",
        f"- начало: {statement.started_at}",
        f"- конец: {statement.finished_at}",
        "",
        "## Что проверено",
    ]
    lines.extend(f"- {item}" for item in statement.checked or ("нет",))
    lines.append("")
    lines.append("## Находки")
    if not statement.findings:
        lines.append("- нет")
    for finding in statement.findings:
        lines.append(f"- [{finding.kind}] `{finding.subject}` → {finding.route}: {finding.detail}")
    quarantine = statement.extras.get("quarantine")
    if isinstance(quarantine, Mapping):
        lines += ["", "## Карантин", f"- тестов в реестре: {quarantine.get('total', 0)}"]
        for entry in quarantine.get("entries") or ():
            lines.append(
                f"- `{entry.get('test')}` — с {entry.get('quarantined_at')}, "
                f"поставил {entry.get('quarantined_by')}: {entry.get('reason')}"
            )
    template = statement.extras.get("template")
    if isinstance(template, Mapping):
        lines += [
            "",
            "## PG-шаблон",
            f"- источник отметки: {template.get('source')}",
            f"- отметка: {template.get('refreshed_at') or 'нет'}",
        ]
    lines += ["", "## Действия"]
    lines.extend(f"- {action}" for action in statement.actions or ("нет",))
    lines += ["", "## Предложения"]
    lines.extend(f"- {proposal}" for proposal in statement.proposals or ("нет",))
    lines.append("")
    return "\n".join(lines)


class StatementStore(Protocol):
    """История ведомостей (подключение артефактами — как у qa-runner, точка в REPORT)."""

    def load_latest(self) -> Statement | None: ...

    def save(self, statement: Statement) -> str | None: ...


# --- Обход стенда ------------------------------------------------------------------------------------------


def sweep(
    *,
    quarantine_store: QuarantineStore,
    template_probe: TemplateProbe | None = None,
    template_max_age: timedelta = TEMPLATE_MAX_AGE,
    quarantine_review_age: timedelta = QUARANTINE_REVIEW_AGE,
    now: Callable[[], datetime] | None = None,
    store: StatementStore | None = None,
) -> Statement:
    """Обход стенда: реестр карантина (счёт, возраст) + свежесть PG-шаблона → ведомость.

    Сбой чтения реестра не роняет обход: находка registry_unreadable (красная) и пустой
    карантин в этой ведомости. Шаблон без подключённого probe честно помечается
    «не проверялся» — это повод подключить probe, а не находка.
    """
    clock = now or (lambda: datetime.now(UTC))
    started = _aware(clock())
    checked: list[str] = []
    findings: list[Finding] = []
    actions: list[str] = []
    proposals: list[str] = []

    entries: tuple[QuarantineEntry, ...] = ()
    try:
        entries = quarantine_store.load()
        checked.append(f"реестр карантина: {len(entries)} тестов")
    except (OSError, SwarmError) as exc:
        findings.append(
            Finding(
                kind="registry_unreadable",
                subject="quarantine",
                detail=f"реестр карантина не прочитан: {type(exc).__name__}",
                route="conductor",
            )
        )
        checked.append("реестр карантина: не прочитан")

    aged: list[QuarantineEntry] = []
    for entry in entries:
        try:
            since = datetime.fromisoformat(entry.quarantined_at)
        except ValueError:
            continue  # битая дата не роняет обход; запись видна в реестре
        if started - _as_utc(since) > quarantine_review_age:  # наивная дата из реестра — как UTC (К-3)
            aged.append(entry)
    for entry in aged:
        findings.append(
            Finding(
                kind="quarantine_aged",
                subject=entry.test,
                detail=(
                    f"в карантине с {entry.quarantined_at} "
                    f"(дольше {quarantine_review_age.days} дн.), поставил {entry.quarantined_by}: {entry.reason}"
                ),
                route="conductor",
            )
        )
    if aged:
        actions.append(f"застрявших в карантине: {len(aged)} — Главному для постановки coder'у")
        proposals.append(
            "разобрать застрявшие карантинные тесты: починка coder'ом или осознанное удаление теста"
        )

    template_status: TemplateStatus | None = None
    if template_probe is None:
        checked.append("PG-шаблон: не проверялся (probe не подключён)")
        proposals.append(
            "подключить проверку свежести PG-шаблона: FileTemplateProbe (файл-отметка) "
            "или SqlTemplateProbe (таблица harness_template_meta)"
        )
    else:
        template_status = template_probe()
        if template_status.refreshed_at is not None:  # наивная отметка — как UTC (К-3)
            template_status = replace(template_status, refreshed_at=_as_utc(template_status.refreshed_at))
        template_findings = assess_template(template_status, started, max_age=template_max_age)
        findings.extend(template_findings)
        if template_status.refreshed_at is not None:
            age = started - template_status.refreshed_at
            checked.append(
                f"PG-шаблон: отметка {template_status.refreshed_at.isoformat()} "
                f"(возраст {age.days} дн., лимит {template_max_age.days} дн.)"
            )
        else:
            checked.append(f"PG-шаблон: отметки нет ({template_status.detail or template_status.source})")
        if template_findings:
            proposals.append(
                "обновить PG-шаблон (пересоздание + миграции) и записать свежую отметку даты"
            )

    actions.insert(
        0,
        f"карантин: {len(entries)} тестов; deselect-список для qa_runner "
        + ("готов" if entries else "пуст (прогоны без --deselect)"),
    )

    extras: dict[str, Any] = {
        "quarantine": {
            "total": len(entries),
            "entries": [_entry_to_dict(e) for e in entries],
        },
    }
    if template_status is not None:
        extras["template"] = {
            "source": template_status.source,
            "refreshed_at": (
                template_status.refreshed_at.isoformat() if template_status.refreshed_at else None
            ),
            "max_age_days": template_max_age.days,
        }

    statement = Statement(
        run_id=uuid.uuid4().hex,
        started_at=started.isoformat(),
        finished_at=_aware(clock()).isoformat(),
        verdict=_verdict(findings),
        checked=tuple(checked),
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
        extras=extras,
    )
    if store is not None:
        artifact_id = store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement, actions=(*statement.actions, f"ведомость сохранена артефактом {artifact_id}")
            )
    return statement


__all__ = [
    "DEFAULT_REGISTRY_PATH",
    "DEFAULT_TEMPLATE_QUERY",
    "FileQuarantineStore",
    "FileTemplateProbe",
    "Finding",
    "QuarantineEntry",
    "QuarantineStore",
    "QUARANTINE_REVIEW_AGE",
    "REGISTRY_VERSION",
    "SqlTemplateProbe",
    "STATEMENT_VERSION",
    "Statement",
    "StatementStore",
    "TEMPLATE_MAX_AGE",
    "TemplateProbe",
    "TemplateStatus",
    "admit",
    "admit_from_qa_statement",
    "apply_quarantine",
    "assess_template",
    "deselect_args",
    "deselect_list",
    "release",
    "render_statement_markdown",
    "statement_from_dict",
    "statement_to_dict",
    "sweep",
]
