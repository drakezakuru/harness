"""Lightweight LSP diagnostics adapter and stdlib-fallback repo map builder.

Tree-sitter is strictly optional (opt-in); pure stdlib AST/file scan fallback
is always available without extra dependencies.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DiagnosticItem:
    path: str
    line: int
    severity: str  # "error" | "warning" | "info"
    message: str
    source: str = "lsp"


def parse_lsp_diagnostics(payload: dict[str, object]) -> list[DiagnosticItem]:
    """Normalize an LSP `publishDiagnostics`-shaped dict into `DiagnosticItem` rows."""
    uri = str(payload.get("uri", ""))
    path = uri.removeprefix("file://")
    raw_items = payload.get("diagnostics")
    if not isinstance(raw_items, list):
        return []
    sev_map = {1: "error", 2: "warning", 3: "info", 4: "info"}
    items: list[DiagnosticItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        rng = entry.get("range") if isinstance(entry.get("range"), dict) else {}
        start = rng.get("start") if isinstance(rng.get("start"), dict) else {}
        line = int(start.get("line", 0)) + 1
        sev = sev_map.get(int(entry.get("severity", 3)), "info")
        items.append(DiagnosticItem(
            path=path,
            line=line,
            severity=sev,
            message=str(entry.get("message", "")),
            source=str(entry.get("source", "lsp")),
        ))
    return items


def build_repo_map_stdlib(root: Path | str, *, max_files: int = 80) -> dict[str, list[str]]:
    """Pure-stdlib repository symbol map for Python files (Tree-sitter opt-in fallback)."""
    base = Path(root)
    result: dict[str, list[str]] = {}
    for py_file in sorted(base.rglob("*.py"))[:max_files]:
        rel = str(py_file.relative_to(base))
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        symbols = [
            f"{'class' if isinstance(n, ast.ClassDef) else 'def'} {n.name}"
            for n in tree.body
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if symbols:
            result[rel] = symbols
    return result


__all__ = ["DiagnosticItem", "build_repo_map_stdlib", "parse_lsp_diagnostics"]
