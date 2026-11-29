#!/usr/bin/env python3
"""GAME-рой (Kokoleka): получение бэклога из источника RS-GAME-MIRROR + гейт.

У game на Kokoleka исторически был только ``state.json`` — ``backlog.json`` отсутствовал.
Этот контроллер не выдумывает пакеты на месте: он считывает authoritative-источник,
проверяет его тем же контрактом v2 и пишет каноническую копию в свой ``backlog.json``
с обязательным ``.bak`` перед записью. После этого запускается обычный гейт старта.

Источник задаётся ``GAME_BACKLOG_SOURCE``: локальный путь, ``file://`` или ``http(s)://``.
Отсутствующий/недоступный источник — честный отказ с полем ``backlog.source`` и exit 2,
state не трогается. Пакеты не создаются «по умолчанию» — это была причина пустых dispatch.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.error import URLError
from urllib.parse import unquote, urlparse
from urllib.request import urlopen

BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from swarmdeck.services import swarm_autopilot as autopilot  # noqa: E402
from swarmdeck.services import swarm_backlog_lint as lint  # noqa: E402

BASE = Path(os.environ.get("GAME_AUTOPILOT_BASE", "/srv/game-autopilot"))
BACKLOG = BASE / "backlog.json"
STATE = BASE / "state.json"
DEFAULT_SOURCE = "/srv/game-autopilot/backlog.source.json"


class SourceError(lint.BacklogError):
    """Источник бэклога недоступен или повреждён."""


def read_source(source: str) -> dict:
    """Прочитать authoritative-источник; сетевой отказ — понятная ошибка с полем."""
    parsed = urlparse(source)
    try:
        if parsed.scheme in ("http", "https"):
            with urlopen(source, timeout=10) as response:  # noqa: S310 - явный источник оператора
                raw = response.read().decode("utf-8")
        else:
            path = Path(unquote(parsed.path)) if parsed.scheme == "file" else Path(source)
            raw = path.read_text(encoding="utf-8")
    except (OSError, URLError, ValueError) as exc:
        raise SourceError(f"backlog.source: не прочитать {source}: {exc}") from exc
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SourceError(f"backlog.source: невалидный JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise SourceError("backlog.source: нужен JSON-объект")
    return document


def mirror(source: str, target: str | Path = BACKLOG) -> tuple[Path, Path]:
    """Слить источник в канонический v2-бэклог game с .bak перед записью."""
    document = read_source(source)
    report = lint.lint_document(document, source=source)
    if report.errors:
        first = report.errors[0]
        location = f"{first.package_id}.{first.field}" if first.package_id else first.field
        raise SourceError(f"{location}: {first.message}")
    normalized = lint.normalize_document(document)
    return lint.commit_backlog(target, normalized, allow_live=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="game-autopilot", description="GAME-рой: mirror бэклога и гейт")
    parser.add_argument("--backlog", default=str(BACKLOG))
    parser.add_argument("--state", default=str(STATE))
    parser.add_argument("--source", default=os.environ.get("GAME_BACKLOG_SOURCE", DEFAULT_SOURCE))
    parser.add_argument("--mirror", action="store_true", help="обновить backlog из источника перед гейтом")
    args = parser.parse_args(argv)

    if args.mirror:
        try:
            written, backup = mirror(args.source, args.backlog)
        except lint.BacklogError as exc:
            print(json.dumps({"verdict": "FAIL", "exit": 2, "error": str(exc)}, ensure_ascii=False, indent=2))
            return 2
    else:
        written, backup = None, None

    gate = autopilot.gate_backlog(args.backlog, args.state)
    payload = {
        "verdict": "PASS" if gate.ok else "FAIL",
        "exit": 0 if gate.ok else 2,
        **gate.as_dict(),
        "mirrored_from": args.source if args.mirror else None,
        "mirror_backup": str(backup) if backup else None,
        "mirror_written": str(written) if written else None,
    }
    if gate.ok:
        state = autopilot.State.read(args.state)
        payload["ready"] = list(autopilot.plan(gate.packages, state))
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if gate.ok else 2


if __name__ == "__main__":
    sys.exit(main())
