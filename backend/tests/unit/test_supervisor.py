"""Мини-init кодера: код выхода, отказ запуска, уничтожение осиротевших потомков (в том числе ушедших в свою сессию)."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import swarmdeck

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="нужны /proc и PR_SET_CHILD_SUBREAPER")
ROOT = Path(swarmdeck.__file__).resolve().parent.parent


def start(*argv: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "swarmdeck.agents.adapters.supervisor", "--", *argv],
        cwd=ROOT, stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:  # пропал между kill(0) и чтением: пожинание зомби — процесс мёртв
        return False
    return state != "Z"  # зомби уже мёртв


def wait_dead(pid: int, seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def test_the_exit_code_of_the_cli_is_passed_through_and_a_signal_death_maps_to_128_plus():
    assert start("sh", "-c", "exit 7").wait(timeout=20) == 7
    assert start("sh", "-c", "kill -9 $$").wait(timeout=20) == 137


def test_a_cli_that_cannot_even_start_gives_the_dedicated_code_and_no_argv_gives_two():
    assert start("/nonexistent/cli").wait(timeout=20) == 253
    assert subprocess.run([sys.executable, "-m", "swarmdeck.agents.adapters.supervisor"], cwd=ROOT, env={**os.environ, "PYTHONPATH": str(ROOT)}, timeout=20).returncode == 2


def test_a_descendant_that_left_its_session_does_not_outlive_the_cli():
    process = start("sh", "-c", "setsid sleep 120 </dev/null >/dev/null 2>&1 & echo $!; exit 0")
    pid = int(process.stdout.readline())
    assert process.wait(timeout=30) == 0
    assert wait_dead(pid), "осиротевший потомок остался жить"


def test_sigterm_kills_all_descendants_and_exits_143():
    process = start("sh", "-c", "sleep 120 & echo $!; wait")
    pid = int(process.stdout.readline())
    assert alive(pid)
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == 143
    assert wait_dead(pid)
