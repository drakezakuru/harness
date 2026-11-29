"""Реапер осиротевших scope мастер-роя (L8-REAPER).

Агент запускается в transient scope systemd (`roy-<agent_name>.scope`, см.
`roy_worker.build_launch_argv`). Остановка группы процессов не гарантирует снятие
cgroup: дети, ушедшие в свою сессию, переживают killpg, и scope продолжает держать
память часами. Задача завершилась — её scope должен быть снят:

- воркер сам останавливает cgroup после done/failed/cancelled (`Worker._stop_scope`);
- периодический проход `reap_orphan_scopes` добирает осиротевшие scope после падений
  и рестартов воркера, пока задача не удалена ретеншном.

Границы: снимаются только unit, выведенные из манифеста собственного каталога агента
(`dirprefix`), только для задач вне `worker.active` и только при доказательстве
терминальности — маркер завершения в каталоге или мастер не показывает задачу в
активных lease узла. Живые задачи и чужие scope не трогаются; при недоступном мастере
и без маркера проход молчит. Каждое действие — запись в append-only журнал
`scope-reaper.jsonl` (права 600).

Модуль не зависит от ORM и миграций: как и воркер, он живёт на узле и говорит с
мастером только через переданные данные.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("swarmdeck.roy_scope_reaper")

SCOPE_PREFIX = "roy-"
SCOPE_SUFFIX = ".scope"
_UNIT_STEM_MAX = 120
MANIFEST_NAME = ".roy-job.json"
FINISH_MARKER = ".roy-finished"
JOURNAL_NAME = "scope-reaper.jsonl"
DEFAULT_TIMEOUT_SEC = 30.0
_ACTIVE_STATES = ("active", "activating", "deactivating", "reloading")
_REAP_STATES = ",".join((*_ACTIVE_STATES, "failed", "maintenance", "refreshing"))
_GONE_OUTCOMES = ("stopped", "already_gone")

_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}")
_UNIT_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def scope_unit(agent_name: str) -> str:
    """Имя unit ровно как в `build_launch_argv`: stem обрезается до 120, суффикс добавляет systemd."""
    return (SCOPE_PREFIX + agent_name)[:_UNIT_STEM_MAX] + SCOPE_SUFFIX


def read_manifest(directory: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(directory) / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("job_id") else None


class ScopeController:
    """`systemctl` без shell; остановка подтверждается наблюдением, а не словом менеджера."""

    def __init__(
        self,
        *,
        user: bool = False,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    ) -> None:
        self.user = user
        self._run = run
        self.timeout_sec = timeout_sec

    def _call(self, *args: str) -> subprocess.CompletedProcess | None:
        argv = ["systemctl"]
        if self.user:
            argv.append("--user")
        argv.extend(args)
        try:
            return self._run(
                argv, capture_output=True, text=True, timeout=self.timeout_sec, check=False
            )
        except (OSError, subprocess.SubprocessError):
            return None

    def active_scopes(self) -> frozenset[str] | None:
        """`roy-*.scope` без подтверждённой остановки; None — список недоступен."""
        result = self._call(
            "list-units", "--type=scope", f"--state={_REAP_STATES}",
            "--full", "--no-legend", "--plain", "--no-pager",
        )
        if result is None or result.returncode != 0:
            return None
        units: set[str] = set()
        for line in (result.stdout or "").splitlines():
            fields = line.split()
            if fields and fields[0].startswith(SCOPE_PREFIX) and fields[0].endswith(SCOPE_SUFFIX):
                units.add(fields[0])
        return frozenset(units)

    def stop(self, unit: str) -> str:
        """stopped | already_gone | still_active | unavailable | unconfirmed.

        `already_gone` — unit уже не активен (в т.ч. не загружен): цель достигнута без
        нашего действия. `still_active`/`unconfirmed` — честный неуспех, не «остановлено».
        """
        if (
            not unit.startswith(SCOPE_PREFIX)
            or not unit.endswith(SCOPE_SUFFIX)
            or not _UNIT_STEM.fullmatch(unit[len(SCOPE_PREFIX):-len(SCOPE_SUFFIX)])
        ):
            raise ValueError("допустимы только unit roy-<agent_name>.scope")
        result = self._call("stop", unit)
        if result is None:
            return "unavailable"
        observed = self._call("is-active", unit)
        state = (observed.stdout or "").strip() if observed is not None else ""
        if state in _ACTIVE_STATES:
            return "still_active"
        # Не считать failed (включая stop timeout) или неизвестное состояние снятием cgroup.
        if state != "inactive" or observed.returncode not in (3, 4):
            return "unconfirmed"
        return "stopped" if result.returncode == 0 else "already_gone"


class ScopeJournal:
    """Append-only JSONL журнал снятий scope: одна строка на действие, права 600."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def write(self, entry: Mapping[str, Any]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(dict(entry), ensure_ascii=False) + "\n")
        except OSError:
            log.warning("не удалось записать журнал реапера %s", self.path)


def reap_orphan_scopes(
    *,
    work_root: str,
    dirprefix: str,
    base_dir: str,
    active_job_ids: Collection[str],
    controller: ScopeController,
    journal: ScopeJournal,
    master_active: Collection[str] | None,
    manifest_reader: Callable[[Path], Mapping[str, Any] | None] = read_manifest,
    now: float | None = None,
) -> dict[str, list[str]]:
    """Снять scope завершённых задач, пережившие остановку группы процессов.

    `master_active` — job_id активных lease этого узла по данным мастера; None —
    мастер недоступен, и тогда единственное доказательство терминальности — маркер
    завершения. Возвращает отчёт по каталогам: reaped / failed / skipped.
    """
    report: dict[str, list[str]] = {"reaped": [], "failed": [], "skipped": []}
    units = controller.active_scopes()
    if units is None:
        return report
    root = Path(work_root)
    prefix = Path(dirprefix).name
    base_name = Path(base_dir).name
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return report
    active = set(active_job_ids)
    leases = None if master_active is None else set(master_active)
    stamp = datetime.fromtimestamp(time.time() if now is None else now, tz=UTC).isoformat()
    for directory in entries:
        if not directory.is_dir() or directory.is_symlink():
            continue
        if not directory.name.startswith(prefix) or directory.name == base_name:
            continue
        manifest = manifest_reader(directory)
        if manifest is None or not manifest.get("cgroup"):
            continue
        job_id = str(manifest.get("job_id") or "")
        agent_name = str(manifest.get("agent_name") or "")
        if (
            not _JOB_ID.fullmatch(job_id)
            or not _AGENT_NAME.fullmatch(agent_name)
            or directory.name != prefix + agent_name
        ):
            report["skipped"].append(directory.name)
            continue
        if job_id in active or (leases is not None and job_id in leases):
            continue
        unit = scope_unit(agent_name)
        if unit not in units:
            continue
        if (directory / FINISH_MARKER).exists():
            reason = "finish_marker"
        elif leases is not None:
            reason = "master_confirmed"
        else:
            continue
        outcome = controller.stop(unit)
        journal.write(
            {
                "at": stamp,
                "kind": "scope_reaped",
                "job_id": job_id,
                "agent_name": agent_name,
                "unit": unit,
                "reason": reason,
                "outcome": outcome,
            }
        )
        if outcome in _GONE_OUTCOMES:
            report["reaped"].append(directory.name)
        else:
            report["failed"].append(directory.name)
    return report
