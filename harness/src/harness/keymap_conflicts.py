"""Keymap conflict detection across OS and terminal/multiplexer layers (`H08-S06-02`).

Detects conflicts between Sqwidix TUI/chat keybindings and host OS (macOS,
Linux, Windows) or terminal/multiplexer hotkeys (tmux, screen, kitty,
alacritty, POSIX terminal flow-control). Provides a cached snapshot and a
one-time debounced notification keyed by the conflict-set signature, plus
``diagnose_keymap_conflicts()`` for ``sqwidix doctor`` and ``/keys``.

Pure Python standard library only.
"""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Keybinding:
    """A single Sqwidix keybinding chord and its action."""

    chord: str
    action: str
    description: str = ""


@dataclass(frozen=True)
class KeymapConflict:
    """A detected conflict between a Sqwidix keybinding and an OS/terminal hotkey."""

    chord: str
    sqwidix_action: str
    conflicting_layer: str
    conflicting_action: str
    severity: str  # "high" | "medium" | "low"
    suggestion: str

    def to_dict(self) -> dict[str, str]:
        return {
            "chord": self.chord,
            "sqwidix_action": self.sqwidix_action,
            "conflicting_layer": self.conflicting_layer,
            "conflicting_action": self.conflicting_action,
            "severity": self.severity,
            "suggestion": self.suggestion,
        }


@dataclass(frozen=True)
class KeymapConflictSnapshot:
    """Immutable snapshot of detected keymap conflicts and their deterministic signature."""

    platform: str
    terminal: str
    active_layers: tuple[str, ...]
    conflicts: tuple[KeymapConflict, ...]
    signature: str
    checked_at: float

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "terminal": self.terminal,
            "active_layers": list(self.active_layers),
            "conflict_count": len(self.conflicts),
            "signature": self.signature,
            "checked_at": self.checked_at,
            "conflicts": [c.to_dict() for c in self.conflicts],
        }


DEFAULT_SQWIDIX_KEYBINDINGS: tuple[Keybinding, ...] = (
    Keybinding("ctrl+s", "steer_now", "Immediate steer dispatch to active worker"),
    Keybinding("ctrl+c", "interrupt", "Interrupt active turn / exit REPL"),
    Keybinding("ctrl+b", "background_tasks", "Toggle background tasks / cursor back"),
    Keybinding("ctrl+a", "line_start", "Move cursor to start of input line"),
    Keybinding("ctrl+z", "undo_or_suspend", "Undo edit / suspend"),
    Keybinding("ctrl+l", "clear_screen", "Redraw / clear screen"),
    Keybinding("ctrl+space", "complete_or_mode", "Trigger completion / mode menu"),
    Keybinding("ctrl+shift+v", "paste_clipboard", "Paste from clipboard"),
    Keybinding("alt+enter", "insert_newline", "Insert newline without submitting"),
)

# Layer -> normalized chord -> (conflicting_action, severity, suggestion)
_LAYER_HOTKEYS: dict[str, dict[str, tuple[str, str, str]]] = {
    "macos": {
        "ctrl+space": (
            "macOS input source / Spotlight switch",
            "medium",
            "Remap input source shortcut in System Settings > Keyboard or use /mode.",
        ),
        "ctrl+z": (
            "POSIX SIGTSTP process suspend",
            "medium",
            "Use /undo instead of Ctrl-Z in terminal sessions.",
        ),
        "alt+enter": (
            "macOS Terminal Option-key accent/meta handling",
            "low",
            "Enable 'Use Option as Meta key' in Terminal/iTerm2 preferences.",
        ),
    },
    "linux": {
        "ctrl+s": (
            "Terminal XON/XOFF software flow control (XOFF pause)",
            "high",
            "Disable XON/XOFF with `stty -ixon` or use `/steer <text>`.",
        ),
        "ctrl+z": (
            "POSIX SIGTSTP process suspend",
            "medium",
            "Use /undo instead of Ctrl-Z in terminal sessions.",
        ),
        "ctrl+shift+v": (
            "Linux terminal emulator paste shortcut",
            "low",
            "Handled by terminal emulator; large pastes auto-collapse into [Pasted text #n].",
        ),
    },
    "windows": {
        "ctrl+c": (
            "Windows Console copy / SIGINT ambiguity",
            "low",
            "Use Ctrl-Shift-C to copy in Windows Terminal so Ctrl-C interrupts cleanly.",
        ),
        "ctrl+v": (
            "Windows Terminal paste shortcut",
            "low",
            "Large pastes auto-collapse into [Pasted text #n].",
        ),
        "ctrl+shift+v": (
            "Windows Terminal paste shortcut",
            "low",
            "Handled by Windows Terminal; large pastes auto-collapse into [Pasted text #n].",
        ),
    },
    "tmux": {
        "ctrl+b": (
            "tmux default prefix key",
            "high",
            "Press Ctrl-B twice inside tmux or rebind tmux prefix (e.g. `set -g prefix C-a`).",
        ),
        "ctrl+s": (
            "tmux / PTY XON/XOFF flow control if ixon is enabled",
            "medium",
            "Run `stty -ixon` or use `/steer <text>`.",
        ),
    },
    "screen": {
        "ctrl+a": (
            "GNU Screen default command prefix",
            "high",
            "Press Ctrl-A a inside screen or change screen's escape key (`escape ^Bb`).",
        ),
        "ctrl+s": (
            "GNU Screen XOFF terminal lock",
            "high",
            "Press Ctrl-A q to unlock, set `defflow off` in ~/.screenrc, or use `/steer`.",
        ),
    },
    "kitty": {
        "ctrl+shift+v": (
            "kitty default paste_from_clipboard",
            "low",
            "kitty handles paste natively; Sqwidix collapses large pastes automatically.",
        ),
        "ctrl+shift+c": (
            "kitty default copy_to_clipboard",
            "low",
            "Reserved by kitty for clipboard copy.",
        ),
        "ctrl+shift+l": (
            "kitty next_layout shortcut",
            "low",
            "Avoid binding Ctrl-Shift-L in Sqwidix when running under kitty.",
        ),
    },
    "alacritty": {
        "ctrl+shift+v": (
            "Alacritty default Paste shortcut",
            "low",
            "Alacritty handles paste natively; Sqwidix collapses large pastes automatically.",
        ),
        "ctrl+shift+c": (
            "Alacritty default Copy shortcut",
            "low",
            "Reserved by Alacritty for clipboard copy.",
        ),
        "ctrl+shift+space": (
            "Alacritty ToggleViMode shortcut",
            "medium",
            "Remap ToggleViMode in alacritty.toml if using Ctrl-Shift-Space.",
        ),
    },
}

_MODIFIER_ALIASES: dict[str, str] = {
    "c": "ctrl",
    "control": "ctrl",
    "ctrl": "ctrl",
    "m": "alt",
    "meta": "alt",
    "opt": "alt",
    "option": "alt",
    "alt": "alt",
    "s": "shift",
    "shift": "shift",
    "cmd": "cmd",
    "command": "cmd",
    "super": "cmd",
}
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "cmd")


def normalize_chord(chord: str) -> str:
    """Normalize a key chord like ``Ctrl-S`` or ``C-s`` to canonical ``ctrl+s``."""
    raw = str(chord or "").strip().lower()
    if not raw:
        return ""
    # Split on '+' or '-' while preserving a trailing single key.
    parts = [p for p in raw.replace("+", "-").split("-") if p]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    key = parts[-1]
    mods = {_MODIFIER_ALIASES.get(p, p) for p in parts[:-1]}
    ordered = [m for m in _MODIFIER_ORDER if m in mods]
    extras = sorted(m for m in mods if m not in _MODIFIER_ORDER)
    return "+".join([*ordered, *extras, key])


def _normalize_platform(platform_name: str | None = None) -> str:
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("darwin") or plat == "macos":
        return "macos"
    if plat.startswith("win") or plat in ("cygwin", "msys"):
        return "windows"
    return "linux"


def detect_terminal_layers(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> tuple[str, str, tuple[str, ...]]:
    """Detect OS platform, primary terminal/multiplexer label, and active hotkey layers."""
    environ = os.environ if env is None else env
    plat = _normalize_platform(platform_name)
    layers: list[str] = [plat]
    term = str(environ.get("TERM") or "").lower()
    term_program = str(environ.get("TERM_PROGRAM") or "").lower()

    primary_terminal = term_program or term or "unknown"

    if environ.get("TMUX"):
        layers.append("tmux")
        primary_terminal = "tmux"
    if environ.get("STY") or term.startswith("screen"):
        layers.append("screen")
        if primary_terminal != "tmux":
            primary_terminal = "screen"
    if environ.get("KITTY_WINDOW_ID") or "kitty" in term or term_program == "kitty":
        layers.append("kitty")
        if primary_terminal not in ("tmux", "screen"):
            primary_terminal = "kitty"
    if (
        environ.get("ALACRITTY_SOCKET")
        or environ.get("ALACRITTY_LOG")
        or environ.get("ALACRITTY_WINDOW_ID")
        or "alacritty" in term
        or term_program == "alacritty"
    ):
        layers.append("alacritty")
        if primary_terminal not in ("tmux", "screen"):
            primary_terminal = "alacritty"

    return plat, primary_terminal, tuple(layers)


def _normalize_bindings(
    bindings: Sequence[Keybinding] | Mapping[str, str] | None,
) -> tuple[Keybinding, ...]:
    if bindings is None:
        return DEFAULT_SQWIDIX_KEYBINDINGS
    if isinstance(bindings, Mapping):
        return tuple(
            Keybinding(chord=normalize_chord(k), action=str(v))
            for k, v in bindings.items()
            if normalize_chord(k)
        )
    out: list[Keybinding] = []
    for item in bindings:
        chord = normalize_chord(item.chord)
        if chord:
            out.append(Keybinding(chord=chord, action=item.action, description=item.description))
    return tuple(out)


def _conflict_signature(conflicts: Sequence[KeymapConflict]) -> str:
    """Compute a deterministic SHA-256 signature for a set of conflicts."""
    canonical = sorted(
        (c.chord, c.sqwidix_action, c.conflicting_layer, c.conflicting_action, c.severity)
        for c in conflicts
    )
    payload = "\n".join("|".join(row) for row in canonical).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def detect_keymap_conflicts(
    bindings: Sequence[Keybinding] | Mapping[str, str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    now: float | None = None,
) -> KeymapConflictSnapshot:
    """Detect conflicts between Sqwidix keybindings and active OS/terminal layers."""
    plat, primary_terminal, layers = detect_terminal_layers(env, platform_name=platform_name)
    norm_bindings = _normalize_bindings(bindings)
    conflicts: list[KeymapConflict] = []
    seen: set[tuple[str, str, str]] = set()

    for binding in norm_bindings:
        for layer in layers:
            layer_map = _LAYER_HOTKEYS.get(layer)
            if not layer_map:
                continue
            hit = layer_map.get(binding.chord)
            if hit is None:
                continue
            key = (binding.chord, binding.action, layer)
            if key in seen:
                continue
            seen.add(key)
            conflict_action, severity, suggestion = hit
            conflicts.append(
                KeymapConflict(
                    chord=binding.chord,
                    sqwidix_action=binding.action,
                    conflicting_layer=layer,
                    conflicting_action=conflict_action,
                    severity=severity,
                    suggestion=suggestion,
                )
            )

    conflicts.sort(key=lambda c: ({"high": 0, "medium": 1, "low": 2}.get(c.severity, 3), c.chord, c.conflicting_layer))
    sig = _conflict_signature(conflicts)
    return KeymapConflictSnapshot(
        platform=plat,
        terminal=primary_terminal,
        active_layers=layers,
        conflicts=tuple(conflicts),
        signature=sig,
        checked_at=time.time() if now is None else float(now),
    )


class KeymapConflictCache:
    """Cached conflict snapshot + one-time debounced notification keyed by conflict-set signature."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, tuple[str, ...], tuple[tuple[str, str], ...]], KeymapConflictSnapshot] = {}
        self._notified_signatures: set[str] = set()

    def get_snapshot(
        self,
        bindings: Sequence[Keybinding] | Mapping[str, str] | None = None,
        *,
        env: Mapping[str, str] | None = None,
        platform_name: str | None = None,
        refresh: bool = False,
    ) -> KeymapConflictSnapshot:
        plat, _, layers = detect_terminal_layers(env, platform_name=platform_name)
        norm = _normalize_bindings(bindings)
        cache_key = (plat, layers, tuple((b.chord, b.action) for b in norm))
        with self._lock:
            if not refresh and cache_key in self._cache:
                return self._cache[cache_key]
        snapshot = detect_keymap_conflicts(norm, env=env, platform_name=platform_name)
        with self._lock:
            self._cache[cache_key] = snapshot
        return snapshot

    def consume_notification(self, snapshot: KeymapConflictSnapshot) -> str | None:
        """Return a one-time warning for ``snapshot.signature``, or ``None`` if already notified."""
        if not snapshot.conflicts:
            return None
        with self._lock:
            if snapshot.signature in self._notified_signatures:
                return None
            self._notified_signatures.add(snapshot.signature)
        high = [c for c in snapshot.conflicts if c.severity == "high"]
        lead = high if high else list(snapshot.conflicts[:2])
        preview = ", ".join(f"{c.chord} ({c.conflicting_layer})" for c in lead[:3])
        return (
            f"keymap_conflicts [{snapshot.signature}]: обнаружено {len(snapshot.conflicts)} "
            f"конфликт(ов) горячих клавиш ({preview}); подробности: /keys"
        )

    def reset(self) -> None:
        with self._lock:
            self._cache.clear()
            self._notified_signatures.clear()


_DEFAULT_CACHE = KeymapConflictCache()


def get_cached_keymap_conflicts(
    bindings: Sequence[Keybinding] | Mapping[str, str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    refresh: bool = False,
    cache: KeymapConflictCache | None = None,
) -> KeymapConflictSnapshot:
    """Return the cached ``KeymapConflictSnapshot`` (computing once unless ``refresh=True``)."""
    target = _DEFAULT_CACHE if cache is None else cache
    return target.get_snapshot(bindings, env=env, platform_name=platform_name, refresh=refresh)


def maybe_notify_keymap_conflicts(
    bindings: Sequence[Keybinding] | Mapping[str, str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    refresh: bool = False,
    cache: KeymapConflictCache | None = None,
) -> str | None:
    """Return a one-time debounced notification string per unique conflict-set signature."""
    target = _DEFAULT_CACHE if cache is None else cache
    snapshot = target.get_snapshot(bindings, env=env, platform_name=platform_name, refresh=refresh)
    return target.consume_notification(snapshot)


def format_keymap_report(snapshot: KeymapConflictSnapshot) -> str:
    """Render a concise human-readable report for ``/keys`` and diagnostics."""
    header = (
        f"keymap ({snapshot.platform}, terminal={snapshot.terminal}, "
        f"layers={','.join(snapshot.active_layers)}, sig={snapshot.signature}):"
    )
    if not snapshot.conflicts:
        return f"{header}\n  конфликтов горячих клавиш не обнаружено."
    lines = [header]
    for c in snapshot.conflicts:
        lines.append(
            f"  [{c.severity}] {c.chord} ({c.sqwidix_action}) <-> "
            f"{c.conflicting_layer}: {c.conflicting_action} | {c.suggestion}"
        )
    return "\n".join(lines)


def diagnose_keymap_conflicts(
    *,
    bindings: Sequence[Keybinding] | Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
    refresh: bool = False,
    cache: KeymapConflictCache | None = None,
) -> dict[str, Any]:
    """Structured diagnostic check for ``sqwidix doctor`` (`H08-S06-02`)."""
    snapshot = get_cached_keymap_conflicts(
        bindings,
        env=env,
        platform_name=platform_name,
        refresh=refresh,
        cache=cache,
    )
    high_count = sum(1 for c in snapshot.conflicts if c.severity == "high")
    return {
        "check": "keymap_conflicts",
        "ok": high_count == 0,
        "status": "warn" if snapshot.conflicts else "ok",
        "platform": snapshot.platform,
        "terminal": snapshot.terminal,
        "active_layers": list(snapshot.active_layers),
        "signature": snapshot.signature,
        "conflict_count": len(snapshot.conflicts),
        "high_severity_count": high_count,
        "conflicts": [c.to_dict() for c in snapshot.conflicts],
        "summary": format_keymap_report(snapshot),
    }


__all__ = [
    "DEFAULT_SQWIDIX_KEYBINDINGS",
    "Keybinding",
    "KeymapConflict",
    "KeymapConflictCache",
    "KeymapConflictSnapshot",
    "detect_keymap_conflicts",
    "detect_terminal_layers",
    "diagnose_keymap_conflicts",
    "format_keymap_report",
    "get_cached_keymap_conflicts",
    "maybe_notify_keymap_conflicts",
    "normalize_chord",
]
