"""backup-keeper (Тир 4): проверка восстановления бэкапов и аудит их состояния.

Раз в месяц свежий архив поднимается в изоляции (временная БД + временный каталог, удаляются
за собой): дымовые проверки — архив читается, БД открывается и числа строк сходятся, миграции
накатываются (`alembic upgrade head` на временной БД), бэкенд отвечает (если пробник подключён);
замеряется время восстановления (RTO-факт против цели ПД-6 ≤ 1 часа). Еженедельно — пульс
таймеров бэкапов (systemd), состояние архивов на VPS и AWS (возраст последней копии против
RPO ≤ 1 часа) и аудит ротации против решённой схемы ПД-6: «часовые копии живут 24 часа, дальше
остаётся последний бэкап дня» — расхождения факта с решённым помечаются находками.

Копии не снимаются и не удаляются: съём делают таймеры (`swarmdeck-ops backup`, pull на AWS),
удаление — ротация внутри `create_backup`. keeper только проверяет и докладывает ведомостью
единого формата (период / что проверено / находки / действия / предложения).

Секреты в копиях не читаются: из архива поднимаются только manifest и числа строк (их формат
проверяет `ops.backup`), восстановление идёт во временную БД с карантином `ops.restore`
(полномочия из архива не наследуются, → B25). Строки подключения живут в env вызова и никуда
не печатаются; любой вывод команд в ведомость попадает через redact_text (B5).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urlencode
from urllib.request import urlopen

import psycopg

from dontdo.guards.secrets import redact_text
from swarmdeck.ops.backup import (
    ARCHIVE_PREFIX,
    ARCHIVE_SUFFIX,
    BackupError,
    PgTarget,
    VerifyReport,
    read_rowcounts,
    row_counts,
    verify_archive,
)
from swarmdeck.ops.restore import ALEMBIC_INI, RestoreRefused, restore_backup
from swarmdeck.ops.restore_check import QUARANTINE_TABLES, drop_database
from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.backup_keeper")

STATEMENT_VERSION = 1
RPO_TARGET_SECONDS = 3600.0  # ПД-6: сколько данных можно потерять
RTO_TARGET_SECONDS = 3600.0  # ПД-6: сколько можно лежать
HOURLY_WINDOW = timedelta(hours=24)  # решённая схема ПД-6: часовые копии живут сутки
WINDOW_MARGIN = 0.9  # окно короче 90% решённого — уже расхождение
AGE_SLACK = 1.5  # допуск к RPO/периоду таймера против флапpingа (разброс pull +2 мин и т.п.)
DETAIL_TAIL_CHARS = 400

DEFAULT_VPS_DIRECTORY = Path("/srv/swarmdeck/backups")
DEFAULT_AWS_DIRECTORY = "~/backup-pull/swarmdeck"


# --- Команды (всё внешнее идёт через Probe, в тестах подменяется) --------------------------------------


@dataclass(frozen=True)
class CmdResult:
    """Итог одной команды: exit_code None — команда не стартовала/таймаут."""

    exit_code: int | None
    output: str
    timed_out: bool = False


class Probe(Protocol):
    """Синхронный запуск команды без shell (реальный — SubprocessProbe, в тестах — заглушка)."""

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult: ...


class SubprocessProbe:
    """subprocess.run без shell; env = os.environ + переданное; вывод stderr склеен с stdout."""

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None, timeout: float = 30.0
    ) -> CmdResult:
        full_env = {**os.environ, **dict(env or {})}
        try:
            proc = subprocess.run(
                list(argv), env=full_env, capture_output=True, check=False, timeout=timeout
            )
        except subprocess.TimeoutExpired as exc:
            tail = (exc.stdout or b"").decode("utf-8", errors="replace")
            return CmdResult(None, f"{tail}\n[таймаут {timeout:.0f}s]", True)
        except OSError as exc:
            return CmdResult(None, f"запуск не удался: {type(exc).__name__}: {exc}")
        output = proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode(
            "utf-8", errors="replace"
        )
        return CmdResult(proc.returncode, output)


def _safe_detail(text: str) -> str:
    """Кусок вывода команды для ведомости: урезанный и с вырезанными секретами (B5)."""
    redacted, _kinds = redact_text(text.strip()[-DETAIL_TAIL_CHARS:])
    return redacted


# --- Таймеры бэкапов (пульс) ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimerSpec:
    """Таймер, за которым следим: systemd unit, локальный или на AWS (через ssh), ожидаемый период."""

    unit: str
    via_ssh: bool = False
    expected_interval_seconds: float = 3600.0


DEFAULT_TIMER_SPECS: tuple[TimerSpec, ...] = (
    TimerSpec("swarmdeck-backup-hourly.timer", expected_interval_seconds=3600.0),
    TimerSpec("swarmdeck-backup.timer", expected_interval_seconds=86400.0),  # суточный якорь 03:10 UTC
    TimerSpec("swarmdeck-backup-pull.timer", via_ssh=True, expected_interval_seconds=3600.0),
)

_TIMER_PROPERTIES = ("LoadState", "ActiveState", "LastTriggerUSec", "NextElapseUSecRealtime")


@dataclass(frozen=True)
class TimerPulse:
    """Снимок таймера: silence_seconds None — не срабатывал ни разу или не прочитан."""

    unit: str
    via_ssh: bool
    reachable: bool  # False — командой состояние не получено ( finding probe_unavailable )
    load_state: str = ""
    active_state: str = ""
    last_trigger: datetime | None = None
    next_elapse: datetime | None = None
    silence_seconds: float | None = None
    detail: str = ""


_SYSTEMCTL_TS = re.compile(r"^\S+\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})\s+(\S+)$")


def parse_systemctl_show(text: str) -> dict[str, str]:
    """Вывод `systemctl show --property=...` — строки key=value; прочее игнорируется."""
    props: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip():
            props[key.strip()] = value.strip()
    return props


def parse_systemctl_timestamp(raw: str) -> datetime | None:
    """'Fri 2026-10-17 00:00:03 UTC' → datetime(UTC); 'n/a', '', мусор → None.

    Часовой пояс в выводе — зона сервера (на VPS и AWS это UTC); чужую зону честно не угадываем:
    принимаем только UTC, остальное — None (станет находкой «не срабатывал/не прочитан»).
    """
    match = _SYSTEMCTL_TS.match(raw.strip())
    if match is None:
        return None
    day, hms, zone = match.groups()
    if zone != "UTC":
        return None
    try:
        return datetime.fromisoformat(f"{day}T{hms}").replace(tzinfo=UTC)
    except ValueError:
        return None


def timer_argv(spec: TimerSpec, *, ssh_host: str | None = None) -> tuple[str, ...]:
    """Команда снятия пульса: локально — systemctl show; на AWS — тот же вызов по ssh (BatchMode, короткий таймаут)."""
    show = ("systemctl", "show", spec.unit, *(f"--property={p}" for p in _TIMER_PROPERTIES))
    if not spec.via_ssh:
        return show
    return (
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        ssh_host or "swarmdeck-aws",
        *show,
    )


def read_pulse(
    spec: TimerSpec,
    probe: Probe,
    now: datetime,
    *,
    ssh_host: str | None = None,
    timeout: float = 15.0,
) -> TimerPulse:
    """Пульс одного таймера; недоступность команды — reachable=False, а не исключение."""
    result = probe(timer_argv(spec, ssh_host=ssh_host), timeout=timeout)
    if result.exit_code != 0:
        return TimerPulse(
            unit=spec.unit,
            via_ssh=spec.via_ssh,
            reachable=False,
            detail=_safe_detail(result.output) or "команда не стартовала",
        )
    props = parse_systemctl_show(result.output)
    last = parse_systemctl_timestamp(props.get("LastTriggerUSec", ""))
    following = parse_systemctl_timestamp(props.get("NextElapseUSecRealtime", ""))
    silence = (now - last).total_seconds() if last is not None else None
    return TimerPulse(
        unit=spec.unit,
        via_ssh=spec.via_ssh,
        reachable=True,
        load_state=props.get("LoadState", ""),
        active_state=props.get("ActiveState", ""),
        last_trigger=last,
        next_elapse=following,
        silence_seconds=silence,
    )


def assess_pulse(
    spec: TimerSpec, pulse: TimerPulse, *, tolerance: float = AGE_SLACK
) -> tuple[Finding, ...]:
    """Молчание/поломка таймера → находки. Красные: бэкапы без таймера не делаются."""
    findings: list[Finding] = []
    if not pulse.reachable:
        findings.append(
            Finding(
                kind="probe_unavailable",
                subject=pulse.unit,
                detail=f"состояние не получено: {pulse.detail or 'нет вывода'}",
                route="conductor",
            )
        )
        return tuple(findings)
    if pulse.load_state != "loaded":
        findings.append(
            Finding(
                kind="timer_missing",
                subject=pulse.unit,
                detail=f"LoadState={pulse.load_state or '?'} — unit не загружен",
                route="conductor",
            )
        )
    elif pulse.active_state != "active":
        findings.append(
            Finding(
                kind="timer_inactive",
                subject=pulse.unit,
                detail=f"ActiveState={pulse.active_state or '?'}",
                route="conductor",
            )
        )
    if pulse.last_trigger is None:
        findings.append(
            Finding(
                kind="timer_never_ran",
                subject=pulse.unit,
                detail="LastTriggerUSec пуст: ни разу не срабатывал или не прочитан",
                route="conductor",
            )
        )
    elif pulse.silence_seconds is not None and (
        pulse.silence_seconds > spec.expected_interval_seconds * tolerance
    ):
        findings.append(
            Finding(
                kind="timer_silent",
                subject=pulse.unit,
                detail=(
                    f"молчит {pulse.silence_seconds / 3600:.1f}ч при периоде "
                    f"{spec.expected_interval_seconds / 3600:.1f}ч"
                ),
                route="conductor",
            )
        )
    return tuple(findings)


# --- Архивы: состояние и возраст -----------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveInfo:
    """Один архив в каталоге: имя, размер, mtime (UTC)."""

    name: str
    size_bytes: int
    mtime: datetime


_ARCHIVE_NAME = re.compile(
    rf"^{re.escape(ARCHIVE_PREFIX)}(\d{{8}}T\d{{12}}Z)-[0-9a-f]{{8}}{re.escape(ARCHIVE_SUFFIX)}$"
)


def archive_stamp(name: str) -> datetime | None:
    """Момент съёмки из имени архива (swarmdeck-backup-<stamp>-<id>.tar.gz); чужое имя → None."""
    match = _ARCHIVE_NAME.match(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def scan_directory(directory: Path) -> tuple[ArchiveInfo, ...]:
    """Архивы каталога по имени и mtime; симлинки и посторонние файлы не считаются."""
    found: list[ArchiveInfo] = []
    for path in Path(directory).iterdir():
        if not (
            path.name.startswith(ARCHIVE_PREFIX)
            and path.name.endswith(ARCHIVE_SUFFIX)
            and path.is_file()
            and not path.is_symlink()
        ):
            continue
        stat = path.stat()
        found.append(
            ArchiveInfo(
                name=path.name,
                size_bytes=stat.st_size,
                mtime=datetime.fromtimestamp(stat.st_mtime, UTC),
            )
        )
    return tuple(sorted(found, key=lambda info: info.name))


def aws_listing_argv(directory: str, *, ssh_host: str) -> tuple[str, ...]:
    """Листинг архивов на AWS: find с печатью 'имя размер mtime_epoch' (GNU find, на AWS Ubuntu он есть)."""
    return (
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        ssh_host,
        "find",
        directory,
        "-maxdepth",
        "1",
        "-name",
        f"{ARCHIVE_PREFIX}*{ARCHIVE_SUFFIX}",
        "-printf",
        "%f %s %T@\\n",
    )


def parse_archive_listing(text: str) -> tuple[ArchiveInfo, ...]:
    """Листинг 'имя размер mtime_epoch' → архивы; битые строки пропускаются (их видно по счётчику)."""
    found: list[ArchiveInfo] = []
    for line in text.splitlines():
        parts = line.rsplit(" ", 2)
        if len(parts) != 3:
            continue
        name, size_raw, mtime_raw = parts
        try:
            found.append(
                ArchiveInfo(
                    name=name,
                    size_bytes=int(size_raw),
                    mtime=datetime.fromtimestamp(float(mtime_raw), UTC),
                )
            )
        except ValueError:
            continue
    return tuple(sorted(found, key=lambda info: info.name))


@dataclass(frozen=True)
class Inventory:
    """Состояние архивов одной стороны (vps/aws); error — листинг не получен."""

    label: str
    archives: tuple[ArchiveInfo, ...] = ()
    error: str | None = None

    @property
    def newest(self) -> ArchiveInfo | None:
        return max(self.archives, key=lambda info: info.mtime) if self.archives else None


def newest_age_seconds(inventory: Inventory, now: datetime) -> float | None:
    newest = inventory.newest
    return (now - newest.mtime).total_seconds() if newest is not None else None


def assess_inventory(
    inventory: Inventory,
    now: datetime,
    *,
    rpo_target_seconds: float = RPO_TARGET_SECONDS,
    slack: float = AGE_SLACK,
) -> tuple[Finding, ...]:
    """Возраст последней копии против RPO. Нет копий или протухли — красная находка."""
    if inventory.error is not None:
        route = "conductor"
        kind = "inventory_unavailable" if inventory.label == "vps" else "probe_unavailable"
        return (Finding(kind=kind, subject=inventory.label, detail=inventory.error, route=route),)
    newest = inventory.newest
    if newest is None:
        return (
            Finding(
                kind="backup_missing",
                subject=inventory.label,
                detail="ни одного архива",
                route="conductor",
            ),
        )
    age = (now - newest.mtime).total_seconds()
    if age > rpo_target_seconds * slack:
        return (
            Finding(
                kind="backup_stale",
                subject=inventory.label,
                detail=(
                    f"последняя копия {newest.name} старше RPO: {age / 3600:.1f}ч "
                    f"> {rpo_target_seconds / 3600:.1f}ч"
                ),
                route="conductor",
            ),
        )
    return ()


# --- Ротация: решённая схема ПД-6 и расхождения факта ----------------------------------------------------


@dataclass(frozen=True)
class RotationPlan:
    """Кого оставить и кого удалить по решённой схеме ПД-6. keeper сам НЕ удаляет — план для ведомости
    и для будущего выравнивания таймеров (отдельная задача)."""

    keep: tuple[str, ...]
    drop: tuple[str, ...]


def plan_rotation(
    archives: Sequence[ArchiveInfo], now: datetime, *, hourly_window: timedelta = HOURLY_WINDOW
) -> RotationPlan:
    """Решённая схема (ПД-6): часовые копии живут 24 часа, дальше остаётся последний бэкап дня (UTC)."""
    cutoff = now - hourly_window
    ordered = sorted(archives, key=lambda info: info.mtime)
    keep: list[str] = []
    last_of_day: dict[Any, ArchiveInfo] = {}
    drop: list[str] = []
    for info in ordered:
        if info.mtime >= cutoff:
            keep.append(info.name)
            continue
        day = info.mtime.date()
        previous = last_of_day.get(day)
        if previous is None:
            last_of_day[day] = info
        else:
            drop.append(previous.name)  # ранняя копия дня уступает более поздней
            last_of_day[day] = info
    keep.extend(last_of_day[day].name for day in sorted(last_of_day))
    return RotationPlan(keep=tuple(keep), drop=tuple(sorted(drop)))


def rotation_divergences(
    inventory: Inventory, now: datetime, *, hourly_window: timedelta = HOURLY_WINDOW
) -> tuple[Finding, ...]:
    """Где фактическое расходится с решённым (ПД-6): окно короче 24ч; за старые сутки больше одной
    копии (консолидация «последний дня» не выполняется). Находки информационные: ротацию правит
    отдельная задача (deployer), не keeper."""
    if inventory.error is not None or not inventory.archives:
        return ()
    findings: list[Finding] = []
    ordered = sorted(inventory.archives, key=lambda info: info.mtime)
    span = (ordered[-1].mtime - ordered[0].mtime).total_seconds()
    if len(ordered) >= 2 and span < hourly_window.total_seconds() * WINDOW_MARGIN:
        findings.append(
            Finding(
                kind="rotation_window_short",
                subject=inventory.label,
                detail=(
                    f"архивов {len(ordered)}, окно {span / 3600:.1f}ч < решённых "
                    f"{hourly_window.total_seconds() / 3600:.0f}ч: ротация вытесняет часовые раньше суток"
                ),
                route="deployer",
            )
        )
    plan = plan_rotation(ordered, now, hourly_window=hourly_window)
    if plan.drop:
        findings.append(
            Finding(
                kind="last_of_day_not_applied",
                subject=inventory.label,
                detail=(
                    f"старше {hourly_window.total_seconds() / 3600:.0f}ч лежит лишних копий: "
                    f"{len(plan.drop)} — консолидация «последний бэкап дня» не выполняется"
                ),
                route="deployer",
            )
        )
    return tuple(findings)


# --- Проверка восстановления (раз в месяц) ---------------------------------------------------------------


@dataclass(frozen=True)
class PhaseResult:
    """Одна фаза проверки восстановления; status: ok | failed | skipped (например, пробник не подключён)."""

    name: str
    status: str
    duration_seconds: float
    detail: str = ""


@dataclass(frozen=True)
class RestoreReport:
    """Итог ежемесячной проверки: фазы с замерами, расхождения строк, RTO-факт (сумма фаз без уборки)."""

    archive: str
    ok: bool
    phases: tuple[PhaseResult, ...]
    rto_seconds: float
    mismatches: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True)
class ProbeOutcome:
    ok: bool
    detail: str = ""


class BackendProbe(Protocol):
    """Дымовая проверка «бэкенд отвечает» против временной БД. Поднимает бэкенд тот, кто проводит
    проверку (изоляция — его забота); keeper только спрашивает готовый пробник."""

    def __call__(self, target: PgTarget) -> ProbeOutcome: ...


class HttpBackendProbe:
    """GET health-URL уже поднятого бэкенда (URL задаёт оператор проверки); 200 → ok."""

    def __init__(self, url: str, *, timeout: float = 5.0) -> None:
        self._url = url
        self._timeout = timeout

    def __call__(self, target: PgTarget) -> ProbeOutcome:
        del target  # пробнику нужен только URL; DSN временной БД у того, кто поднял бэкенд
        started = time.monotonic()
        try:
            with urlopen(self._url, timeout=self._timeout) as response:  # noqa: S310 — URL оператора
                status = response.status
        except Exception as exc:  # noqa: BLE001 — любой сбой сети = «не отвечает», деталь без секретов
            return ProbeOutcome(False, f"{type(exc).__name__}")
        return ProbeOutcome(status == 200, f"HTTP {status} за {time.monotonic() - started:.1f}s")


def _sqlalchemy_url(target: PgTarget) -> str:
    """DSN для alembic (env.py ждёт URL, а не libpq-строку). Только в env вызова, никогда в лог/ведомость."""
    parts = target.parts
    userinfo = ""
    if parts.get("user"):
        userinfo = quote(parts["user"])
        if parts.get("password"):
            userinfo += ":" + quote(parts["password"])
        userinfo += "@"
    query = urlencode({k: parts[k] for k in ("host", "port") if parts.get(k)})
    url = f"postgresql+psycopg://{userinfo}/{quote(target.dbname)}"
    return f"{url}?{query}" if query else url


def _db_exists(admin: PgTarget, name: str) -> bool:
    with psycopg.connect(admin.with_db("postgres").conninfo(), autocommit=True) as conn:
        return conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is not None


def _actual_counts(target: PgTarget) -> dict[str, int]:
    with psycopg.connect(target.conninfo()) as conn:
        return row_counts(conn)


def compare_counts(
    expected: Mapping[str, int], actual: Mapping[str, int], *, skip: frozenset[str] = QUARANTINE_TABLES
) -> tuple[str, ...]:
    """Расхождения чисел строк с архивом; карантинные таблицы меняются по замыслу restore (hold'ы)."""
    mismatches = [
        f"{table}: в архиве {count}, после восстановления {actual.get(table)}"
        for table, count in sorted(expected.items())
        if table not in skip and actual.get(table) != count
    ]
    mismatches += [
        f"{table}: есть после восстановления, но не записана в архиве"
        for table in sorted(set(actual) - set(expected))
        if table not in skip
    ]
    return tuple(mismatches)


def verify_restore(
    archive: Path,
    *,
    admin: PgTarget,
    probe: Probe,
    backend_probe: BackendProbe | None = None,
    run_migrations: bool = True,
    alembic_ini: Path = ALEMBIC_INI,
    migrations_timeout: float = 600.0,
    new_db: str | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    verify: Callable[[Path], VerifyReport] = verify_archive,
    restore: Callable[..., Any] = restore_backup,
    expected_counts: Callable[[Path], dict[str, int] | None] = read_rowcounts,
    actual_counts: Callable[[PgTarget], dict[str, int]] = _actual_counts,
    db_exists: Callable[[PgTarget, str], bool] = _db_exists,
    drop_db: Callable[[PgTarget, str], None] = drop_database,
) -> RestoreReport:
    """Свежий архив → временная БД → дымовые проверки → уборка. Только изоляция: временная БД
    (удаляется за собой, и только если создана здесь) и временный каталог артефактов.

    Фазы: verify (архив читается) → restore (БД открывается, строки сходятся) → migrations
    (alembic upgrade head) → backend (пробник, если подключён). RTO-факт — сумма фаз без уборки.
    """
    phases: list[PhaseResult] = []
    started = monotonic()
    db_name = new_db or f"swd_keeper_{uuid.uuid4().hex[:12]}"

    def finish(note: str | None = None, mismatches: tuple[str, ...] = ()) -> RestoreReport:
        rto = monotonic() - started
        # skipped (пробник не подключён) — не неудача: дымовая часть бэкенда просто не проверялась
        ok = bool(phases) and not any(p.status == "failed" for p in phases) and not mismatches
        return RestoreReport(archive.name, ok, tuple(phases), rto, mismatches, note)

    moment = monotonic()
    report = verify(archive)
    if not report.ok:
        phases.append(
            PhaseResult("verify", "failed", monotonic() - moment, _safe_detail("; ".join(report.problems)))
        )
        return finish("архив не прошёл проверку")
    phases.append(PhaseResult("verify", "ok", monotonic() - moment, "хэши и ссылки manifest сошлись"))

    if db_exists(admin, db_name):
        phases.append(PhaseResult("restore", "failed", 0.0, f"временная база {db_name} уже есть: чужую не трогаем"))
        return finish("временная база занята")

    created = False
    try:
        with tempfile.TemporaryDirectory(prefix="swd-keeper-") as scratch:
            moment = monotonic()
            try:
                restore(archive, admin=admin, new_db=db_name, artifact_root=Path(scratch).resolve() / "store")
                created = True
            except RestoreRefused as refused:
                phases.append(
                    PhaseResult(
                        "restore",
                        "failed",
                        monotonic() - moment,
                        _safe_detail("; ".join((refused.reason, *refused.problems))),
                    )
                )
                return finish("восстановление отклонено")
            except BackupError as exc:
                phases.append(
                    PhaseResult("restore", "failed", monotonic() - moment, _safe_detail(str(exc)))
                )
                return finish("восстановление не удалось")
            phases.append(PhaseResult("restore", "ok", monotonic() - moment, "дамп развёрнут, карантин поставлен"))
            target = admin.with_db(db_name)
            moment = monotonic()
            try:
                counts = actual_counts(target)
            except psycopg.Error as exc:
                phases.append(
                    PhaseResult("smoke_db", "failed", monotonic() - moment, f"временная БД не открывается: {type(exc).__name__}")
                )
                return finish("временная БД не открывается")
            note: str | None = None
            try:
                expected = expected_counts(archive)
            except BackupError as exc:
                expected = None
                note = f"числа строк в архиве не читаются: {exc}"
            mismatches: tuple[str, ...] = ()
            if expected is not None:
                mismatches = compare_counts(expected, counts)
            if mismatches:
                phases.append(
                    PhaseResult("smoke_db", "failed", monotonic() - moment, _safe_detail("; ".join(mismatches[:5])))
                )
                return finish("числа строк разошлись", mismatches)
            detail = note or f"БД открывается, таблиц: {len(counts)}, строки сходятся"
            phases.append(PhaseResult("smoke_db", "ok", monotonic() - moment, detail))

            if run_migrations:
                moment = monotonic()
                env = {"SWARMDECK_MIGRATION_DSN": _sqlalchemy_url(target)}  # только env, никогда в лог
                result = probe(
                    (sys.executable, "-m", "alembic", "-c", str(alembic_ini), "upgrade", "head"),
                    env=env,
                    timeout=migrations_timeout,
                )
                status = "ok" if result.exit_code == 0 else "failed"
                phases.append(
                    PhaseResult(
                        "migrations",
                        status,
                        monotonic() - moment,
                        "миграции накатываются" if status == "ok" else _safe_detail(result.output),
                    )
                )
                if status != "ok":
                    return finish("миграции не накатились")

            moment = monotonic()
            if backend_probe is None:
                phases.append(
                    PhaseResult("backend", "skipped", 0.0, "пробник бэкенда не подключён")
                )
            else:
                try:
                    outcome = backend_probe(target)
                except Exception as exc:  # noqa: BLE001 — сбой пробника = «бэкенд не отвечает»
                    outcome = ProbeOutcome(False, type(exc).__name__)
                phases.append(
                    PhaseResult(
                        "backend",
                        "ok" if outcome.ok else "failed",
                        monotonic() - moment,
                        _safe_detail(outcome.detail),
                    )
                )
                if not outcome.ok:
                    return finish("бэкенд не отвечает")
    finally:
        if created:
            drop_db(admin, db_name)  # убираем только базу, которую создали здесь
    return finish()


# --- Ведомость (единый формат) --------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    """Находка ведомости: что случилось и кому карточка (keeper только докладывает, не чинит)."""

    kind: str  # см. *_KINDS ниже
    subject: str
    detail: str
    route: str  # conductor (тревога) | deployer (выравнивание под ПД-6)


@dataclass(frozen=True)
class Statement:
    """Ведомость backup-keeper (единый формат: период / что проверено / находки / действия / предложения)."""

    run_id: str
    kind: str  # weekly | monthly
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
    {
        "backup_missing",
        "backup_stale",
        "inventory_unavailable",
        "timer_missing",
        "timer_inactive",
        "timer_never_ran",
        "timer_silent",
        "restore_failed",
        "rto_exceeded",
    }
)


def _verdict(findings: Sequence[Finding]) -> str:
    return "red" if any(f.kind in _RED_KINDS for f in findings) else "green"


def statement_to_dict(statement: Statement) -> dict[str, Any]:
    return {
        "version": statement.version,
        "run_id": statement.run_id,
        "kind": statement.kind,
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
        kind=str(data["kind"]),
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
    """Человекочитаемая ведомость в едином формате + блоки RTO и ротации, когда они есть."""
    title_kind = {"weekly": "еженедельный аудит", "monthly": "проверка восстановления"}.get(
        statement.kind, statement.kind
    )
    lines = [
        f"# Ведомость backup-keeper — {statement.verdict.upper()} ({title_kind})",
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
    rto = statement.extras.get("rto")
    if isinstance(rto, Mapping):
        lines += [
            "",
            "## RTO (ПД-6)",
            f"- факт: {float(rto.get('rto_seconds') or 0):.0f}s при цели ≤ {float(rto.get('rto_target_seconds') or 0):.0f}s",
        ]
        for phase in rto.get("phases") or ():
            lines.append(
                f"- фаза `{phase.get('name')}`: {phase.get('status')} за {float(phase.get('duration_seconds') or 0):.1f}s"
                + (f" — {phase.get('detail')}" if phase.get("detail") else "")
            )
    rotation = statement.extras.get("rotation")
    if isinstance(rotation, Mapping):
        lines += ["", "## Ротация (ПД-6)", f"- решено: {rotation.get('decided', '')}"]
        for label, observed in (rotation.get("observed") or {}).items():
            lines.append(f"- {label}: {observed}")
    lines += ["", "## Действия"]
    lines.extend(f"- {action}" for action in statement.actions or ("нет",))
    lines += ["", "## Предложения"]
    lines.extend(f"- {proposal}" for proposal in statement.proposals or ("нет",))
    lines.append("")
    return "\n".join(lines)


class StatementStore(Protocol):
    """История ведомостей (подключение артефактами — как у qa-runner, точка в REPORT)."""

    def load_latest(self, kind: str) -> Statement | None: ...

    def save(self, statement: Statement) -> str | None: ...


def _finish_statement(
    kind: str,
    started: datetime,
    clock: Callable[[], datetime],
    checked: Sequence[str],
    findings: Sequence[Finding],
    actions: Sequence[str],
    proposals: Sequence[str],
    extras: Mapping[str, Any],
) -> Statement:
    return Statement(
        run_id=uuid.uuid4().hex,
        kind=kind,
        started_at=started.isoformat(),
        finished_at=clock().isoformat(),
        verdict=_verdict(findings),
        checked=tuple(checked),
        findings=tuple(findings),
        actions=tuple(actions),
        proposals=tuple(proposals),
        extras=dict(extras),
    )


# --- Еженедельный аудит -----------------------------------------------------------------------------------


def _read_inventory(
    label: str,
    *,
    directory: str,
    probe: Probe,
    ssh_host: str | None = None,
) -> Inventory:
    """Листинг одной стороны: vps — локальный каталог, aws — find по ssh; сбой → Inventory(error)."""
    if label == "vps":
        try:
            return Inventory(label, scan_directory(Path(directory)))
        except OSError as exc:
            return Inventory(label, error=f"каталог {directory} не читается: {type(exc).__name__}")
    if ssh_host is None:
        return Inventory(label, error="канал к AWS не настроен (aws_host не задан)")
    result = probe(aws_listing_argv(directory, ssh_host=ssh_host), timeout=20.0)
    if result.exit_code != 0:
        return Inventory(label, error=f"листинг AWS не получен: {_safe_detail(result.output)}")
    return Inventory(label, parse_archive_listing(result.output))


def weekly_audit(
    *,
    probe: Probe,
    vps_directory: Path = DEFAULT_VPS_DIRECTORY,
    aws_directory: str = DEFAULT_AWS_DIRECTORY,
    aws_host: str | None = None,
    timer_specs: Sequence[TimerSpec] = DEFAULT_TIMER_SPECS,
    rpo_target_seconds: float = RPO_TARGET_SECONDS,
    hourly_window: timedelta = HOURLY_WINDOW,
    now: Callable[[], datetime] | None = None,
    store: StatementStore | None = None,
) -> Statement:
    """Еженедельно: пульс таймеров, возраст последних копий на обоих серверах (RPO), ротация vs ПД-6."""
    clock = now or (lambda: datetime.now(UTC))
    started = clock()
    checked: list[str] = []
    findings: list[Finding] = []
    actions: list[str] = []
    proposals: list[str] = []

    aws_noted = False
    for spec in timer_specs:
        if spec.via_ssh and aws_host is None:
            if not aws_noted:  # одна пометка на все AWS-таймеры, а не по находке на каждый
                aws_noted = True
                checked.append("таймеры AWS: не опрашиваются — канал не настроен")
                findings.append(
                    Finding(
                        kind="probe_unavailable",
                        subject="aws",
                        detail="aws_host не задан: пульс pull-таймера и листинг AWS не проверены",
                        route="conductor",
                    )
                )
                proposals.append(
                    "настроить канал состояния AWS (ssh-alias для probe либо статус-файл, "
                    "который pull-скрипт кладёт на VPS при каждом заборе)"
                )
            continue
        pulse = read_pulse(spec, probe, started, ssh_host=aws_host)
        findings.extend(assess_pulse(spec, pulse))
        if pulse.reachable:
            last = pulse.last_trigger.isoformat() if pulse.last_trigger else "никогда"
            checked.append(
                f"таймер `{spec.unit}` ({'aws' if spec.via_ssh else 'vps'}): "
                f"{pulse.active_state or '?'}, последний запуск {last}"
            )
        else:
            checked.append(f"таймер `{spec.unit}`: состояние не получено")

    inventories: list[Inventory] = []
    for label, directory in (("vps", str(vps_directory)), ("aws", aws_directory)):
        inventory = _read_inventory(
            label,
            directory=directory,
            probe=probe,
            ssh_host=aws_host if label == "aws" else None,
        )
        inventories.append(inventory)
        findings.extend(
            assess_inventory(inventory, started, rpo_target_seconds=rpo_target_seconds)
        )
        findings.extend(rotation_divergences(inventory, started, hourly_window=hourly_window))
        if inventory.error is None:
            age = newest_age_seconds(inventory, started)
            checked.append(
                f"архивы {label}: {len(inventory.archives)} шт"
                + (f", последняя {inventory.newest.name} ({age / 3600:.1f}ч назад)" if age is not None else "")
            )
        else:
            checked.append(f"архивы {label}: {inventory.error}")

    observed: dict[str, str] = {}
    for inventory in inventories:
        if inventory.error is not None:
            observed[inventory.label] = f"не опрошено: {inventory.error}"
            continue
        span = (
            (inventory.archives[-1].mtime - inventory.archives[0].mtime).total_seconds() / 3600
            if len(inventory.archives) >= 2
            else 0.0
        )
        observed[inventory.label] = f"архивов {len(inventory.archives)}, окно {span:.1f}ч"

    stale = sum(1 for f in findings if f.kind in ("backup_missing", "backup_stale"))
    timers_bad = sum(
        1
        for f in findings
        if f.kind in ("timer_missing", "timer_inactive", "timer_never_ran", "timer_silent")
    )
    diverged = sum(1 for f in findings if f.route == "deployer")
    actions.append(
        f"таймеров сбойных: {timers_bad}, сторон без свежей копии: {stale}, расхождений ротации: {diverged}"
    )
    if stale or timers_bad:
        actions.append("карточка Главному: копии или их таймеры не в норме — разобраться до следующего часа")
    if diverged:
        actions.append("карточка deployer: выравнивание ротации под ПД-6 (отдельная задача, keeper не удаляет)")
        proposals.append(
            "выровнять ротацию под решённую схему: часовые 24ч → последний дня "
            "(swarmdeck-ops, pull-таймер, документ БЭКАПЫ-ЕЖЕЧАСНЫЕ-НА-AWS)"
        )

    extras = {
        "rotation": {
            "decided": "часовые копии живут 24ч, дальше — последний бэкап дня; RPO ≤ 1ч, RTO ≤ 1ч",
            "observed": observed,
        },
        "rpo_target_seconds": rpo_target_seconds,
    }
    statement = _finish_statement(
        "weekly", started, clock, checked, findings, actions, proposals, extras
    )
    if store is not None:
        artifact_id = store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement, actions=(*statement.actions, f"ведомость сохранена артефактом {artifact_id}")
            )
    return statement


# --- Ежемесячная проверка восстановления ------------------------------------------------------------------


def monthly_restore_check(
    *,
    admin: PgTarget,
    probe: Probe,
    directory: Path = DEFAULT_VPS_DIRECTORY,
    backend_probe: BackendProbe | None = None,
    rto_target_seconds: float = RTO_TARGET_SECONDS,
    now: Callable[[], datetime] | None = None,
    store: StatementStore | None = None,
    **verify_kwargs: Any,
) -> Statement:
    """Раз в месяц: новейший архив → изолированное восстановление → дымовые проверки → RTO-факт."""
    clock = now or (lambda: datetime.now(UTC))
    started = clock()
    checked: list[str] = []
    findings: list[Finding] = []
    actions: list[str] = []
    proposals: list[str] = []

    try:
        archives = scan_directory(directory)
    except OSError as exc:
        archives = ()
        findings.append(
            Finding("inventory_unavailable", "vps", f"каталог {directory} не читается: {type(exc).__name__}", "conductor")
        )
    newest = archives[-1] if archives else None
    report: RestoreReport | None = None
    if newest is None and not findings:
        findings.append(Finding("backup_missing", "vps", f"в {directory} нет ни одного архива", "conductor"))
    if newest is not None:
        checked.append(f"архив {newest.name} ({newest.size_bytes / 1024 / 1024:.1f} МБ)")
        report = verify_restore(
            directory / newest.name,
            admin=admin,
            probe=probe,
            backend_probe=backend_probe,
            **verify_kwargs,
        )
        for phase in report.phases:
            checked.append(
                f"фаза {phase.name}: {phase.status} за {phase.duration_seconds:.1f}s"
                + (f" — {phase.detail}" if phase.detail else "")
            )
        if not report.ok:
            failed = next((p for p in report.phases if p.status == "failed"), None)
            findings.append(
                Finding(
                    kind="restore_failed",
                    subject=newest.name,
                    detail=(
                        f"фаза {failed.name}: {failed.detail}" if failed else (report.note or "не удалось")
                    ),
                    route="conductor",
                )
            )
        if report.rto_seconds > rto_target_seconds:
            findings.append(
                Finding(
                    kind="rto_exceeded",
                    subject=newest.name,
                    detail=f"RTO-факт {report.rto_seconds:.0f}s > цели {rto_target_seconds:.0f}s",
                    route="conductor",
                )
            )
        actions.append(
            f"RTO-факт: {report.rto_seconds:.0f}s при цели ≤ {rto_target_seconds:.0f}s; "
            f"восстановление: {'успех' if report.ok else 'НЕ УДАЛОСЬ'}"
        )
        if any(p.name == "backend" and p.status == "skipped" for p in report.phases):
            proposals.append(
                "подключить пробник бэкенда: поднять uvicorn против временной БД и передать "
                "HttpBackendProbe(health-URL) в monthly_restore_check"
            )
    extras: dict[str, Any] = {"rto_target_seconds": rto_target_seconds}
    if report is not None:
        extras["rto"] = {
            "rto_seconds": report.rto_seconds,
            "rto_target_seconds": rto_target_seconds,
            "archive": report.archive,
            "phases": [
                {"name": p.name, "status": p.status, "duration_seconds": p.duration_seconds, "detail": p.detail}
                for p in report.phases
            ],
        }
    statement = _finish_statement(
        "monthly", started, clock, checked, findings, actions, proposals, extras
    )
    if store is not None:
        artifact_id = store.save(statement)
        if artifact_id is not None:
            statement = replace(
                statement, actions=(*statement.actions, f"ведомость сохранена артефактом {artifact_id}")
            )
    return statement


__all__ = [
    "AGE_SLACK",
    "ArchiveInfo",
    "BackendProbe",
    "CmdResult",
    "DEFAULT_AWS_DIRECTORY",
    "DEFAULT_TIMER_SPECS",
    "DEFAULT_VPS_DIRECTORY",
    "Finding",
    "HOURLY_WINDOW",
    "HttpBackendProbe",
    "Inventory",
    "PhaseResult",
    "Probe",
    "ProbeOutcome",
    "RPO_TARGET_SECONDS",
    "RTO_TARGET_SECONDS",
    "RestoreReport",
    "RotationPlan",
    "STATEMENT_VERSION",
    "Statement",
    "StatementStore",
    "SubprocessProbe",
    "TimerPulse",
    "TimerSpec",
    "archive_stamp",
    "assess_inventory",
    "assess_pulse",
    "aws_listing_argv",
    "compare_counts",
    "monthly_restore_check",
    "newest_age_seconds",
    "parse_archive_listing",
    "parse_systemctl_show",
    "parse_systemctl_timestamp",
    "plan_rotation",
    "read_pulse",
    "render_statement_markdown",
    "rotation_divergences",
    "scan_directory",
    "statement_from_dict",
    "statement_to_dict",
    "timer_argv",
    "verify_restore",
    "weekly_audit",
]
