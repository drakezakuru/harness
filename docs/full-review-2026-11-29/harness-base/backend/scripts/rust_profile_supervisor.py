"""Compatibility entry point for the shared H-RUST-PROFILE profiler.

The canonical implementation ships with the harness distribution at
``harness/src/harness/rust_profile.py``. Backend callers and the backend parity
tests still import this path, so execute that single source of truth here rather
than keeping a second copy. Functions defined here share this module's globals,
which keeps monkeypatch-based parity tests working on either path.
"""

from __future__ import annotations

from pathlib import Path

_CANONICAL = Path(__file__).resolve().parents[2] / "harness" / "src" / "harness" / "rust_profile.py"
_source = _CANONICAL.read_text(encoding="utf-8")
_original_file = __file__
__file__ = str(_CANONICAL)
exec(compile(_source, str(_CANONICAL), "exec"), globals())
__file__ = _original_file
