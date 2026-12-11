"""S135-01: read-only code map — symbols, file reference graph, PageRank, top-N signatures.

The map answers "what is in the project at all" before the model spends steps on blind
greps. It is built from stdlib only: `extract_code_symbols` (Python AST + brace regex),
identifier scanning and ~40 lines of PageRank. There is no token budget here (A20): the
scan is bounded by a mechanical file limit, the rendered map is bounded by the number of
files/symbols shown, and a large map is offloaded to a session artifact by the caller
(`LocalPort._budget`), not cut to fit a token window.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .atomic_write import safe_open_read_bytes
from .code_search import (
    CodeSymbol,
    _iter_code_files,
    extract_code_symbols,
    split_identifier,
    tokenize_terms,
)
from .safety import redact

# Mechanical scan caps: they bound work and memory, never the model context (A20).
MAX_MAP_FILES = 400
MAX_FILE_BYTES = 256 * 1024
# A name defined in more than this many files is too generic to say anything about an edge.
MAX_DEFINERS = 12
MAX_MAP_TOP = 100
DEFAULT_MAP_TOP = 20
MAX_SYMBOLS_SHOWN = 6
MAX_SIGNATURE_CHARS = 220
MAX_SIGNATURE_LINES = 8

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")


@dataclass(frozen=True)
class MapSymbol:
    name: str
    kind: str
    start_line: int
    end_line: int
    signature: str


@dataclass(frozen=True)
class MapEntry:
    path: str
    rank: float
    symbols: tuple[MapSymbol, ...]


@dataclass(frozen=True)
class CodeMap:
    entries: tuple[MapEntry, ...]
    files_scanned: int
    files_total: int
    symbols_total: int
    edges: int
    truncated: bool
    query: str

    def render(self, *, top_symbols: int = MAX_SYMBOLS_SHOWN) -> str:
        header = (
            f"code-map: файлов {self.files_scanned}, символов {self.symbols_total}, "
            f"рёбер графа {self.edges}"
        )
        if self.query:
            header += f", персонализация по запросу «{self.query}»"
        lines = [header]
        if self.truncated:
            lines.append(
                f"[карта неполная: просканировано {self.files_scanned} файлов, остальные не вошли — "
                "механический предел сканирования; сузь path]"
            )
        if not self.entries:
            lines.append("файлов с символами не найдено")
            return "\n".join(lines)
        for number, entry in enumerate(self.entries, 1):
            lines.append(f"{number}. {entry.path}  rank={entry.rank:.4f}  символов={len(entry.symbols)}")
            for symbol in entry.symbols[:max(1, top_symbols)]:
                lines.append(
                    f"   - {symbol.kind} {symbol.name} [{symbol.start_line}-{symbol.end_line}]: "
                    f"{symbol.signature}"
                )
        return "\n".join(lines)


def signature_for(lines: list[str], symbol: CodeSymbol) -> str:
    """One-line declaration for a symbol: the signature, never the body.

    The first line is taken verbatim (trimmed); continuation lines are joined while the
    brackets are still open, so a multi-line Python/Rust signature stays one line. The
    body is never entered: a line ending with `{` or `:` at bracket depth zero ends it.
    """
    start = max(symbol.start_line - 1, 0)
    parts: list[str] = []
    depth = 0
    for index in range(start, min(len(lines), start + MAX_SIGNATURE_LINES)):
        raw = lines[index].strip()
        if not raw:
            break
        parts.append(raw)
        depth += sum(raw.count(char) for char in "([{") - sum(raw.count(char) for char in ")]}")
        if raw.endswith("{") or (raw.endswith(":") and depth <= 0):
            break
        if index > start and depth <= 0:
            break
    text = " ".join(parts)
    return text[:MAX_SIGNATURE_CHARS]


def _personal_scores(
    nodes: list[str],
    symbols_by_file: dict[str, tuple[CodeSymbol, ...]],
    query: str,
) -> dict[str, float]:
    terms = [term for term in dict.fromkeys(tokenize_terms(query)) if len(term) > 1]
    if not terms:
        return {node: 1.0 for node in nodes}
    scores: dict[str, float] = {}
    for node in nodes:
        path_tokens = set(split_identifier(node))
        symbol_tokens: set[str] = set()
        for symbol in symbols_by_file.get(node, ()):
            symbol_tokens.update(split_identifier(symbol.name))
        score = 1.0
        for term in terms:
            if term in path_tokens:
                score += 3.0
            if term in symbol_tokens:
                score += 2.0
        scores[node] = score
    return scores


def pagerank(
    nodes: list[str],
    edges: dict[str, dict[str, int]],
    personal: dict[str, float],
    *,
    damping: float = 0.85,
    iterations: int = 40,
) -> dict[str, float]:
    """Personalized PageRank over the file graph (stdlib, deterministic order)."""
    if not nodes:
        return {}
    total = sum(max(personal.get(node, 0.0), 0.0) for node in nodes)
    if total <= 0:
        weight = {node: 1.0 / len(nodes) for node in nodes}
    else:
        weight = {node: max(personal.get(node, 0.0), 0.0) / total for node in nodes}
    rank = dict(weight)
    out_weight = {node: sum(edges.get(node, {}).values()) for node in nodes}
    for _ in range(iterations):
        new = {node: (1.0 - damping) * weight[node] for node in nodes}
        for source in nodes:
            share = rank[source]
            targets = edges.get(source) or {}
            out = out_weight[source]
            if not targets or out <= 0:
                # Dangling file: its mass follows the personalization vector.
                added = damping * share
                for node in nodes:
                    new[node] += added * weight[node]
                continue
            factor = damping * share / out
            for target, count in targets.items():
                new[target] += factor * count
        delta = sum(abs(new[node] - rank[node]) for node in nodes)
        rank = new
        if delta < 1e-10:
            break
    return rank


def _read_text(base: Path, rel: str) -> str | None:
    try:
        raw, _, _ = safe_open_read_bytes(base, rel, max_bytes=MAX_FILE_BYTES)
    except Exception:  # noqa: BLE001 — unreadable/oversized file is skipped, not fatal
        return None
    if b"\0" in raw:  # binary-looking content is not a source file for the map
        return None
    # Parsing uses the raw text (redaction can break Python syntax); only the emitted
    # signatures/identifiers are redacted before they reach the observation.
    return raw.decode("utf-8", errors="replace")


def build_code_map(
    workspace: Path,
    *,
    base: Path | None = None,
    query: str = "",
    top: int = DEFAULT_MAP_TOP,
    max_files: int = MAX_MAP_FILES,
) -> CodeMap:
    """Scan `base` (inside `workspace`) and rank files by personalized PageRank."""
    ws = Path(workspace).resolve()
    base_dir = Path(base or ws).resolve()
    if not isinstance(top, int) or isinstance(top, bool) or not 1 <= top <= MAX_MAP_TOP:
        raise ValueError(f"top должен быть целым 1..{MAX_MAP_TOP}")
    if not isinstance(query, str):
        raise ValueError("query должен быть строкой")

    candidates: list[Path]
    if base_dir.is_file():
        candidates = [base_dir]
    else:
        candidates = _iter_code_files(base_dir, max_files + 1)
    truncated = len(candidates) > max_files
    candidates = candidates[:max_files]

    symbols_by_file: dict[str, tuple[CodeSymbol, ...]] = {}
    identifiers: dict[str, set[str]] = {}
    rel_base_by_file: dict[str, str] = {}
    files_total = len(candidates)
    for file_path in candidates:
        try:
            rel_ws = file_path.relative_to(ws).as_posix()
            rel_base = file_path.relative_to(base_dir).as_posix()
        except ValueError:
            continue
        text = _read_text(base_dir, rel_base)
        if text is None:
            continue
        rel_base_by_file[rel_ws] = rel_base
        symbols_by_file[rel_ws] = tuple(extract_code_symbols(text, rel_ws))
        identifiers[rel_ws] = set(_IDENT_RE.findall(text))

    nodes = sorted(symbols_by_file)
    symbol_defs: dict[str, set[str]] = {}
    for node in nodes:
        for symbol in symbols_by_file[node]:
            symbol_defs.setdefault(symbol.name, set()).add(node)

    edges: dict[str, dict[str, int]] = {}
    for node in nodes:
        for name in identifiers[node]:
            defining = symbol_defs.get(name)
            if not defining or len(defining) > MAX_DEFINERS:
                continue
            for target in defining:
                if target == node:
                    continue
                bucket = edges.setdefault(node, {})
                bucket[target] = bucket.get(target, 0) + 1

    ranks = pagerank(nodes, edges, _personal_scores(nodes, symbols_by_file, query))
    ranked = sorted(nodes, key=lambda node: (-ranks.get(node, 0.0), node))[:top]

    entries: list[MapEntry] = []
    symbols_total = 0
    for node in nodes:
        symbols_total += len(symbols_by_file[node])
    terms = set(tokenize_terms(query))
    for node in ranked:
        # Re-read only the top files: the scan keeps symbols and identifiers, not every body.
        text = _read_text(base_dir, rel_base_by_file[node])
        lines = text.splitlines() if text is not None else []
        symbols: list[tuple[float, CodeSymbol]] = []
        for index, symbol in enumerate(symbols_by_file[node]):
            boost = 0.0
            if terms and terms & set(split_identifier(symbol.name)):
                boost = 1.0
            symbols.append((boost, -index, symbol))
        symbols.sort(key=lambda item: (-item[0], -item[1]))
        entries.append(MapEntry(
            path=node,
            rank=float(ranks.get(node, 0.0)),
            symbols=tuple(
                MapSymbol(symbol.name, symbol.kind, symbol.start_line, symbol.end_line,
                          redact(signature_for(lines, symbol)))
                for _, _, symbol in symbols
            ),
        ))
    return CodeMap(
        entries=tuple(entries),
        files_scanned=len(nodes),
        files_total=files_total if truncated else len(nodes),
        symbols_total=symbols_total,
        edges=sum(len(targets) for targets in edges.values()),
        truncated=truncated,
        query=query.strip(),
    )


__all__ = [
    "CodeMap",
    "DEFAULT_MAP_TOP",
    "MAX_MAP_FILES",
    "MAX_MAP_TOP",
    "MapEntry",
    "MapSymbol",
    "build_code_map",
    "pagerank",
    "signature_for",
]
