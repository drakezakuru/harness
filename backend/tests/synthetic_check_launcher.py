"""TEST ONLY: direct host launcher for fixed synthetic check fixtures, NOT a sandbox.

Never import this module from production wiring or use it on uploaded code.
It preserves the original process/output tests without a production host fallback.
"""
from __future__ import annotations

import asyncio
import os
import signal
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from swarmdeck.runtime.harness_checks import _settle_worker, _to_thread_settled

POLL_S = 0.1
KILL_OUTPUT_BYTES = 64 << 20


def _open_output_streams(out: Path, err: Path) -> tuple[Any, Any]:
    stdout = open(out, "wb")
    try:
        stderr = open(err, "wb")
    except BaseException:
        stdout.close()
        raise
    return stdout, stderr


def _close_output_streams(stdout: Any, stderr: Any) -> None:
    try:
        stderr.close()
    finally:
        stdout.close()


def _output_size(out: Path, err: Path) -> int:
    return os.path.getsize(out) + os.path.getsize(err)


@asynccontextmanager
async def _output_streams(out: Path, err: Path):
    opening = asyncio.create_task(asyncio.to_thread(_open_output_streams, out, err))
    try:
        stdout, stderr = await _settle_worker(opening)
        yield stdout, stderr
    finally:
        if opening.done() and not opening.cancelled() and opening.exception() is None:
            await _to_thread_settled(_close_output_streams, *opening.result())


def inventory(sid: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            raw = Path(f"/proc/{name}/stat").read_text()
            after = raw[raw.rindex(")") + 2:].split()
            comm = raw[raw.index("(") + 1:raw.rindex(")")]
            if int(after[3]) == sid and after[0] != "Z":
                found.append({"pid": int(name), "comm": comm[:32]})
        except (OSError, ValueError, IndexError):
            continue
    return sorted(found, key=lambda item: item["pid"])


def _kill_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class SyntheticCheckLauncher:
    """Explicit test dependency; isolation is NOT implemented or claimed here."""

    async def run(
        self, argv: list[str], *, cwd: Path, env: dict[str, str], out: Path,
        err: Path, deadline_s: float,
    ) -> dict[str, Any]:
        started = time.monotonic()
        async with _output_streams(out, err) as (stdout, stderr):
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL,
                    stdout=stdout, stderr=stderr, start_new_session=True,
                )
            except OSError as exc:
                return {"spawned": False, "error": type(exc).__name__, "exit_status": None,
                        "timed_out": False, "output_overflow": False, "seen": [],
                        "survivors": [], "duration_ms": 0}
            seen: dict[int, str] = {}
            timed_out = overflow = False
            waiter = asyncio.ensure_future(proc.wait())
            try:
                while True:
                    done, _ = await asyncio.wait({waiter}, timeout=POLL_S)
                    for item in inventory(proc.pid):
                        seen.setdefault(item["pid"], item["comm"])
                    if done:
                        break
                    if time.monotonic() - started > deadline_s:
                        timed_out = True
                        break
                    output_size = await asyncio.to_thread(_output_size, out, err)
                    if output_size > KILL_OUTPUT_BYTES:
                        overflow = True
                        break
            finally:
                if not waiter.done():
                    _kill_group(proc.pid)
                    await proc.wait()
                if not waiter.done():
                    waiter.cancel()
            survivors = inventory(proc.pid)
            if survivors:
                _kill_group(proc.pid)
                await asyncio.sleep(POLL_S)
        return {"spawned": True, "exit_status": proc.returncode, "timed_out": timed_out,
                "output_overflow": overflow,
                "seen": [{"pid": pid, "comm": comm} for pid, comm in sorted(seen.items())],
                "survivors": survivors, "survivors_remaining": inventory(proc.pid),
                "duration_ms": int((time.monotonic() - started) * 1000)}
