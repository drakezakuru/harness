"""Прогресс роёв для панели: сколько задач в очереди сделано, в работе, в карантине.

Источник правды — файлы автопилота на сервере: `queue-*.txt`, `<state>/attempts.txt`,
`<state>/audit/<agent>.jsonl`, `REPORT.md` в папке агента. База не нужна: автопилот живёт
в файлах и переживает рестарты. Модуль ничего не пишет.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

QUEUES = (
    ("roy-next", "/etc/swarmdeck/autopilot/queue-roy-next.txt", "/srv/work/", "/var/lib/swarm-autopilot/roy-next"),
    ("codex", "/etc/swarmdeck/autopilot/queue-codex.txt", "/srv/work/", "/var/lib/swarm-autopilot/codex"),
)
# Сайтовый рой живёт на LON1: его статус забираем снимком по ssh, локально очереди нет.
REMOTE_SITE = {
    "name": "site",
    # снимок статуса сайта кладёт на CHI1 таймер swarmdeck-site-status (LON1 доступен только по ssh :443)
    "file": os.environ.get("SWARMDECK_SITE_STATUS_FILE", "/srv/swarmdeck/data/site-status.json"),
    "max_age_seconds": 900,
}

NAME = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class AgentProgress:
    agent: str
    state: str  # done / running / queued / quarantined / escalated
    report_bytes: int | None
    launched_at: str | None
    run_id: str | None
    attempts: int
    quarantined: int
    last_event: str | None
    log_bytes: int | None
    reason: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "state": self.state,
            "report_bytes": self.report_bytes,
            "launched_at": self.launched_at,
            "run_id": self.run_id,
            "attempts": self.attempts,
            "quarantined": self.quarantined,
            "last_event": self.last_event,
            "log_bytes": self.log_bytes,
            "reason": self.reason,
        }


def _prefix_from_queue(queue: Path) -> tuple[str, str]:
    """Папка агента и его имя из строки `agent|prompt` (папка = prefix + agent, кроме codex-*)."""
    return "/srv/work/", ""


def _agent_dir(base: str, agent: str) -> Path:
    """Фактическая папка агента: у очередей разный префикс (roy-, codex-, drake-)."""
    for candidate in (f"roy-{agent}", f"codex-{agent}", f"drake-{agent}", agent):
        path = Path(base) / candidate
        if path.is_dir():
            return path
    return Path(base) / f"roy-{agent}"


FRESH_LOG_SECONDS = 600


def _running_dirs(base: str, agents: list[str]) -> set[str]:
    """Каталоги, где работа идёт прямо сейчас.

    `/proc/<pid>/cwd` недоступен процессу сервиса под другим пользователем, поэтому признак —
    свежий `agent.log`: агент пишет лог на каждом шаге. Порог 10 минут совпадает с планировщиком.
    """
    found: set[str] = set()
    now = time.time()
    for agent in agents:
        directory = _agent_dir(base, agent)
        log = directory / "agent.log"
        try:
            if log.is_file() and now - log.stat().st_mtime <= FRESH_LOG_SECONDS:
                found.add(str(directory))
        except OSError:
            continue
    return found


def _audit_rows(state: str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    root = Path(state) / "audit"
    if not root.is_dir():
        return rows
    for path in root.glob("*.jsonl"):
        agent = path.stem
        counter: dict[str, int] = {}
        last: dict[str, Any] | None = None
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            counter[str(row.get("event"))] = counter.get(str(row.get("event")), 0) + 1
            last = row
        rows[agent] = {"counts": counter, "last": last}
    return rows


def _attempts(state: str) -> dict[str, int]:
    path = Path(state) / "attempts.txt"
    result: dict[str, int] = {}
    if not path.is_file():
        return result
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        name = line.strip()
        if name:
            result[name] = result.get(name, 0) + 1
    return result


def _stamp(directory: Path) -> dict[str, Any]:
    path = directory / ".roy-run.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _queue(path: str) -> list[tuple[str, str]]:
    file = Path(path)
    if not file.is_file():
        return []
    items: list[tuple[str, str]] = []
    for line in file.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip() or "|" not in line:
            continue
        name, prompt = line.split("|", 1)
        name = name.strip()
        if NAME.fullmatch(name):
            items.append((name, prompt.strip()))
    return items


def _age_hours(value: str | None) -> float | None:
    if not value:
        return None
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return round((datetime.now(UTC) - moment).total_seconds() / 3600.0, 2)


def swarm(name: str, queue_path: str, base: str, state: str, running: set[str], audit: dict[str, dict[str, Any]],
          attempts: dict[str, int]) -> dict[str, Any]:
    items: list[AgentProgress] = []
    for agent, _prompt in _queue(queue_path):
        directory = _agent_dir(base, agent)
        stamp = _stamp(directory)
        rows = audit.get(agent, {})
        counts = rows.get("counts", {})
        last = rows.get("last") or {}
        report = directory / "REPORT.md"
        log = directory / "agent.log"
        quarantined = int(counts.get("report_quarantined", 0))
        if str(directory) in running:
            state_name = "running"
            reason = None
        elif report.is_file() and counts.get("report_ok", 0) > 0:
            state_name = "done"
            reason = None
        elif counts.get("escalated", 0) > 0:
            state_name = "escalated"
            reason = "трижды отвергнут — нужен разбор"
        elif quarantined > 0:
            state_name = "quarantined"
            reason = str(last.get("reason") or "отчёт отвергнут")
        else:
            state_name = "queued"
            reason = None
        items.append(
            AgentProgress(
                agent=agent,
                state=state_name,
                report_bytes=report.stat().st_size if report.is_file() else None,
                launched_at=None if not stamp.get("launched_at") else str(stamp["launched_at"]),
                run_id=None if not stamp.get("run_id") else str(stamp["run_id"]),
                attempts=attempts.get(agent, 0),
                quarantined=quarantined,
                last_event=None if not last.get("at") else str(last["at"]),
                log_bytes=log.stat().st_size if log.is_file() else None,
                reason=reason,
            )
        )
    done = sum(1 for item in items if item.state == "done")
    total = len(items)
    return {
        "swarm": name,
        "total": total,
        "done": done,
        "running": sum(1 for item in items if item.state == "running"),
        "queued": sum(1 for item in items if item.state == "queued"),
        "quarantined": sum(1 for item in items if item.state == "quarantined"),
        "escalated": sum(1 for item in items if item.state == "escalated"),
        "percent": round(100.0 * done / total, 1) if total else 0.0,
        "agents": [item.as_dict() for item in items],
    }


def remote_swarm(spec: dict[str, Any]) -> dict[str, Any]:
    """Статус сайтового роя из снимка, который кладёт фоновая синхронизация.

    Прямой ssh из сервиса не работает: `swarmdeck` не имеет ключа, а сеть сервиса ограничена.
    Снимок пишется на CHI1 отдельным таймером; старый снимок показываем с пометкой «устарел».
    """
    path = Path(str(spec["file"]))
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        return {
            "swarm": str(spec["name"]), "total": 0, "done": 0, "running": 0, "queued": 0,
            "quarantined": 0, "escalated": 0, "percent": 0.0, "agents": [],
            "error": f"нет снимка статуса: {exc}",
        }
    age = time.time() - path.stat().st_mtime if path.is_file() else 0
    data["error"] = None
    data["stale"] = age > float(spec["max_age_seconds"])
    data["snapshot_age_s"] = int(age)
    return data


def collect(base: str = "/srv/work") -> dict[str, Any]:
    result = []
    for name, queue_path, prefix, state in QUEUES:
        base_dir = prefix or base
        agents = [agent for agent, _prompt in _queue(queue_path)]
        running = _running_dirs(base_dir, agents)
        result.append(swarm(name, queue_path, base_dir, state, running, _audit_rows(state), _attempts(state)))
    result.append(remote_swarm(REMOTE_SITE))
    total = sum(item["total"] for item in result)
    done = sum(item["done"] for item in result)
    return {
        "swarms": result,
        "total": total,
        "done": done,
        "percent": round(100.0 * done / total, 1) if total else 0.0,
        "running": sum(item["running"] for item in result),
        "quarantined": sum(item["quarantined"] for item in result),
        "escalated": sum(item["escalated"] for item in result),
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
