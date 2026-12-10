"""Сквозной прогон L8-CODE-ACTION: карта 1000 файлов → точечная правка одним блоком.

Проверяются реальные ограничения исполнения: время, память и сеть. Платный вызов
модели не делается: блок вводится сценарием как scripted-ответ агента.

Запуск (из backend/):
    PYTHONPATH=. python scripts/code_action_scenario.py --out /tmp/l8ca-scenario.json
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import socket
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
PROBE_ADDRESS = ("1.1.1.1", 53)


def netns_inode() -> int | None:
    """Inode of the network namespace this process runs in."""
    try:
        return os.stat("/proc/self/ns/net").st_ino
    except OSError:
        return None


def direct_network_probe(timeout: float = 1.0) -> dict[str, object]:
    """One TCP connect attempt outside the sandbox; records the errno, never sends data."""
    result: dict[str, object] = {"attempted": False, "connected": False, "errno": None, "errno_name": None}
    try:
        with socket.create_connection(PROBE_ADDRESS, timeout=timeout):
            result.update(attempted=True, connected=True)
    except OSError as exc:
        code = exc.errno
        result.update(
            attempted=True,
            connected=False,
            errno=code,
            errno_name=errno.errorcode.get(code) if code in errno.errorcode else None,
            error=f"{type(exc).__name__}: {exc}",
        )
    return result


def build_isolation(runner_inode: int | None, scenario_inode: int | None,
                    network: dict[str, object]) -> dict[str, object]:
    """Compare the runner and scenario network namespaces; different inodes mean isolation."""
    namespace = (runner_inode is not None and scenario_inode is not None
                 and runner_inode != scenario_inode)
    limitations: list[str] = []
    if runner_inode is None or scenario_inode is None:
        limitations.append("network_namespace=inode_unavailable")
    elif not namespace:
        limitations.append("network_scope=python-socket-denial")
    if namespace and network.get("connected"):
        limitations.append("network_probe=connected")
    elif namespace and network.get("errno_name") != "ENETUNREACH":
        limitations.append(f"network_probe={network.get('errno_name') or 'unknown'}")
    return {
        "runner_netns_inode": runner_inode,
        "scenario_netns_inode": scenario_inode,
        "namespace": namespace,
        "network": network,
        "limitations": limitations,
    }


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
        "netns_inode": netns_inode(),
        "direct_network": direct_network_probe(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сквозной прогон L8-CODE-ACTION")
    parser.add_argument("--out", default="")
    parser.add_argument("--runner-netns-inode", type=int, default=None,
                        help="netns inode of the caller; adds the isolation comparison")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="l8ca-scenario-") as tmp:
        report = run_scenario(Path(tmp))
    if args.runner_netns_inode is not None:
        report["isolation"] = build_isolation(
            args.runner_netns_inode, report.get("netns_inode"), report["direct_network"])
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(f"SCENARIO {report['verdict']} steps={len(report['steps'])} checks={len(report['checks'])}")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
