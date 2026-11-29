#!/usr/bin/env python3
"""service_check — проверка живости ВСЕХ сервисов проекта (надзор за инфраструктурой).

Зачем: roy-watch/overseer следят за агентами, но не за сервисами. Живой пример 2026-10-17:
мост keyscan висел 5 часов, таймер был заблокирован — никто не заметил. Этот модуль
проверяет: systemd-юниты, HTTP-health мостов, БД, таймеры (включая старение последнего
запуска), упавшие юниты (`systemctl --failed`), свежесть критичных файлов.

Механика без LLM (ПД-1). Выход — ведомость в едином формате + алерты через почтальона.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Что проверяем. health — путь; ожидаемые коды — 200 (или 404, если у сервиса нет /health,
# но порт отвечает: это признак жизни, а не смерти).
SERVICES: tuple[dict[str, Any], ...] = (
    {"name": "swarmdeck", "unit": "swarmdeck.service", "kind": "core"},
    {"name": "dashscope2api", "port": 12044, "health": "/health", "kind": "bridge"},
    {"name": "dashscope2api-uncensored", "port": 12045, "health": "/healthz", "kind": "bridge"},
    {"name": "classifier2api", "port": 12043, "health": "/health", "kind": "bridge"},
    {"name": "workbuddy2api", "port": 12040, "health": "/health", "kind": "bridge"},
    {"name": "workbuddy-cn", "port": 12046, "health": "/health", "kind": "bridge"},
    {"name": "retryproxy", "port": 12007, "health": "/health", "kind": "bridge"},
    {"name": "cliproxyapi", "port": 12006, "health": "/", "kind": "bridge"},
)

# Таймеры, которые обязаны идти (иначе сканер/сбор/бэкапы молча стоят).
# Второй элемент — ожидаемый интервал в секундах; None — интервал неизвестен,
# проверяется только наличие и активность. Если последний запуск старше
# 2× интервала, таймер «есть», но фактически не работает (юнит падает,
# заблокирован, или внутренний минимальный интервал больше периода таймера —
# так collect-sources при таймере 2 ч и минимуме 3 ч работал раз в 4 ч).
TIMERS: tuple[tuple[str, float | None], ...] = (
    ("roy-watch.timer", None),
    ("overseer.timer", None),
    ("keyscan.timer", None),
    ("keyscan-tg.timer", None),
    ("swarmdeck-backup-hourly.timer", None),
    ("swarmdeck-backup.timer", None),
    # Парсеры и сбор источников (deploy/host/*.timer и deploy/collect-sources.timer)
    ("researcher-collect.timer", 2 * 3600.0),
    ("researcher-discover.timer", 4 * 3600.0),
    ("researcher-mail.timer", 3600.0),
    ("collect-sources.timer", 2 * 3600.0),
    ("discover-ai.timer", 4 * 3600.0),
)

# Свод находок парсеров: его пересобирает merge после каждого сбора. Путь — как
# у читателя (SWARMDECK_ALL_FINDS), иначе проверяем не тот файл, что видит панель.
PARSERS_ALL_FINDS = "/var/lib/swarmdeck/parsers/all-finds.jsonl"
PARSERS_STALE = 4 * 3600.0  # два периода самого редкого сбора (discover — 4 ч)

# Файлы, которые обязаны обновляться (свежесть = признак жизни)
FRESH_FILES: tuple[tuple[str, float], ...] = (
    ("/srv/work/overseer/status.md", 1800.0),        # 30 мин
    ("/opt/keyscan/findings.jsonl", 86400.0),        # сутки (может не быть находок)
    # Отметки успешного прохода сканера на AWS (ExecStartPost → rsync).
    # Ровно этот случай 09.11.2026: scan3.py отдали root:root 0640, служба под
    # keyscan перестала читать файл, проходы падали 5,5 ч — и никто не заметил,
    # потому что findings.jsonl «свежий» ещё сутки. Отметка пишется только при
    # успешном проходе, поэтому её возраст и есть настоящее «сканер жив».
    ("/srv/keyscan-incoming/pass-ok.keyscan.stamp", 2700.0),      # 45 мин при проходе раз в 10
    ("/srv/keyscan-incoming/pass-ok.gha.stamp", 7200.0),          # 2 ч при запуске раз в 15 мин
    ("/srv/keyscan-incoming/pass-ok.proxyscan.stamp", 5 * 3600.0),  # 5 ч при запуске раз в 2 ч
)


def _fresh_files() -> tuple[tuple[str, float], ...]:
    """Файлы для проверки свежести: к статичным добавлен свод парсеров из env."""
    summary = os.environ.get("SWARMDECK_ALL_FINDS", "").strip() or PARSERS_ALL_FINDS
    return FRESH_FILES + ((summary, PARSERS_STALE),)

# Счётчик подряд идущих сбоев (чтобы не алертить на один случайный таймаут)
STATE_FILE = "/var/lib/swarmdeck/service_check.json"
ALERT_FILE = "/srv/work/overseer/service-alerts.jsonl"
FAIL_THRESHOLD = 2


@dataclass
class ServiceResult:
    name: str
    ok: bool
    detail: str
    kind: str = ""


@dataclass
class Report:
    period: str
    checked: int
    failures: list[ServiceResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_markdown(self) -> str:
        lines = [
            "ВЕДОМОСТЬ СЕРВИСОВ",
            f"ПЕРИОД: {self.period}",
            f"ЧТО ПРОВЕРЕНО: {self.checked} сервисов/таймеров/файлов",
        ]
        if self.failures:
            lines.append("НАХОДКИ:")
            for f in self.failures:
                lines.append(f"— {f.name}: {f.detail}")
        else:
            lines.append("НАХОДКИ: сбоев нет")
        lines.append("ДЕЙСТВИЯ: " + ("алерт владельцу через почтальона" if self.failures else "нет"))
        lines.append("ПРЕДЛОЖЕНИЯ ВЛАДЕЛЬЦУ:")
        lines.extend(f"— {w}" for w in self.warnings) if self.warnings else lines.append("— нет")
        return "\n".join(lines)


def _systemctl_active(unit: str) -> tuple[bool, str]:
    try:
        out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=10)
        state = out.stdout.strip()
        return state == "active", state or out.stderr.strip()[:60]
    except Exception as e:
        return False, str(e)[:60]


def _http_alive(port: int, path: str) -> tuple[bool, str]:
    url = f"http://127.0.0.1:{port}{path}"
    t0 = time.time()
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            ms = int((time.time() - t0) * 1000)
            return r.status < 500, f"{r.status} {ms}ms"
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        # 4xx = сервис жив, просто нет такого пути
        return e.code < 500, f"{e.code} {ms}ms"
    except Exception as e:
        return False, str(e)[:60]


_TIMER_FMT = "%a %Y-%m-%d %H:%M:%S %Z"
_UNIT_SUFFIXES = (".service", ".timer", ".socket", ".mount", ".path", ".target", ".scope", ".slice")


def _systemctl_show(unit: str, props: tuple[str, ...]) -> dict[str, str]:
    """Свойства юнита одной командой `systemctl show`.

    Вывод разбирается по строкам `Имя=Значение`: порядок свойств systemd волен
    менять (он алфавитный), а `--value` печатает голые строки, где пустое
    значение не отличить от отсутствующего. Время просим в UTC и C-локали:
    иначе день недели и часовой пояс зависят от локали хоста и разбор ломается.
    """
    env = {**os.environ, "TZ": "UTC", "LC_ALL": "C", "LANG": "C"}
    out = subprocess.run(
        ["systemctl", "show", unit, *[f"--property={prop}" for prop in props]],
        capture_output=True, text=True, timeout=10, env=env,
    )
    values: dict[str, str] = {}
    for line in out.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


def _parse_timestamp(value: str) -> float | None:
    """`Thu 2026-11-05 12:56:40 UTC` → epoch. Пусто, `n/a` и мусор → None."""
    value = (value or "").strip()
    if not value or value in {"n/a", "-", "(null)"}:
        return None
    try:
        return datetime.strptime(value, _TIMER_FMT).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _timer_state(timer: str, interval: float | None = None) -> tuple[bool, str]:
    """Живость таймера: есть юнит, он активен и последний запуск не затух.

    Раньше проверка искала имя таймера в выводе `systemctl list-timers` — этого
    мало: таймер, чей юнит падает, остаётся в списке «запланирован», а
    `list-timers` ничего не знает о возрасте последнего запуска. Здесь берём
    свойства LAST/NEXT и сравниваем возраст LAST с `2 × interval` (интервал —
    ожидаемый период таймера из TIMERS). Так ловится и «каждый второй прогон
    пропущен»: внутренний минимум больше периода → возраст упирается в 2×.
    """
    try:
        props = _systemctl_show(
            timer, ("LoadState", "ActiveState", "LastTriggerUSec", "NextElapseUSecRealtime")
        )
    except Exception as e:  # noqa: BLE001 — недоступность systemctl не должна ронять ведомость
        return False, str(e)[:60]
    if not props:
        return False, "systemctl show не вернул свойств"
    if props.get("LoadState", "not-found") in {"", "not-found"}:
        return False, "таймер не найден"
    state = props.get("ActiveState") or "unknown"
    if state != "active":
        return False, f"не активен: {state}"
    last = _parse_timestamp(props.get("LastTriggerUSec", ""))
    if last is None:
        return False, "ещё не запускался (LastTriggerUSec пуст)"
    now = time.time()
    age = max(0.0, now - last)
    tail = f"последний запуск {int(age)}s назад"
    nxt = _parse_timestamp(props.get("NextElapseUSecRealtime", ""))
    if nxt is not None:
        tail += f", следующий через {int(max(0.0, nxt - now))}s"
    if interval and age > 2 * interval:
        return False, f"{tail}; больше 2× интервала ({int(interval)}s)"
    return True, tail


def failed_units() -> list[tuple[str, str]]:
    """Упавшие юниты: `systemctl --failed --no-legend` → [(юнит, состояние)].

    Чтение статуса root не требует. Пустой вывод — падений нет.
    """
    out = subprocess.run(
        ["systemctl", "--failed", "--no-legend", "--plain"],
        capture_output=True, text=True, timeout=10,
    )
    units: list[tuple[str, str]] = []
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2 or not parts[0].endswith(_UNIT_SUFFIXES):
            continue
        units.append((parts[0], " ".join(parts[1:4]) or "failed"))
    return units


def _file_fresh(path: str, max_age: float) -> tuple[bool, str]:
    p = Path(path)
    if not p.exists():
        return False, "файла нет"
    age = time.time() - p.stat().st_mtime
    return age <= max_age, f"возраст {int(age)}s"


def check_all() -> Report:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report = Report(period=now, checked=0)
    for svc in SERVICES:
        name = svc["name"]
        if svc.get("unit"):
            ok, detail = _systemctl_active(svc["unit"])
            report.checked += 1
            if not ok:
                report.failures.append(ServiceResult(name, False, f"юнит {svc['unit']}: {detail}", svc.get("kind", "")))
        if svc.get("port"):
            ok, detail = _http_alive(svc["port"], svc.get("health", "/health"))
            report.checked += 1
            if not ok:
                report.failures.append(ServiceResult(name, False, f"порт {svc['port']}: {detail}", svc.get("kind", "")))
    for timer, interval in TIMERS:
        ok, detail = _timer_state(timer, interval)
        report.checked += 1
        if not ok:
            # Набор юнитов различается по хостам (upcloud/aws/dev): на одном
            # живёт researcher-collect, на другом collect-sources. Отсутствие
            # таймера здесь — «не развёрнут», а не поломка; иначе ведомость
            # каждый день краснеет от юнитов, которых на хосте не должно быть.
            if detail == "таймер не найден":
                report.warnings.append(f"{timer}: не развёрнут на этом хосте")
                continue
            report.failures.append(ServiceResult(timer, False, detail, "timer"))
    try:
        failed = failed_units()
    except Exception as e:  # noqa: BLE001 — systemctl может отсутствовать/быть недоступен
        failed = []
        report.warnings.append(f"systemctl --failed недоступен: {str(e)[:60]}")
    for unit, state in failed:
        report.checked += 1
        # Юнит падает — это уже находка, но порог FAIL_THRESHOLD не даёт
        # алертить на один случайный рестарт.
        report.failures.append(ServiceResult(unit, False, f"systemctl --failed: {state}", "failed"))
    for path, max_age in _fresh_files():
        ok, detail = _file_fresh(path, max_age)
        report.checked += 1
        if not ok:
            report.failures.append(ServiceResult(path, False, detail, "file"))
    return report


def load_state() -> dict[str, int]:
    try:
        return json.loads(Path(STATE_FILE).read_text())
    except Exception:
        return {}


def save_state(state: dict[str, int]) -> None:
    p = Path(STATE_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False))


def stable_failures(report: Report, previous: dict[str, int]) -> tuple[list[ServiceResult], dict[str, int]]:
    """Алерт только после FAIL_THRESHOLD подряд (одиночный таймаут — не повод будить)."""
    counts = dict(previous)
    current = {f.name for f in report.failures}
    for name in list(counts):
        if name not in current:
            counts.pop(name, None)
    for f in report.failures:
        counts[f.name] = counts.get(f.name, 0) + 1
    stable = [f for f in report.failures if counts.get(f.name, 0) >= FAIL_THRESHOLD]
    return stable, counts


def main() -> None:
    report = check_all()
    prev = load_state()
    stable, counts = stable_failures(report, prev)
    save_state(counts)
    print(report.as_markdown())
    if stable:
        print("\nСТАБИЛЬНЫЕ СБОИ (алертить):")
        for f in stable:
            print(f"— {f.name}: {f.detail}")
        # Файл — audit trail рядом с ведомостью: его кладут рядом с журналом
        # overseer. Доставка в Telegram идёт другим путём (swarm_alerts:
        # _check_parsers_health и _check_failed_units), этот файл сам не рассылается.
        alert_path = os.environ.get("SWARMDECK_SERVICE_ALERTS", "").strip() or ALERT_FILE
        Path(alert_path).parent.mkdir(parents=True, exist_ok=True)
        with open(alert_path, "a", encoding="utf-8") as fh:
            for f in stable:
                fh.write(json.dumps({
                    "ts": report.period, "source": "service_check", "severity": "crit",
                    "kind": "service_down", "subject": f.name, "body": f.detail,
                }, ensure_ascii=False) + "\n")
        print(f"алерты записаны в {alert_path}")


if __name__ == "__main__":
    main()
