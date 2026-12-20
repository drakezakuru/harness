"""Stateless subprocess bash mode + lightweight Trajectory Inspector for headless/VPS runs.

Pure Python standard library only.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class BashStep:
    argv: tuple[str, ...]
    cwd: str
    exit_code: int
    duration_ms: int
    stdout_tail: str
    stderr_tail: str
    timed_out: bool = False


def run_stateless_bash(
    command: str,
    *,
    cwd: Path | str,
    timeout_s: float = 30.0,
    env: dict[str, str] | None = None,
    max_tail_chars: int = 2000,
) -> BashStep:
    """Run a single stateless subprocess command with strict timeout and bounded output."""
    argv = ("/bin/bash", "-lc", command)
    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            shell=False,
        )
        rc = proc.returncode
        out_tail = (proc.stdout or "")[-max_tail_chars:]
        err_tail = (proc.stderr or "")[-max_tail_chars:]
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = 124
        out_tail = (exc.stdout or "")[-max_tail_chars:] if isinstance(exc.stdout, str) else ""
        err_tail = "command timed out"
    dur_ms = int((time.monotonic() - t0) * 1000)
    return BashStep(
        argv=argv,
        cwd=str(cwd),
        exit_code=rc,
        duration_ms=dur_ms,
        stdout_tail=out_tail,
        stderr_tail=err_tail,
        timed_out=timed_out,
    )


@dataclass
class TrajectoryInspector:
    """Lightweight in-memory trajectory recorder for inspecting failed headless runs."""

    run_id: str
    steps: list[dict[str, object]] = field(default_factory=list)

    def record_step(self, *, kind: str, exit_code: int | None, duration_ms: int, summary: str = "") -> None:
        self.steps.append({
            "index": len(self.steps),
            "kind": kind,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "summary": summary[:300],
        })

    def failed_steps(self) -> list[dict[str, object]]:
        return [s for s in self.steps if isinstance(s.get("exit_code"), int) and s["exit_code"] != 0]

    def format_summary(self) -> str:
        failed = len(self.failed_steps())
        return f"trajectory={self.run_id} steps={len(self.steps)} failed={failed}"


__all__ = ["BashStep", "TrajectoryInspector", "run_stateless_bash"]
