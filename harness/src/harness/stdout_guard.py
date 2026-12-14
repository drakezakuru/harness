"""Protocol stdout protection (H08-S05-08).

Redirects incidental `sys.stdout` prints to `sys.stderr` while giving protocol
writers (e.g. `run --json`, `acp`) an exclusive handle to the real stdout stream.
"""

from __future__ import annotations

import sys
import threading
from typing import Any, TextIO

_LOCK = threading.Lock()


class StdoutGuard:
    """Exclusive handle to the real protocol stdout while `sys.stdout` is redirected.

    Usable both as a context manager (`with take_over_stdout() as proto_out:`)
    and directly (`proto_out = take_over_stdout(); ...; proto_out.restore()`).
    """

    def __init__(
        self,
        protocol_stream: TextIO | None = None,
        *,
        redirect_to: TextIO | None = None,
    ) -> None:
        with _LOCK:
            self._previous_stdout: TextIO = sys.stdout
            self._protocol_out: TextIO = (
                self._previous_stdout if protocol_stream is None else protocol_stream
            )
            self._redirect_target: TextIO = (
                sys.stderr if redirect_to is None else redirect_to
            )
            self._active: bool = True
            sys.stdout = self._redirect_target

    @property
    def protocol_stdout(self) -> TextIO:
        """The real stdout stream reserved exclusively for protocol output."""
        return self._protocol_out

    @property
    def active(self) -> bool:
        return self._active

    def write(self, data: str) -> int:
        return self._protocol_out.write(data)

    def writelines(self, lines: Any) -> None:
        self._protocol_out.writelines(lines)

    def flush(self) -> None:
        self._protocol_out.flush()

    def isatty(self) -> bool:
        return self._protocol_out.isatty()

    def fileno(self) -> int:
        return self._protocol_out.fileno()

    @property
    def encoding(self) -> str:
        return getattr(self._protocol_out, "encoding", "utf-8")

    @property
    def closed(self) -> bool:
        return bool(getattr(self._protocol_out, "closed", False))

    def restore(self) -> None:
        """Restore `sys.stdout` to its previous stream (idempotent)."""
        with _LOCK:
            if not self._active:
                return
            sys.stdout = self._previous_stdout
            self._active = False

    def __enter__(self) -> TextIO:
        return self._protocol_out

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.restore()


def take_over_stdout(
    protocol_stream: TextIO | None = None,
    *,
    redirect_to: TextIO | None = None,
) -> StdoutGuard:
    """Take over `sys.stdout` for protocol modes (`run --json`, `acp`).

    Any incidental `print(...)` or `sys.stdout.write(...)` is redirected to
    `redirect_to` (default `sys.stderr`), while the returned `StdoutGuard`
    provides exclusive access to the real protocol stdout stream.
    """
    return StdoutGuard(protocol_stream=protocol_stream, redirect_to=redirect_to)


# CamelCase alias for cross-surface protocol parity (H08-S05-08).
takeOverStdout = take_over_stdout

__all__ = ["StdoutGuard", "take_over_stdout", "takeOverStdout"]
