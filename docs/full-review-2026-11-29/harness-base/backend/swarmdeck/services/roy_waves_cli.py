"""CLI волн: откат к сохранённому SHA до мержа (локально, без push).

Пример:
  SWARMDECK_ROY_REPO=/srv/work/roy-base \\
  SWARMDECK_ROY_CHAIN_DIR=/srv/work/roy-master \\
  python -m swarmdeck.services.roy_waves_cli rollback --wave <wave_id>

Каталог цепочки и репозиторий берутся из `SWARMDECK_ROY_CHAIN_DIR` / `SWARMDECK_ROY_REPO`,
а также могут быть переданы флагами `--state-dir` / `--repo`. Секреты не читаются.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from swarmdeck.services import roy_rollback
from swarmdeck.wire.errors import SwarmError

DEFAULT_STATE_DIR = "/srv/swarmdeck/data/roy-master"
DEFAULT_REPO = "/srv/swarmdeck/app"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roy-waves", description="Волны роя: локальный откат по SHA")
    sub = parser.add_subparsers(dest="command", required=True)

    rollback = sub.add_parser("rollback", help="вернуть ветку волны к SHA до мержа")
    rollback.add_argument("--wave", required=True, help="wave_id из roy-chain.json")
    rollback.add_argument(
        "--state-dir",
        default=os.environ.get("SWARMDECK_ROY_CHAIN_DIR", DEFAULT_STATE_DIR),
        help="каталог с roy-chain.json",
    )
    rollback.add_argument(
        "--repo",
        default=os.environ.get("SWARMDECK_ROY_REPO", DEFAULT_REPO),
        help="корень git-репозитория волны",
    )
    rollback.add_argument("--expected-sha", default=None, help="ожидаемый текущий HEAD (защита от гонки)")

    args = parser.parse_args(argv)
    if args.command == "rollback":
        try:
            result = roy_rollback.rollback_wave(
                Path(args.state_dir),
                args.wave,
                repo=args.repo,
                expected_sha=args.expected_sha,
            )
        except SwarmError as exc:
            print(f"ошибка отката: {exc.message}", file=sys.stderr)
            return 2
        print(json.dumps(result.as_dict(), ensure_ascii=False, sort_keys=True))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())