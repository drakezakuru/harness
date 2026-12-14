"""Terminal output sanitization against dangerous ANSI/control sequences (`H08-S07-02`).

Strips or neutralizes terminal escape sequences that can hijack the clipboard
(OSC 52), spoof output via cursor/screen manipulation (CSI), overwrite lines
with raw carriage returns, or abuse DCS/APC/PM/SOS control strings. Optionally
preserves safe 7-bit SGR color/style codes when ``allow_sgr=True``.

Pure Python standard library only.
"""

from __future__ import annotations

import re

# OSC: ESC ] ... (BEL | ESC \ | 0x9c), or 8-bit 0x9d ... (BEL | ESC \ | 0x9c),
# including unterminated trailing sequences. Covers OSC 52 clipboard hijack,
# OSC 0/2 title spoofing, OSC 8 hyperlinks, etc.
_OSC_RE = re.compile(r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c|$)")

# DCS (ESC P / 0x90), SOS (ESC X / 0x98), PM (ESC ^ / 0x9e), APC (ESC _ / 0x9f)
# terminated by ST (ESC \ or 0x9c) or end-of-string.
_STRING_SEQ_RE = re.compile(r"(?:\x1b[PX^_]|[\x90\x98\x9e\x9f])[^\x1b\x9c]*(?:\x1b\\|\x9c|$)")

# CSI: 7-bit ESC [ ... final_byte, or 8-bit 0x9b ... final_byte.
_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)([0-?]*)([ -/]*)([@-~])")

# Unterminated CSI at end of string.
_UNTERMINATED_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*$")

# Other 2-byte / nF ESC sequences (e.g. ESC c full reset, ESC 7/8 cursor save,
# ESC ( B charset selection, ESC = / ESC > keypad modes).
_OTHER_ESC_RE = re.compile(r"\x1b(?:[ -/]+[@-~]|[@-Z\\^_`a-z|~])")

# Safe SGR parameters: digits and semicolons only (e.g. "0", "1;32", "38;5;208").
_SAFE_SGR_PARAMS_RE = re.compile(r"^[0-9;]*$")

# Raw C0 controls (except \n=0x0a and \t=0x09), DEL (0x7f), and 8-bit C1 controls (0x80-0x9f).
# Notably strips raw \r (0x0d), \x07 (BEL), \x08 (BS), \x1b (stray ESC).
_RAW_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize_terminal_output(text: str, *, allow_sgr: bool = False) -> str:
    """Neutralize dangerous ANSI/terminal control sequences in ``text``.

    Args:
        text: Untrusted text (command output, model reply, or reasoning).
        allow_sgr: When ``True``, preserve safe 7-bit SGR color/style codes
            (``ESC [ <digits;...> m``) while stripping all other CSI, OSC,
            DCS/APC/PM/SOS, ESC, and raw control characters. Defaults to ``False``.

    Returns:
        Sanitized string safe to render to a terminal.
    """
    if not text:
        return ""
    if not isinstance(text, str):
        text = str(text)

    # Normalize CRLF line endings before stripping standalone carriage returns.
    cleaned = text.replace("\r\n", "\n")

    # Strip OSC (including OSC 52 clipboard hijack) and DCS/SOS/PM/APC payloads.
    cleaned = _OSC_RE.sub("", cleaned)
    cleaned = re.sub(r"[\u202a-\u202e\u2066-\u2069]", "", cleaned)
    cleaned = _STRING_SEQ_RE.sub("", cleaned)

    # Strip CSI sequences, optionally preserving safe 7-bit SGR color codes.
    if allow_sgr:
        def _keep_safe_sgr(match: re.Match[str]) -> str:
            raw = match.group(0)
            params, intermediates, final = match.group(1), match.group(2), match.group(3)
            if (
                raw.startswith("\x1b[")
                and final == "m"
                and not intermediates
                and _SAFE_SGR_PARAMS_RE.fullmatch(params) is not None
            ):
                return raw
            return ""

        cleaned = _CSI_RE.sub(_keep_safe_sgr, cleaned)
    else:
        cleaned = _CSI_RE.sub("", cleaned)

    cleaned = _UNTERMINATED_CSI_RE.sub("", cleaned)

    # Protect preserved SGR sequences before stripping stray ESC / C0 / C1 controls.
    if allow_sgr and "\x1b[" in cleaned:
        preserved: list[str] = []

        def _stash_sgr(match: re.Match[str]) -> str:
            idx = len(preserved)
            preserved.append(match.group(0))
            return f"\x00SGR{idx}\x00"

        stashed = _CSI_RE.sub(_stash_sgr, cleaned)
        stashed = _OTHER_ESC_RE.sub("", stashed)
        # Strip raw controls except our temporary NUL sentinel, then restore SGR.
        stashed = re.sub(r"[\x01-\x08\x0b-\x1f\x7f-\x9f]", "", stashed)
        for idx, seq in enumerate(preserved):
            stashed = stashed.replace(f"\x00SGR{idx}\x00", seq)
        # Remove any stray NUL bytes that were originally in the input.
        return stashed.replace("\x00", "")

    cleaned = _OTHER_ESC_RE.sub("", cleaned)
    cleaned = _RAW_CONTROL_RE.sub("", cleaned)
    return cleaned


def sanitize_command_output(text: str, *, allow_sgr: bool = False) -> str:
    """Sanitize shell/tool command output before terminal rendering."""
    return sanitize_terminal_output(text, allow_sgr=allow_sgr)


def sanitize_model_reply(text: str, *, allow_sgr: bool = False) -> str:
    """Sanitize model reply text before terminal rendering."""
    return sanitize_terminal_output(text, allow_sgr=allow_sgr)


def sanitize_reasoning(text: str) -> str:
    """Sanitize model reasoning text (always strips all ANSI including SGR)."""
    return sanitize_terminal_output(text, allow_sgr=False)


def contains_dangerous_ansi(text: str) -> bool:
    """Return ``True`` if ``text`` contains any non-SGR control or escape sequence."""
    if not text:
        return False
    normalized = text.replace("\r\n", "\n")
    return sanitize_terminal_output(normalized, allow_sgr=True) != normalized


__all__ = [
    "contains_dangerous_ansi",
    "sanitize_command_output",
    "sanitize_model_reply",
    "sanitize_reasoning",
    "sanitize_terminal_output",
]
