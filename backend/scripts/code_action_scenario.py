"""Сквозной прогон L8-CODE-ACTION: карта 1000 файлов → точечная правка одним блоком.

Проверяются реальные ограничения исполнения: время, память и сеть. Платный вызов
модели не делается: блок вводится сценарием как scripted-ответ агента.

Запуск (из backend/):
    PYTHONPATH=. python scripts/code_action_scenario.py --out /tmp/l8ca-scenario.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from swarmdeck.agents.repo_map import RepoMapCache  # noqa: E402
from swarmdeck.runtime.code_action import CodeLimits, execute_code  # noqa: E402

CONTEXT_LIMIT = 4000
FILES = 1000


def run_scenario(root: Path) -> dict[str, object]:
    steps: list[dict[str, object]] = []
    for index in range(FILES):
        (root / f"pkg{index % 10}" / f"mod_{index}.py").parent.mkdir(exist_ok=True)
        (root / f"pkg{index % 10}" / f"mod_{index}.py").write_text(
            f"class Symbol{index}:\n    def method_{index}(self): return {index}\n", encoding="utf-8"
        )
    target = root / "target.py"
    target.write_text("def compute_value(x):\n    return x + 1\n", encoding="utf-8")

    cache = RepoMapCache()
    mapping = cache.get(root)
    hits = mapping.search("compute_value")
    context = mapping.render(max_chars=CONTEXT_LIMIT)
    steps.append({
        "name": "repo_map",
        "files": len(mapping.files),
        "symbols": mapping.symbol_count,
        "found": hits[0]["path"] if hits else None,
        "context_chars": len(context),
        "context_bounded": len(context) <= CONTEXT_LIMIT,
        "cache_rebuilds": cache.rebuilds,
    })

    edit = execute_code(
        "from pathlib import Path\n"
        "p = Path('target.py')\n"
        "text = p.read_text(encoding='utf-8')\n"
        "assert 'return x + 1' in text\n"
        "p.write_text(text.replace('return x + 1', 'return x + 2'), encoding='utf-8')\n"
        "assert 'return x + 2' in p.read_text(encoding='utf-8')\n"
        "print('edited target.py')\n",
        root=root,
    )
    steps.append({
        "name": "code_action_edit", "steps": 1, "exit_code": edit.exit_code,
        "stdout": edit.stdout.strip(), "verified_on_disk": "return x + 2" in target.read_text(encoding="utf-8"),
    })

    net = execute_code(
        "import socket\ntry:\n    socket.socket()\nexcept PermissionError as exc:\n    print('DENIED', exc)\n",
        root=root,
    )
    steps.append({
        "name": "network_off", "exit_code": net.exit_code, "denied": "DENIED" in net.stdout,
        "namespace": net.network_namespace, "network_disabled": net.network_disabled, "limitations": list(net.limitations),
    })

    slow = execute_code("import time; time.sleep(5)", root=root, limits=CodeLimits(timeout_sec=0.5))
    steps.append({"name": "timeout", "timed_out": slow.timed_out, "exit_code": slow.exit_code})

    heavy = execute_code(
        "data = b'x' * (200 * 1024 * 1024); print(len(data))",
        root=root, limits=CodeLimits(memory_mb=128),
    )
    steps.append({"name": "memory", "memory_limited": heavy.memory_limited, "exit_code": heavy.exit_code})

    checks = {
        "map_1001_files": len(mapping.files) == FILES + 1,
        "symbol_found": bool(hits) and hits[0]["path"] == "target.py",
        "context_bounded": len(context) <= CONTEXT_LIMIT,
        "edit_done": edit.exit_code == 0 and "return x + 2" in target.read_text(encoding="utf-8"),
        "network_off": "DENIED" in net.stdout and net.network_disabled == net.network_namespace,
        "timeout_enforced": slow.timed_out and slow.exit_code == 124,
        "memory_enforced": heavy.memory_limited,
    }
    return {
        "verdict": "PASS" if all(checks.values()) else "FAIL",
        "checks": checks,
        "steps": steps,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сквозной прогон L8-CODE-ACTION")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="l8ca-scenario-") as tmp:
        report = run_scenario(Path(tmp))
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(f"SCENARIO {report['verdict']} steps={len(report['steps'])} checks={len(report['checks'])}")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
