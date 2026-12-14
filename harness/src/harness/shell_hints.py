"""H08-S05-06: Compact shell dialect mismatch hints and native-tool anti-pattern detector.

Pure Python stdlib, zero external dependencies, no token budgets (A20).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

# Shell dialect mismatch patterns: (name, command_regex, stderr_regex, hint)
_BASHISM_IN_SH: tuple[tuple[str, re.Pattern[str], re.Pattern[str], str], ...] = (
    (
        "double_bracket",
        re.compile(r"(?:^|[;&|(\s])\[\[(?:\s|$)"),
        re.compile(r"(?:\[\[:\s*not found|unexpected operator|syntax error.*\[\[)", re.IGNORECASE),
        "[shell-mismatch-hint] `[[ ... ]]` is bash-only and failed in POSIX /bin/sh; use `[ ... ]` or run under `bash -c`.",
    ),
    (
        "source_builtin",
        re.compile(r"(?:^|[;&|(\s])source\s+\S"),
        re.compile(r"source:\s*not found", re.IGNORECASE),
        "[shell-mismatch-hint] `source` is bash-only in /bin/sh; use POSIX `. <file>` or run under `bash -c`.",
    ),
    (
        "pipefail",
        re.compile(r"\bset\s+-[a-zA-Z]*o\s+pipefail\b|\bpipefail\b"),
        re.compile(r"(?:illegal option -o pipefail|pipefail.*(?:invalid|illegal|unknown))", re.IGNORECASE),
        "[shell-mismatch-hint] `set -o pipefail` is unsupported in dash/POSIX /bin/sh; run with `bash -o pipefail -c`.",
    ),
    (
        "here_string",
        re.compile(r"<<<"),
        re.compile(r"(?:syntax error.*redirection|unexpected.*<)", re.IGNORECASE),
        "[shell-mismatch-hint] `<<<` here-string is bash/zsh-only; use `printf '%s\\n' ... | cmd` in POSIX /bin/sh.",
    ),
    (
        "function_keyword",
        re.compile(r"(?:^|[;&|\s])function\s+[A-Za-z_]\w*"),
        re.compile(r"(?:function:\s*not found|syntax error.*function)", re.IGNORECASE),
        "[shell-mismatch-hint] `function name` is bash-only; use POSIX `name() { ...; }` in /bin/sh.",
    ),
    (
        "declare_typeset",
        re.compile(r"(?:^|[;&|\s])(?:declare|typeset)\s+"),
        re.compile(r"(?:declare|typeset):\s*not found", re.IGNORECASE),
        "[shell-mismatch-hint] `declare`/`typeset` is bash-only; use POSIX variable assignment or `bash -c`.",
    ),
)

_POWERSHELL_CMD_IN_POSIX: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:Get-ChildItem|Select-String|Set-Location|Get-Content|Remove-Item|Test-Path)\b", re.IGNORECASE),
        "[shell-mismatch-hint] PowerShell cmdlet detected in POSIX shell; use POSIX commands (`ls`, `grep`, `cd`, `rm`) or native Sqwidix tools.",
    ),
    (
        re.compile(r"\$env:[A-Za-z_]\w*", re.IGNORECASE),
        "[shell-mismatch-hint] PowerShell `$env:VAR` syntax used in POSIX shell; use `$VAR` or `export VAR=...`.",
    ),
    (
        re.compile(r"(?:^|[;&|\s])(?:dir\s+/[a-zA-Z]|findstr\b|del\s+/[a-zA-Z]|cls\b|set\s+[A-Za-z_]\w*=)", re.IGNORECASE),
        "[shell-mismatch-hint] Windows cmd.exe syntax detected in POSIX shell; use POSIX syntax (`ls`, `rm`, `VAR=val`).",
    ),
)

_FISH_IN_POSIX: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?:^|[;&|\s])set\s+-[a-zA-Z]*[gxUe][a-zA-Z]*\s+[A-Za-z_]\w*"),
        "[shell-mismatch-hint] fish `set -x/-gx` syntax detected in POSIX/bash shell; use `export VAR=value`.",
    ),
    (
        re.compile(r"(?:^|[;&|\s])string\s+(?:match|replace|split|trim)\b"),
        "[shell-mismatch-hint] fish `string` builtin detected in POSIX/bash shell; use POSIX parameter expansion or `awk`/`sed`.",
    ),
    (
        re.compile(r";\s*(?:and|or)\s+\S"),
        "[shell-mismatch-hint] fish `; and` / `; or` chaining detected in POSIX/bash shell; use `&&` / `||`.",
    ),
)

_POSIX_IN_WINDOWS_STDERR_RE = re.compile(
    r"(?:is not recognized as an internal or external command"
    r"|is not recognized as the name of a cmdlet"
    r"|At line:\d+\s+char:\d+)",
    re.IGNORECASE,
)

_POSIX_ONLY_CMD_RE = re.compile(
    r"(?:^|[;&|\s])(?:export\s+[A-Za-z_]\w*=|chmod\b|grep\b|awk\b|sed\b|ls\s+-[a-zA-Z]+|rm\s+-rf\b|\./\S+)"
)

_SHELL_NOT_FOUND_RE = re.compile(
    r"(?:not found|command not found|syntax error|unexpected|invalid option|illegal option)",
    re.IGNORECASE,
)


def detect_shell_mismatch_hint(
    command: str,
    stderr: str = "",
    exit_code: int = 0,
) -> str | None:
    """H08-S05-06: Return a compact 1-line hint when a failed command looks like a shell dialect mismatch.

    Returns ``None`` when ``exit_code == 0`` or when no dialect mismatch is detected.
    """
    if exit_code == 0:
        return None
    cmd = (command or "").strip()
    err = (stderr or "").strip()
    if not cmd:
        return None

    # 1. Bashisms failing in /bin/sh or dash
    for _, cmd_re, err_re, hint in _BASHISM_IN_SH:
        if cmd_re.search(cmd) and (not err or err_re.search(err) or _SHELL_NOT_FOUND_RE.search(err)):
            return hint

    # 2. POSIX syntax executed on Windows cmd.exe / PowerShell
    if err and _POSIX_IN_WINDOWS_STDERR_RE.search(err) and _POSIX_ONLY_CMD_RE.search(cmd):
        return (
            "[shell-mismatch-hint] POSIX syntax failed in PowerShell/cmd.exe; "
            "use PowerShell equivalents (`$env:VAR=...`, `Remove-Item`) or invoke `bash -c`."
        )

    # 3. PowerShell / cmd.exe syntax executed in POSIX shell
    if not err or _SHELL_NOT_FOUND_RE.search(err):
        for cmd_re, hint in _POWERSHELL_CMD_IN_POSIX:
            if cmd_re.search(cmd):
                return hint

    # 4. fish syntax executed in POSIX/bash shell
    if not err or _SHELL_NOT_FOUND_RE.search(err):
        for cmd_re, hint in _FISH_IN_POSIX:
            if cmd_re.search(cmd):
                return hint

    return None


@dataclass(frozen=True)
class NativeToolAntipattern:
    """Structured result when a shell command duplicates a native Sqwidix tool."""

    shell_command: str
    suggested_actions: tuple[str, ...]
    hint: str


_WRAPPERS = frozenset({"sudo", "env", "command", "time", "nice", "nohup"})
_SEPARATORS = frozenset({"&&", "||", ";", "|"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")

_ANTIPATTERN_MAP: dict[str, tuple[tuple[str, ...], str]] = {
    "cat": (
        ("read",),
        "[native-tool-hint] Avoid shell `cat`; use native Sqwidix action `read` (with `start_line`/`end_line`).",
    ),
    "head": (
        ("read",),
        "[native-tool-hint] Avoid shell `head`; use native Sqwidix action `read` (with `start_line`/`end_line`).",
    ),
    "tail": (
        ("read",),
        "[native-tool-hint] Avoid shell `tail`; use native Sqwidix action `read` (with `start_line`/`end_line`).",
    ),
    "grep": (
        ("grep",),
        "[native-tool-hint] Avoid shell `grep`; use native Sqwidix action `grep` for workspace text search.",
    ),
    "egrep": (
        ("grep",),
        "[native-tool-hint] Avoid shell `egrep`; use native Sqwidix action `grep` for workspace text search.",
    ),
    "fgrep": (
        ("grep",),
        "[native-tool-hint] Avoid shell `fgrep`; use native Sqwidix action `grep` for workspace text search.",
    ),
    "rg": (
        ("grep",),
        "[native-tool-hint] Avoid shell `rg`; use native Sqwidix action `grep` for workspace text search.",
    ),
    "find": (
        ("search_files", "code_map"),
        "[native-tool-hint] Avoid shell `find`; use native Sqwidix actions `search_files` or `code_map`.",
    ),
}


def _extract_command_heads(command: str) -> list[str]:
    """Extract the executable name at the start of each shell pipeline/chain segment."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = command.split()

    heads: list[str] = []
    at_head = True
    for tok in tokens:
        if tok in _SEPARATORS:
            at_head = True
            continue
        if not at_head:
            continue
        if _ENV_ASSIGN_RE.match(tok):
            continue
        base = tok.rsplit("/", 1)[-1].lower()
        if base in _WRAPPERS:
            continue
        heads.append(base)
        at_head = False
    return heads


def classify_native_tool_antipattern(command: str) -> NativeToolAntipattern | None:
    """Return a structured anti-pattern match if `command` invokes cat/grep/rg/find."""
    cmd = (command or "").strip()
    if not cmd:
        return None
    for head in _extract_command_heads(cmd):
        entry = _ANTIPATTERN_MAP.get(head)
        if entry is not None:
            actions, hint = entry
            return NativeToolAntipattern(
                shell_command=head,
                suggested_actions=actions,
                hint=hint,
            )
    return None


def detect_native_tool_antipattern(command: str) -> str | None:
    """H08-S05-06: Flag `cat`/`grep`/`rg`/`find` shell calls and suggest native Sqwidix actions."""
    match = classify_native_tool_antipattern(command)
    return match.hint if match is not None else None


def shell_observation_hints(
    command: str,
    stderr: str = "",
    exit_code: int = 0,
    *,
    check_antipattern: bool = True,
) -> list[str]:
    """Collect all applicable compact 1-line hints for a shell command observation."""
    hints: list[str] = []
    mismatch = detect_shell_mismatch_hint(command, stderr, exit_code)
    if mismatch:
        hints.append(mismatch)
    if check_antipattern:
        anti = detect_native_tool_antipattern(command)
        if anti:
            hints.append(anti)
    return hints


__all__ = [
    "NativeToolAntipattern",
    "classify_native_tool_antipattern",
    "detect_native_tool_antipattern",
    "detect_shell_mismatch_hint",
    "shell_observation_hints",
]
