"""H08-S05-02: Terminal sanitization for untrusted local paths and commands.

Strips or escapes ANSI escape sequences (CSI, OSC, DCS/APC/PM/SOS, 2-byte ESC),
C0/C1 control characters (including CR spoofing), and invisible Unicode
bidirectional override/isolate characters (Trojan Source) before printing local
paths and commands of MCP servers, hooks, or plugins to a terminal.

Pure Python standard library only.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence

# ANSI / VT100 escape sequences:
# - OSC: ESC ] ... (BEL | ST | end-of-string)
# - DCS / SOS / PM / APC: ESC [PX^_] ... (ST | BEL | end-of-string)
# - CSI: ESC [ params intermediates final-byte
# - 8-bit CSI: 0x9b params intermediates final-byte
# - Charset / 2-byte ESC sequences: ESC ( X, ESC ) X, ESC @.._
_ANSI_RE = re.compile(
    r"(?:"
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\|$)"
    r"|\x1b[PX^_][^\x07\x1b]*(?:\x07|\x1b\\|$)"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x9b[0-?]*[ -/]*[@-~]"
    r"|\x1b[()*+\-./][0-9A-Za-z]"
    r"|\x1b[@-Z\\-_]"
    r")"
)

# C0 controls (\x00-\x1f), DEL (\x7f), and C1 controls (\x80-\x9f).
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_CONTROL_KEEP_NEWLINE_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")

# Invisible bidirectional override / isolate / mark characters:
# U+202A..U+202E (LRE, RLE, PDF, LRO, RLO)
# U+2066..U+2069 (LRI, RLI, FSI, PDI)
# U+200E (LRM), U+200F (RLM), U+061C (ALM)
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")

_HAZARD_RE = re.compile(
    r"(?:\x1b|[\x00-\x1f\x7f-\x9f]|[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c])"
)
_HAZARD_KEEP_NEWLINE_RE = re.compile(
    r"(?:\x1b|[\x00-\x09\x0b-\x1f\x7f-\x9f]|[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c])"
)


def _escape_char(match: re.Match[str]) -> str:
    ch = match.group(0)
    code = ord(ch)
    if code <= 0xFF:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}"


def has_terminal_hazards(text: str, *, allow_newlines: bool = False) -> bool:
    """Return True if *text* contains ANSI escapes, C0/C1 controls, or bidi overrides."""
    pattern = _HAZARD_KEEP_NEWLINE_RE if allow_newlines else _HAZARD_RE
    return bool(pattern.search(text))


def sanitize_terminal_text(
    text: str,
    *,
    allow_newlines: bool = False,
    escape_controls: bool = False,
) -> str:
    """Strip ANSI escape sequences, C0/C1 control chars, and bidi overrides.

    When ``escape_controls=True``, remaining C0/C1 and bidi characters are
    replaced with visible ``\\xNN`` / ``\\uNNNN`` escape notation instead of
    being stripped.
    """
    cleaned = _ANSI_RE.sub("", text)
    ctrl_re = _CONTROL_KEEP_NEWLINE_RE if allow_newlines else _CONTROL_RE
    if escape_controls:
        cleaned = ctrl_re.sub(_escape_char, cleaned)
        cleaned = _BIDI_RE.sub(_escape_char, cleaned)
    else:
        cleaned = ctrl_re.sub("", cleaned)
        cleaned = _BIDI_RE.sub("", cleaned)
    return cleaned


def sanitize_terminal_path(
    path: str | os.PathLike[str],
    *,
    escape_controls: bool = False,
) -> str:
    """Sanitize a local filesystem path for safe single-line terminal display."""
    return sanitize_terminal_text(
        os.fspath(path),
        allow_newlines=False,
        escape_controls=escape_controls,
    )


def sanitize_terminal_command(
    command: str | Sequence[str],
    *,
    escape_controls: bool = False,
) -> str:
    """Sanitize a command string or argv sequence for safe single-line terminal display."""
    if isinstance(command, str):
        return sanitize_terminal_text(
            command,
            allow_newlines=False,
            escape_controls=escape_controls,
        )
    parts = [
        sanitize_terminal_text(str(arg), allow_newlines=False, escape_controls=escape_controls)
        for arg in command
    ]
    return " ".join(part for part in parts if part)


__all__ = [
    "has_terminal_hazards",
    "sanitize_terminal_command",
    "sanitize_terminal_path",
    "sanitize_terminal_text",
]
