"""Перезапуск службы `swarmdeck-roy-worker` по кнопке владельца.

Зачем: worker держит код в памяти и живёт сутками. После деплоя он продолжает работать
старым кодом (так не подхватился новый модуль ledger), пока его не перезапустят руками.
Кнопка в панели делает то же самое, но с подтверждением и записью в аудит.

Почему systemctl, а не сигнал процессу: службой управляет systemd (`Restart=on-failure`,
`ExecStart=/usr/local/bin/roy-worker`), и только он знает про unit, лимиты и журнал.
`systemctl` вызывается без shell и в отдельном потоке: блокирующий subprocess не должен
останавливать event loop, который в это время обслуживает панель.

Почему замок: два одновременных `systemctl restart` дают гонку и «flapping»; второй запрос
получает `state_conflict`, а не запускает ещё один рестарт.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from swarmdeck.wire.errors import ErrorCode, SwarmError

log = logging.getLogger("swarmdeck.roy_worker_restart")

UNIT_ENV = "SWARMDECK_ROY_WORKER_UNIT"
DEFAULT_UNIT = "swarmdeck-roy-worker"
TIMEOUT_S = 60.0
# Сколько ждём, пока systemd доведёт unit до active после restart.
READY_TIMEOUT_S = 20.0
READY_POLL_S = 0.5

# Один рестарт на процесс. Флаг, а не asyncio.Lock: проверка и установка идут без await,
# поэтому в одном потоке event loop они атомарны, и флаг не привязан к конкретному циклу
# (модульный Lock в тестах с разными циклами ведёт себя непредсказуемо).
_restarting = False


def unit_name() -> str:
    """Имя unit: на боевом узле — по умолчанию, в тестах и на других узлах — из окружения."""
    return (os.environ.get(UNIT_ENV) or DEFAULT_UNIT).strip() or DEFAULT_UNIT


async def run_systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    """Вызов `systemctl` без shell. Отдельная функция — тесты подменяют её, не трогая систему."""
    def call() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["systemctl", *args],
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
            check=False,
        )

    return await asyncio.to_thread(call)


def _failure(action: str, result: subprocess.CompletedProcess[str] | None = None) -> SwarmError:
    """Ошибка без вывода systemctl в ответе: в stderr бывают пути и имена юнитов, а не только причина."""
    if result is not None:
        log.error("systemctl %s: код %s, stderr: %s", action, result.returncode, (result.stderr or "").strip()[:500])
    return SwarmError(ErrorCode.dependency_unavailable, message=f"systemctl {action} не выполнен.")


async def _show(unit: str, prop: str) -> str | None:
    try:
        result = await run_systemctl("show", unit, f"--property={prop}", "--value")
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("systemctl show недоступен: %s", type(exc).__name__)
        raise _failure("show") from None
    if result.returncode != 0:
        raise _failure("show", result)
    value = (result.stdout or "").strip()
    return value or None


async def _is_active(unit: str) -> str:
    try:
        result = await run_systemctl("is-active", unit)
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("systemctl is-active недоступен: %s", type(exc).__name__)
        raise _failure("is-active") from None
    # `is-active` возвращает 3 для inactive — это ответ, а не сбой вызова.
    return (result.stdout or "").strip() or "unknown"


async def restart(unit: str | None = None) -> dict[str, Any]:
    """Перезапускает unit и возвращает новое время старта. Второй параллельный вызов — `state_conflict`."""
    target = unit or unit_name()
    global _restarting
    if _restarting:
        raise SwarmError(ErrorCode.state_conflict, message="Перезапуск worker уже идёт.")
    _restarting = True
    try:
        previous = await _show(target, "ActiveEnterTimestamp")
        try:
            result = await run_systemctl("restart", target)
        except (OSError, subprocess.SubprocessError) as exc:
            log.error("systemctl restart недоступен: %s", type(exc).__name__)
            raise _failure("restart") from None
        if result.returncode != 0:
            raise _failure("restart", result)
        # systemd отвечает на restart раньше, чем unit реально стартует: ждём active,
        # иначе панель покажет старое время и владелец решит, что рестарта не было.
        active = await _is_active(target)
        waited = 0.0
        while active != "active" and waited < READY_TIMEOUT_S:
            await asyncio.sleep(READY_POLL_S)
            waited += READY_POLL_S
            active = await _is_active(target)
        current = await _show(target, "ActiveEnterTimestamp")
    finally:
        _restarting = False
    return {
        "unit": target,
        "restarted": True,
        "active": active,
        "active_enter_timestamp": current,
        "previous_active_enter_timestamp": previous,
        "waited_seconds": round(waited, 1),
    }


def is_restarting() -> bool:
    """Идёт ли рестарт прямо сейчас (для панели и тестов)."""
    return _restarting


# --- типизированное управление службой для серверных операций harness (A3) ----------------------------------------------
# Это не shell из API: операция владельца превращается в одно из трёх действий над одним unit, а результат подтверждается
# НАБЛЮДАЕМЫМ состоянием службы. `unavailable` (нельзя спросить) — не то же самое, что `inactive` (служба остановлена).

CONTROL_ACTIONS = ("start", "stop", "restart")
OBSERVED_STATES = frozenset({"active", "inactive", "failed", "activating", "deactivating"})


class ControlTimeout(Exception):
    """Команда управления не вернула ответ вовремя: эффект неизвестен, решает только следующее наблюдение."""


class ControlRefused(Exception):
    """Менеджер служб отказал (ненулевой код): эффекта нет, причина — короткий код без вывода менеджера."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ServiceObservation:
    state: str  # active | inactive | failed | activating | deactivating | unavailable
    pid: int | None
    enter_ts: str | None  # ActiveEnterTimestamp службы (меняется при каждом новом старте)
    observed_at: datetime
    detail: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "pid": self.pid, "enter_ts": self.enter_ts,
                "observed_at": self.observed_at.isoformat(), "detail": self.detail}


class ServiceControl(Protocol):
    """Контроллер одной службы: наблюдение и одно из действий `CONTROL_ACTIONS`."""

    async def observe(self) -> ServiceObservation: ...
    async def apply(self, action: str) -> None: ...


def _now() -> datetime:
    return datetime.now(UTC)


class SystemdControl:
    """Контроллер поверх `systemctl` (без shell, в отдельном потоке). Unit задаётся при создании, не из запроса."""

    def __init__(self, unit: str) -> None:
        self.unit = unit

    @staticmethod
    def available() -> bool:
        return shutil.which("systemctl") is not None

    async def observe(self) -> ServiceObservation:
        try:
            result = await run_systemctl("show", self.unit, "--property=ActiveState,MainPID,ActiveEnterTimestamp")
        except (OSError, subprocess.SubprocessError) as exc:
            return ServiceObservation("unavailable", None, None, _now(), type(exc).__name__)
        if result.returncode != 0:
            return ServiceObservation("unavailable", None, None, _now(), f"show_exit_{result.returncode}")
        fields = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
        state = fields.get("ActiveState", "")
        if state not in OBSERVED_STATES:
            return ServiceObservation("unavailable", None, None, _now(), "unknown_state")
        pid = int(fields["MainPID"]) if fields.get("MainPID", "0").isdigit() and int(fields["MainPID"]) > 0 else None
        return ServiceObservation(state, pid, fields.get("ActiveEnterTimestamp") or None, _now())

    async def apply(self, action: str) -> None:
        if action not in CONTROL_ACTIONS:
            raise ValueError("action")
        if is_restarting():  # кнопка владельца уже перезапускает службу: вторая гонка за тот же unit не нужна
            raise ControlRefused("restart_in_progress")
        try:
            result = await run_systemctl(action, self.unit)
        except subprocess.TimeoutExpired:
            raise ControlTimeout from None
        except (OSError, subprocess.SubprocessError):
            raise ControlRefused("control_unavailable") from None
        if result.returncode != 0:
            log.error("systemctl %s: код %s", action, result.returncode)
            raise ControlRefused(f"control_exit_{result.returncode}")


def goal_reached(action: str, before: ServiceObservation | None, now: ServiceObservation) -> bool:
    """Подтверждает действие только наблюдение: restart доказан сменой старта (pid/ActiveEnterTimestamp), а не словом менеджера."""
    if action == "stop":
        return now.state == "inactive"
    if now.state != "active":
        return False
    if action == "start":
        return True
    return before is None or (now.enter_ts, now.pid) != (before.enter_ts, before.pid)
