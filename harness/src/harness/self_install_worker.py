"""Standalone, single-consumer worker for an SSH-installed workspace."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def main(root: Path) -> int:
    if len(sys.argv) > 1:
        from harness.cli import main as cli_main

        return cli_main(sys.argv[1:])

    queue = root / "queue"
    for name in ("pending", "running", "finished", "failed"):
        (queue / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    # systemd runs one instance. An interrupted task remains in running for
    # operator review; restarting must not silently repeat its side effects.
    while True:
        for task in sorted((queue / "pending").glob("*.txt")):
            job = queue / "running" / task.name
            if any((queue / state / task.name).exists() for state in ("running", "finished", "failed")):
                continue
            try:
                os.rename(task, job)
            except FileNotFoundError:
                continue
            code = 2
            if job.is_file() and not job.is_symlink() and job.stat().st_size <= 65536:
                with job.open("rb") as inp, job.with_suffix(".log").open("xb") as log:
                    code = subprocess.run(
                        [sys.executable, "-I", "-B", sys.argv[0], "run", "--offline", "--mode", "careful", "--config",
                         str(root / "etc" / "worker.toml")], stdin=inp, stdout=log,
                        stderr=subprocess.STDOUT, check=False,
                    ).returncode
            dest = queue / ("finished" if code == 0 else "failed")
            if job.with_suffix(".log").is_file():
                job.with_suffix(".log").rename(dest / job.with_suffix(".log").name)
            job.rename(dest / job.name)
        time.sleep(1)
