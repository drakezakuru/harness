#!/usr/bin/env python3
"""HARNESS-рой: точка входа контроллера с обязательным backlog-гейтом.

До любого dispatch backlog проходит ``swarmdeck.services.swarm_autopilot.gate_backlog``.
Невалидный бэклог → exit 2, причина с полем, state.json не читается и не пишется.
Это закрывает инцидент 26.11, когда синтетический пакет ``T`` привёл к 115 пустым dispatch.

Использование::

    python deploy/harness-autopilot/backlog_gate.py                 # lint + план (ничего не пишет)
    python deploy/harness-autopilot/backlog_gate.py --commit        # нормализация с .bak
    python deploy/harness-autopilot/backlog_gate.py --dispatch      # записать выбранные id в ledger

Фактический вызов модели выполняют существующие ``harness_runner.py``-юниты: контроллер
только проверяет контракт, выбирает готовые пакеты и пишет ledger после успешного гейта.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from swarmdeck.services import swarm_autopilot as autopilot  # noqa: E402
from swarmdeck.services import swarm_backlog_lint as lint  # noqa: E402

BASE = Path(os.environ.get("HARNESS_AUTOPILOT_BASE", "/srv/harness-autopilot"))
BACKLOG = BASE / "backlog.json"
STATE = BASE / "state.json"
LEDGER = BASE / "dispatch-ledger.jsonl"


def log(line: str) -> None:
    (BASE / "logs").mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    with (BASE / "logs" / "autopilot-gate.log").open("a", encoding="utf-8") as stream:
        stream.write(f"{stamp} {line}\n")


def dispatch(gate: autopilot.GateResult, state: autopilot.State, *, max_parallel: int) -> list[str]:
    """Записать реально выбранные id в ledger; только после успешного гейта."""
    ready = list(autopilot.plan(gate.packages, state, max_parallel=max_parallel))
    if not ready:
        return []
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    if LEDGER.exists():
        lint.backup_backlog(LEDGER)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    with LEDGER.open("a", encoding="utf-8") as stream:
        for package_id in ready:
            stream.write(json.dumps({"at": stamp, "id": package_id, "schema_version": lint.SCHEMA_VERSION},
                                    ensure_ascii=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return ready


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harness-autopilot", description="HARNESS-рой с backlog-гейтом")
    parser.add_argument("--backlog", default=str(BACKLOG))
    parser.add_argument("--state", default=str(STATE))
    parser.add_argument("--commit", action="store_true", help="нормализовать с .bak")
    parser.add_argument("--dispatch", action="store_true", help="записать выбранные id в ledger")
    parser.add_argument("--max-parallel", type=int, default=1)
    args = parser.parse_args(argv)

    gate = autopilot.gate_backlog(args.backlog, args.state, commit=args.commit)
    if not gate.ok:
        log(f"GATE FAIL {gate.reason}; state не тронут")
        print(json.dumps({"verdict": "FAIL", "exit": 2, **gate.as_dict()}, ensure_ascii=False, indent=2))
        return 2
    log(f"GATE PASS warnings={gate.warnings} packages={len(gate.packages)} backup={gate.backup_path}")
    state = autopilot.State.read(args.state)
    payload = {"verdict": "PASS", "exit": 0, **gate.as_dict()}
    if args.dispatch:
        payload["dispatched"] = dispatch(gate, state, max_parallel=args.max_parallel)
    else:
        payload["ready"] = list(autopilot.plan(gate.packages, state, max_parallel=args.max_parallel))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
