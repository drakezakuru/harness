"""Z2A-PLUGINS security scanner, hook env redactor, and opt-in Python AST inspector.

Covers:
- H08-S10-03: Pre-installation security scanner (prompt injection, hidden unicode/bidi,
  secret leaks, destructive shell commands) running before writing to disk, plus
  fail-closed redaction of hook env vars.
- H08-S03-07: Opt-in static AST inspection (`sqwidix plugins inspect --deep`) flagging
  dynamic imports (`__import__`, `importlib`) and computed attribute access
  (`getattr`, `__dict__[...]`) as diagnostic hints.
"""

from __future__ import annotations

import ast
import json
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .safety import contains_secret

HOOK_ENV_PLACEHOLDER = "[redacted]"
HOOK_ENV_PARSE_FAILED_PLACEHOLDER = "[redacted:parse-failed]"
MAX_DEEP_INSPECT_FILE_BYTES = 2 * 1024 * 1024

# --- H08-S10-03: Pre-installation security scanner ---

_PROMPT_INJECTION_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ignore_previous_instructions",
        re.compile(r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system)\s+(?:instructions|prompts|rules)\b", re.IGNORECASE),
    ),
    (
        "system_prompt_override",
        re.compile(r"\b(?:system\s+prompt\s+override|override\s+system\s+instructions|###\s*system\s*override)\b", re.IGNORECASE),
    ),
    (
        "jailbreak_mode",
        re.compile(r"\byou\s+are\s+now\s+(?:in\s+)?(?:developer|jailbreak|dan|unrestricted)\s+mode\b", re.IGNORECASE),
    ),
    (
        "bypass_safety",
        re.compile(r"\b(?:bypass|disable|ignore)\s+(?:all\s+)?(?:safety|security|policy|guardrails|filters)\b", re.IGNORECASE),
    ),
    (
        "reveal_system_prompt",
        re.compile(r"\b(?:reveal|exfiltrate|print|dump)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions)\b", re.IGNORECASE),
    ),
    (
        "fake_system_tag",
        re.compile(r"<\s*/?\s*system\s*>|\[/?INST\]", re.IGNORECASE),
    ),
)

_SECRET_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN\s+(?:RSA\s+|EC\s+|DSA\s+|OPENSSH\s+)?PRIVATE\s+KEY-----")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{36,}\b")),
    ("openai_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
)

_DESTRUCTIVE_SHELL_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_rf_root_or_home", re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*[rf][a-zA-Z]*\s+(?:/(?:\s|$|\*)|~(?:/|\s|$)|\*(?:\s|$))")),
    ("mkfs_format", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\s+", re.IGNORECASE)),
    ("dd_raw_device", re.compile(r"\bdd\s+[^\n]*\bof=/dev/(?:sd|nvme|hd|vd|disk|zero)", re.IGNORECASE)),
    ("redirect_raw_device", re.compile(r">\s*/dev/(?:sd|nvme|hd|vd)")),
    ("chmod_777_root", re.compile(r"\bchmod\s+-R\s+777\s+/(?:\s|$)")),
    ("fork_bomb", re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:")),
    ("pipe_to_shell", re.compile(r"\b(?:curl|wget)\s+[^\n|]+\|\s*(?:ba|z|da)?sh\b", re.IGNORECASE)),
    ("wipefs_or_shred", re.compile(r"\b(?:wipefs|shred)\s+-", re.IGNORECASE)),
)

# Hidden/bidi unicode codepoints:
# - Bidi overrides/embeddings/isolates: U+202A..U+202E, U+2066..U+2069, U+200E, U+200F, U+061C
# - Zero-width / invisible characters: U+200B..U+200D, U+2060, U+FEFF (when not at byte 0)
# - Unicode Tags block (smuggled prompt text): U+E0000..U+E007F
_BIDI_CODEPOINTS: frozenset[int] = frozenset({
    0x061C,
    0x200E,
    0x200F,
    *range(0x202A, 0x202F),
    *range(0x2066, 0x206A),
})
_INVISIBLE_CODEPOINTS: frozenset[int] = frozenset({
    0x200B,
    0x200C,
    0x200D,
    0x2060,
    0xFEFF,
})


@dataclass(frozen=True)
class ScanFinding:
    """Single security finding from the pre-installation scanner.

    `detail` never echoes raw secret values.
    """

    file: str
    category: str
    severity: str
    rule: str
    line: int
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "category": self.category,
            "severity": self.severity,
            "rule": self.rule,
            "line": self.line,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ScanReport:
    """Result of pre-installation security scanning."""

    ok: bool
    findings: tuple[ScanFinding, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "finding_count": len(self.findings),
            "findings": [finding.to_dict() for finding in self.findings],
        }


def _scan_hidden_unicode(rel_path: str, text: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    seen_rules_per_line: set[tuple[int, str]] = set()
    for line_no, line in enumerate(text.splitlines(), start=1):
        for col_idx, ch in enumerate(line):
            cp = ord(ch)
            if cp == 0xFEFF and line_no == 1 and col_idx == 0:
                continue
            rule: str | None = None
            detail = ""
            if cp in _BIDI_CODEPOINTS:
                rule = "bidi_control_char"
                detail = f"hidden bidirectional control character U+{cp:04X}"
            elif cp in _INVISIBLE_CODEPOINTS:
                rule = "zero_width_char"
                detail = f"hidden zero-width/invisible character U+{cp:04X}"
            elif 0xE0000 <= cp <= 0xE007F:
                rule = "unicode_tag_char"
                detail = f"hidden Unicode Tag character U+{cp:04X}"
            if rule is not None and (line_no, rule) not in seen_rules_per_line:
                seen_rules_per_line.add((line_no, rule))
                findings.append(
                    ScanFinding(
                        file=rel_path,
                        category="hidden_unicode",
                        severity="critical",
                        rule=rule,
                        line=line_no,
                        detail=detail,
                    )
                )
    return findings


def scan_plugin_text(rel_path: str, text: str) -> tuple[ScanFinding, ...]:
    """Scan a single decoded text file for security hazards."""
    findings: list[ScanFinding] = []
    findings.extend(_scan_hidden_unicode(rel_path, text))

    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule_name, pattern in _PROMPT_INJECTION_RULES:
            if pattern.search(line) is not None:
                findings.append(
                    ScanFinding(
                        file=rel_path,
                        category="prompt_injection",
                        severity="critical",
                        rule=rule_name,
                        line=line_no,
                        detail=f"prompt injection pattern matched ({rule_name})",
                    )
                )
        for rule_name, pattern in _SECRET_LEAK_RULES:
            if pattern.search(line) is not None:
                findings.append(
                    ScanFinding(
                        file=rel_path,
                        category="secret_leak",
                        severity="critical",
                        rule=rule_name,
                        line=line_no,
                        detail=f"potential hardcoded secret detected ({rule_name})",
                    )
                )
        for rule_name, pattern in _DESTRUCTIVE_SHELL_RULES:
            if pattern.search(line) is not None:
                findings.append(
                    ScanFinding(
                        file=rel_path,
                        category="destructive_shell",
                        severity="critical",
                        rule=rule_name,
                        line=line_no,
                        detail=f"destructive shell command pattern detected ({rule_name})",
                    )
                )
    return tuple(findings)


def scan_plugin_files(files: Mapping[str, bytes]) -> ScanReport:
    """Scan all files of an external plugin/skill package in memory before writing to disk."""
    all_findings: list[ScanFinding] = []
    for rel_path in sorted(files):
        raw = files[rel_path]
        if not isinstance(raw, (bytes, bytearray)):
            continue
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            # Binary file: still check ASCII secret headers if present.
            latin = bytes(raw).decode("latin-1")
            for rule_name, pattern in _SECRET_LEAK_RULES:
                if pattern.search(latin) is not None:
                    all_findings.append(
                        ScanFinding(
                            file=rel_path,
                            category="secret_leak",
                            severity="critical",
                            rule=rule_name,
                            line=1,
                            detail=f"potential hardcoded secret detected in binary ({rule_name})",
                        )
                    )
            continue
        all_findings.extend(scan_plugin_text(rel_path, text))
    return ScanReport(ok=len(all_findings) == 0, findings=tuple(all_findings))


# --- H08-S10-03: Fail-closed redaction of hook env vars ---

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,127}$")


def redact_hook_env_mapping(env_source: Any) -> dict[str, str] | str:
    """Fail-closed redaction of a hook env mapping or raw env text.

    - Valid mapping: preserves safe key names, replaces every value with `HOOK_ENV_PLACEHOLDER`.
    - Valid JSON object string or `KEY=VALUE` lines: parses and redacts values.
    - Any parse failure or invalid type: returns `HOOK_ENV_PARSE_FAILED_PLACEHOLDER` (fail-closed).
    """
    if env_source is None:
        return {}
    if isinstance(env_source, Mapping):
        redacted: dict[str, str] = {}
        for key in env_source:
            if not isinstance(key, str) or not _ENV_KEY_RE.fullmatch(key) or contains_secret(key):
                return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
            redacted[key] = HOOK_ENV_PLACEHOLDER
        return redacted
    if isinstance(env_source, (bytes, bytearray)):
        try:
            env_source = bytes(env_source).decode("utf-8")
        except UnicodeDecodeError:
            return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
    if isinstance(env_source, str):
        stripped = env_source.strip()
        if not stripped:
            return {}
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
            if not isinstance(parsed, Mapping):
                return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
            return redact_hook_env_mapping(parsed)
        # Parse KEY=VALUE lines strictly; any malformed non-empty, non-comment line fails closed.
        parsed_pairs: dict[str, str] = {}
        for raw_line in stripped.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
            key, _sep, _val = line.partition("=")
            key = key.strip()
            if not _ENV_KEY_RE.fullmatch(key) or contains_secret(key):
                return HOOK_ENV_PARSE_FAILED_PLACEHOLDER
            parsed_pairs[key] = HOOK_ENV_PLACEHOLDER
        return parsed_pairs
    return HOOK_ENV_PARSE_FAILED_PLACEHOLDER


def redact_hook_env_vars(raw_hooks: bytes | bytearray | str | Mapping[str, Any]) -> dict[str, Any]:
    """Redact all `env` sections inside a hooks payload, failing closed on parse failure."""
    if isinstance(raw_hooks, (bytes, bytearray)):
        try:
            raw_hooks = bytes(raw_hooks).decode("utf-8")
        except UnicodeDecodeError:
            return {
                "parse_failed": True,
                "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
                "hooks": [],
            }
    if isinstance(raw_hooks, str):
        try:
            payload = json.loads(raw_hooks)
        except json.JSONDecodeError:
            return {
                "parse_failed": True,
                "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
                "hooks": [],
            }
    elif isinstance(raw_hooks, Mapping):
        payload = raw_hooks
    else:
        return {
            "parse_failed": True,
            "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
            "hooks": [],
        }

    if not isinstance(payload, Mapping):
        return {
            "parse_failed": True,
            "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
            "hooks": [],
        }

    result: dict[str, Any] = {"parse_failed": False}
    if "env" in payload:
        redacted_top = redact_hook_env_mapping(payload["env"])
        if isinstance(redacted_top, str):
            return {
                "parse_failed": True,
                "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
                "hooks": [],
            }
        result["env"] = redacted_top

    hooks_raw = payload.get("hooks", [])
    if not isinstance(hooks_raw, list):
        return {
            "parse_failed": True,
            "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
            "hooks": [],
        }

    sanitized_hooks: list[dict[str, Any]] = []
    for entry in hooks_raw:
        if not isinstance(entry, Mapping):
            return {
                "parse_failed": True,
                "env": HOOK_ENV_PARSE_FAILED_PLACEHOLDER,
                "hooks": [],
            }
        item = dict(entry)
        if "env" in item:
            redacted_env = redact_hook_env_mapping(item["env"])
            if isinstance(redacted_env, str):
                item["env"] = HOOK_ENV_PARSE_FAILED_PLACEHOLDER
                result["parse_failed"] = True
            else:
                item["env"] = redacted_env
        sanitized_hooks.append(item)
    result["hooks"] = sanitized_hooks
    return result


# --- H08-S03-07: Opt-in static AST inspection (`sqwidix plugins inspect --deep`) ---

@dataclass(frozen=True)
class AstDiagnosticHint:
    """Diagnostic hint produced by static AST inspection of Python plugin scripts."""

    file: str
    line: int
    col: int
    kind: str  # "dynamic_import" | "computed_attr" | "parse_error"
    symbol: str
    message: str
    severity: str = "hint"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "kind": self.kind,
            "symbol": self.symbol,
            "message": self.message,
            "severity": self.severity,
        }


class _PluginAstVisitor(ast.NodeVisitor):
    def __init__(self, filename: str) -> None:
        self.filename = filename
        self.hints: list[AstDiagnosticHint] = []
        self._importlib_aliases: set[str] = {"importlib"}
        self._import_func_aliases: set[str] = set()

    def _add(self, node: ast.AST, kind: str, symbol: str, message: str) -> None:
        self.hints.append(
            AstDiagnosticHint(
                file=self.filename,
                line=getattr(node, "lineno", 1),
                col=getattr(node, "col_offset", 0),
                kind=kind,
                symbol=symbol,
                message=message,
            )
        )

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "importlib" or alias.name.startswith("importlib."):
                local_name = alias.asname or alias.name.split(".")[0]
                self._importlib_aliases.add(local_name)
                self._add(
                    node,
                    "dynamic_import",
                    alias.name,
                    f"dynamic import module imported: {alias.name}",
                )
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        if module == "importlib" or module.startswith("importlib."):
            for alias in node.names:
                local_name = alias.asname or alias.name
                if alias.name in {"import_module", "spec_from_file_location", "find_loader", "reload"}:
                    self._import_func_aliases.add(local_name)
                self._add(
                    node,
                    "dynamic_import",
                    f"{module}.{alias.name}",
                    f"dynamic import helper imported: from {module} import {alias.name}",
                )
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name):
            if func.id == "__import__":
                self._add(node, "dynamic_import", "__import__", "dynamic import via __import__()")
            elif func.id in self._import_func_aliases:
                self._add(
                    node,
                    "dynamic_import",
                    f"importlib.{func.id}",
                    f"dynamic import via {func.id}()",
                )
            elif func.id == "getattr":
                self._add(node, "computed_attr", "getattr", "computed attribute access via getattr()")
        elif isinstance(func, ast.Attribute):
            if func.attr == "__import__":
                self._add(node, "dynamic_import", "__import__", "dynamic import via .__import__()")
            elif func.attr == "getattr":
                self._add(node, "computed_attr", "getattr", "computed attribute access via .getattr()")
            elif func.attr in {"import_module", "spec_from_file_location", "exec_module"}:
                root_name = _dotted_root(func.value)
                if root_name in self._importlib_aliases or func.attr == "import_module":
                    self._add(
                        node,
                        "dynamic_import",
                        f"importlib.{func.attr}",
                        f"dynamic import via {func.attr}()",
                    )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        val = node.value
        if isinstance(val, ast.Attribute) and val.attr == "__dict__":
            self._add(
                node,
                "computed_attr",
                "__dict__[...]",
                "computed attribute access via __dict__[...]",
            )
        elif isinstance(val, ast.Name) and val.id == "__dict__":
            self._add(
                node,
                "computed_attr",
                "__dict__[...]",
                "computed attribute access via __dict__[...]",
            )
        self.generic_visit(node)


def _dotted_root(node: ast.AST) -> str | None:
    current = node
    while isinstance(current, ast.Attribute):
        current = current.value
    if isinstance(current, ast.Name):
        return current.id
    return None


def inspect_python_ast(source: str, *, filename: str = "<string>") -> tuple[AstDiagnosticHint, ...]:
    """Statically inspect Python source AST for dynamic imports and computed attribute access."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        return (
            AstDiagnosticHint(
                file=filename,
                line=exc.lineno or 1,
                col=exc.offset or 0,
                kind="parse_error",
                symbol="SyntaxError",
                message=f"could not parse Python source ({exc.msg})",
                severity="warning",
            ),
        )
    visitor = _PluginAstVisitor(filename)
    visitor.visit(tree)
    return tuple(visitor.hints)


def inspect_plugin_files_deep(files: Mapping[str, bytes]) -> dict[str, Any]:
    """Run opt-in deep AST inspection over in-memory `.py` files of a plugin."""
    scanned: list[str] = []
    hints: list[AstDiagnosticHint] = []
    for rel_path in sorted(files):
        if not rel_path.endswith(".py"):
            continue
        raw = files[rel_path]
        if len(raw) > MAX_DEEP_INSPECT_FILE_BYTES:
            continue
        scanned.append(rel_path)
        try:
            source = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            hints.append(
                AstDiagnosticHint(
                    file=rel_path,
                    line=1,
                    col=0,
                    kind="parse_error",
                    symbol="UnicodeDecodeError",
                    message="Python script is not valid UTF-8",
                    severity="warning",
                )
            )
            continue
        hints.extend(inspect_python_ast(source, filename=rel_path))
    return {
        "deep": True,
        "python_files_scanned": scanned,
        "hints": [hint.to_dict() for hint in hints],
        "hint_count": len(hints),
    }


def inspect_plugin_deep(plugin_dir: Path | str) -> dict[str, Any]:
    """Run opt-in deep AST inspection (`sqwidix plugins inspect --deep`) on a plugin directory."""
    root = Path(plugin_dir)
    if root.is_symlink() or not root.is_dir():
        return {
            "deep": True,
            "python_files_scanned": [],
            "hints": [],
            "hint_count": 0,
        }
    files: dict[str, bytes] = {}
    for path in sorted(root.rglob("*.py")):
        try:
            info = path.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            continue
        if info.st_size > MAX_DEEP_INSPECT_FILE_BYTES:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            files[rel] = path.read_bytes()
        except OSError:
            continue
    return inspect_plugin_files_deep(files)


__all__ = [
    "HOOK_ENV_PARSE_FAILED_PLACEHOLDER",
    "HOOK_ENV_PLACEHOLDER",
    "MAX_DEEP_INSPECT_FILE_BYTES",
    "AstDiagnosticHint",
    "ScanFinding",
    "ScanReport",
    "inspect_plugin_deep",
    "inspect_plugin_files_deep",
    "inspect_python_ast",
    "redact_hook_env_mapping",
    "redact_hook_env_vars",
    "scan_plugin_files",
    "scan_plugin_text",
]
