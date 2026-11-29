"""Единый пульс (heartbeat) роя: кто жив, чем занят, кто протух (сквозная фича «Единый пульс»).

Участники: сервисы backend (рабочий цикл, планировщик и его jobs), бот, мосты, roy-агенты
(bash/opencode), сторожа. Писатели — хелпер `beat()` внутри процесса и CLI
(`python3 -m swarmdeck.services.heartbeat beat …`) для bash-лаунчеров; читатели — `read_all()`
и CLI `read` (JSONL) / `stale` (имена протухших) — их вывод разбирает roy-watch. В горячих
циклах писатели зовут `try_beat()`: наблюдение не должно ломать наблюдаемое.

Хранение — каталог с per-name JSON-файлами (`<имя>.json`), а не таблица БД и не общий JSONL:

- пульс — это ПОСЛЕДНЕЕ состояние участника, а не история: файл фиксированного размера,
  перезапись атомарна (tmp + os.replace), блокировки между процессами не нужны, ротация не нужна;
- часть писателей и читатель (roy-watch) — bash-процессы без доступа к БД: выдавать им DSN
  ради пульса расширяло бы круг секретов, а пульс обязан работать и тогда, когда БД лежит;
- общий append-only JSONL рос бы без ротации, а его ротация при конкурентных писателях — гонка.

Соседние файловые артефакты того же стиля — журнал Рамзеса (`ramzes/log.jsonl`) и реестр служб
(`services_file`, JSON). Каталог по умолчанию: `SWARMDECK_HEARTBEAT_DIR`, иначе
`SWARMDECK_ARTIFACT_DIR/heartbeat`; без обеих переменных — явная ошибка (пульс молча писать
«не туда» хуже, чем не писать).

Модуль — только stdlib: CLI запускается системным python3 из копий агентов без venv
(`PYTHONPATH=<репо>/backend python3 -m swarmdeck.services.heartbeat …`); пакетные `__init__`
на пути лёгкие, сторонних зависимостей не подтягивают.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("swarmdeck.heartbeat")

SCHEMA_VERSION = 1
STATUSES = ("alive", "busy", "stuck")
DEFAULT_MAX_AGE_S = 300.0
MAX_NOTE = 200
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")

__all__ = [
    "DEFAULT_MAX_AGE_S",
    "STATUSES",
    "HeartbeatError",
    "Pulse",
    "beat",
    "default_dir",
    "main",
    "read_all",
    "try_beat",
]


class HeartbeatError(Exception):
    """Ошибка формата или настройки пульса; сообщение называет проблему, но не значение."""


@dataclass(frozen=True)
class Pulse:
    """Один пульс: кто, когда, статус, метка работы. `read_all` добавляет возраст, протухание и ошибку чтения."""

    name: str
    ts: datetime | None
    status: str
    note: str
    pid: int | None
    age_s: float | None = None
    stale: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ts": self.ts.isoformat() if self.ts is not None else None,
            "status": self.status,
            "note": self.note,
            "pid": self.pid,
            "age_s": self.age_s,
            "stale": self.stale,
            "error": self.error,
        }


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise HeartbeatError("имя пульса — латиница/цифры, _ и -, 1–64 символа, начинается с буквы или цифры")
    return name


def _check_status(status: str) -> str:
    if status not in STATUSES:
        raise HeartbeatError("статус пульса — один из: alive, busy, stuck")
    return status


def _check_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise HeartbeatError("время пульса должно быть с часовым поясом (UTC)")
    return now


def _clean_note(note: str | None) -> str:
    """Метка работы: только печатаемые символы (без переводов строк), не длиннее MAX_NOTE."""
    if not note:
        return ""
    cleaned = "".join(ch for ch in str(note) if ch.isprintable())
    return cleaned[:MAX_NOTE]


def default_dir(env: Mapping[str, str] | None = None) -> Path:
    """Каталог пульсов: `SWARMDECK_HEARTBEAT_DIR`, иначе `<SWARMDECK_ARTIFACT_DIR>/heartbeat`. Без обеих — ошибка."""
    env = os.environ if env is None else env
    explicit = env.get("SWARMDECK_HEARTBEAT_DIR", "").strip()
    if explicit:
        return Path(explicit)
    artifacts = env.get("SWARMDECK_ARTIFACT_DIR", "").strip()
    if artifacts:
        return Path(artifacts) / "heartbeat"
    raise HeartbeatError("каталог пульсов не задан: нужна SWARMDECK_HEARTBEAT_DIR (или SWARMDECK_ARTIFACT_DIR)")


def beat(
    name: str,
    status: str = "alive",
    note: str = "",
    *,
    directory: Path | None = None,
    pid: int | None = None,
    now: datetime | None = None,
) -> Pulse:
    """Записать пульс участника (атомарно: tmp + os.replace). Общий хелпер для сервисов backend, бота и мостов.

    `name` — кто (роль/сервис: `worker`, `scheduler`, `bot`, `roy-h`, `bridge-dashscope`): латиница/цифры,
    `_` и `-`, 1–64 символа (без двоеточий и слешей — имя же является именем файла). `status` — alive/busy/stuck.
    `note` — метка текущей работы (чистится до 200 печатаемых символов). `pid` по умолчанию — текущий процесс.
    Пульс дешёвый и не должен ронять писателя: каталог создаётся при первом beat.
    """
    _check_name(name)
    _check_status(status)
    now = _check_now(now) if now is not None else datetime.now(UTC)
    pid = os.getpid() if pid is None else pid
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        raise HeartbeatError("pid пульса — положительное целое")
    directory = default_dir() if directory is None else directory
    pulse = Pulse(name=name, ts=now, status=status, note=_clean_note(note), pid=pid)
    row = {
        "v": SCHEMA_VERSION,
        "name": pulse.name,
        "ts": pulse.ts.isoformat() if pulse.ts is not None else None,
        "status": pulse.status,
        "note": pulse.note,
        "pid": pulse.pid,
    }
    directory.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp_name, directory / f"{name}.json")
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return pulse


def try_beat(name: str, status: str = "alive", note: str = "", **kwargs: Any) -> Pulse | None:
    """`beat`, который никогда не роняет писателя: сбой пульса (нет каталога, диск, формат) — только запись в журнал.

    Точка подключения в горячих циклах (worker, планировщик, бот, loop агента) — именно эта обёртка:
    наблюдение не должно ломать наблюдаемое.
    """
    try:
        return beat(name, status, note, **kwargs)
    except Exception as exc:  # noqa: BLE001 — пульс дешевле писателя: сбой фиксируем и идём дальше
        log.warning("пульс не записан (%s)", type(exc).__name__)
        return None


def _read_one(path: Path, now: datetime, max_age_s: float) -> Pulse:
    """Один файл → Pulse. Нечитаемый/битый файл не роняет читателя: пульс возвращается протухшим с `error`."""

    def corrupt(reason: str) -> Pulse:
        try:
            ts: datetime | None = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        except OSError:
            ts = None
        age = (now - ts).total_seconds() if ts is not None else None
        return Pulse(name=path.stem, ts=ts, status="unknown", note="", pid=None, age_s=age, stale=True, error=reason)

    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return corrupt("corrupt_json")
    if not isinstance(row, dict):
        return corrupt("corrupt_json")
    name = row.get("name")
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        return corrupt("bad_name")
    raw_ts = row.get("ts")
    try:
        ts = datetime.fromisoformat(raw_ts) if isinstance(raw_ts, str) else None
    except ValueError:
        ts = None
    if ts is None or ts.tzinfo is None or ts.tzinfo.utcoffset(ts) is None:
        return corrupt("bad_ts")
    status = row.get("status")
    if status not in STATUSES:
        return corrupt("bad_status")
    pid = row.get("pid")
    if pid is not None and (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
        pid = None
    age = (now - ts).total_seconds()
    return Pulse(
        name=name, ts=ts, status=status, note=_clean_note(row.get("note") if isinstance(row.get("note"), str) else ""),
        pid=pid, age_s=age, stale=age > max_age_s,
    )


def read_all(
    max_age_s: float = DEFAULT_MAX_AGE_S,
    *,
    directory: Path | None = None,
    now: datetime | None = None,
) -> list[Pulse]:
    """Все пульсы каталога, по имени; у каждого — `stale` (пульс протух: тише `max_age_s` секунд или файл битый).

    Читатель roy-watch: протухший пульс roy-агента = «завис/умер»; протухший пульс сервиса/сторожа =
    повод для перезапуска и эскалации. Отсутствующий каталог — пустой список (рой ещё ни разу не стучал).
    """
    if not isinstance(max_age_s, (int, float)) or isinstance(max_age_s, bool) or max_age_s <= 0:
        raise HeartbeatError("max_age_s — положительное число секунд")
    now = _check_now(now) if now is not None else datetime.now(UTC)
    directory = default_dir() if directory is None else directory
    if not directory.is_dir():
        return []
    pulses = [_read_one(path, now, float(max_age_s)) for path in sorted(directory.glob("*.json")) if path.is_file()]
    return sorted(pulses, key=lambda pulse: pulse.name)


def main(argv: list[str] | None = None) -> int:
    """CLI для bash-стороны роя: `beat NAME [STATUS] [NOTE] [--pid N]` и `read [--max-age SEC]` (JSONL в stdout)."""
    parser = argparse.ArgumentParser(prog="swarmdeck.services.heartbeat", description="Единый пульс роя")
    sub = parser.add_subparsers(dest="cmd", required=True)
    beat_cmd = sub.add_parser("beat", help="записать пульс")
    beat_cmd.add_argument("name")
    beat_cmd.add_argument("status", nargs="?", default="alive", choices=STATUSES)
    beat_cmd.add_argument("note", nargs="?", default="")
    beat_cmd.add_argument("--pid", type=int, default=None, help="pid наблюдаемого процесса (по умолчанию — pid писателя)")
    read_cmd = sub.add_parser("read", help="прочитать все пульсы (JSONL)")
    read_cmd.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S, help="порог протухания, секунд")
    stale_cmd = sub.add_parser("stale", help="только имена протухших участников, по одному в строке")
    stale_cmd.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S, help="порог протухания, секунд")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "beat":
            pulse = beat(args.name, args.status, args.note, pid=args.pid)
            print(json.dumps(pulse.to_dict(), ensure_ascii=False))
            return 0
        if args.cmd == "stale":
            for pulse in read_all(args.max_age):
                if pulse.stale:
                    print(pulse.name)
            return 0
        for pulse in read_all(args.max_age):
            print(json.dumps(pulse.to_dict(), ensure_ascii=False))
        return 0
    except HeartbeatError as exc:
        print(f"heartbeat: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
