"""Мини-init для CLI-кодера: `python -m swarmdeck.agents.adapters.supervisor -- <argv…>`.

Становится «усыновителем» осиротевших потомков (`PR_SET_CHILD_SUBREAPER`), запускает CLI, а когда CLI вышел — или
пришёл SIGTERM — убивает всё, что от него осталось, в том числе процессы, ушедшие в свою сессию (`setsid`): обычная
группа процессов их не видит. Только Linux; без `prctl` работает как раньше (только прямой потомок).
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
import time

PR_SET_CHILD_SUBREAPER = 36
GRACE = 3.0
SPAWN_FAILED = 253  # CLI не удалось даже запустить (нет файла, нет прав)


def _ppid_map() -> dict[int, int]:
    result: dict[int, int] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                data = handle.read()
            result[int(name)] = int(data[data.rindex(b")") + 2 :].split()[1])  # поле 4: ppid
        except (OSError, ValueError, IndexError):
            continue
    return result


def descendants(root: int) -> set[int]:
    tree = _ppid_map()
    found: set[int] = set()
    frontier = {root}
    while frontier:
        children = {pid for pid, parent in tree.items() if parent in frontier and pid not in found}
        found |= children
        frontier = children
    return found


def _reap() -> None:
    """Пожинает усыновлённых потомков.

    Без этого убитый потомок остаётся зомби в `/proc` до самого выхода супервизора: дерево потомков не пустеет
    никогда, `_clear` выжигает весь GRACE, хотя убивать уже некого, и мини-init держит вышедший CLI ещё 5 секунд.
    """
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return


def kill_descendants(sig: int) -> bool:
    """Сигнал всем потомкам; True — потомков не осталось."""
    for pid in descendants(os.getpid()):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    _reap()
    return not descendants(os.getpid())


def _clear(deadline: float) -> bool:
    while time.monotonic() < deadline:
        _reap()  # зомби — уже мёртв; без пожинания дерево не пустеет и ожидание всегда упирается в deadline
        if not descendants(os.getpid()):
            return True
        time.sleep(0.05)
    _reap()
    return not descendants(os.getpid())


def main(argv: list[str]) -> int:
    try:
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    except (OSError, AttributeError):
        pass
    try:
        child = subprocess.Popen(argv)
    except OSError:
        return SPAWN_FAILED

    def on_term(_signum, _frame) -> None:
        kill_descendants(signal.SIGTERM)
        if not _clear(time.monotonic() + GRACE):
            kill_descendants(signal.SIGKILL)
        os._exit(143)

    signal.signal(signal.SIGTERM, on_term)
    code = child.wait()
    # CLI вышел, а потомки могли остаться: они не доживают до следующего CLI
    kill_descendants(signal.SIGKILL)
    _clear(time.monotonic() + 5.0)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    sys.exit(main(args) if args else 2)
