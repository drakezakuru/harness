"""Быстрый локальный поиск символов (AST + BM25) и shared read cache (порт идей Flecten).

Работает исключительно на stdlib (`ast`, `hashlib`, `math`, `os`, `pathlib`, `re`, `threading`)
без тяжёлых внешних зависимостей.
"""

from __future__ import annotations

import ast
import hashlib
import math
import os
import re
import threading
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_TOKEN_RE = re.compile(r"[a-z0-9а-яё_]+")
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
    "target", "dist", "build", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
_CODE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
})
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "into", "not", "are", "was",
    "def", "class", "const", "let", "var", "pub", "func", "function", "return",
})

_TS_FN_RE = re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)")
_TS_CLS_RE = re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")
_TS_IFACE_RE = re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)")
_TS_CONST_RE = re.compile(r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\(|[A-Za-z_$][\w$]*\s*=>)")
_RUST_FN_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)")
_RUST_TYPE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(struct|enum|trait|impl)\s+([A-Za-z_]\w*)")
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)")


@dataclass(frozen=True)
class CodeSymbol:
    name: str
    kind: str  # function | async_function | class | method | interface | type | struct | enum | trait | const
    start_line: int
    end_line: int


@dataclass(frozen=True)
class SearchHit:
    path: str
    line: int
    score: float
    symbol: CodeSymbol | None
    snippet: str


def split_identifier(ident: str) -> list[str]:
    """Разбить camelCase / PascalCase / snake_case / kebab-case на нижнерегистровые подтокены."""
    if not ident:
        return []
    parts: list[str] = []
    for chunk in re.split(r"[-_.\s/]+", ident):
        if not chunk:
            continue
        sub = _CAMEL_RE.sub(" ", chunk).lower().split()
        parts.extend(sub)
        low = chunk.lower()
        if low not in parts:
            parts.append(low)
    return parts


def tokenize_terms(text: str) -> list[str]:
    """Токенизация текста/запроса с разбиением идентификаторов."""
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        for tok in split_identifier(raw):
            if tok and tok not in _STOPWORDS and len(tok) > 1:
                out.append(tok)
    return out


def _extract_python_symbols(source: str) -> list[CodeSymbol]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    symbols: list[CodeSymbol] = []

    def visit(node: ast.AST, in_class: bool = False) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                end = getattr(child, "end_lineno", child.lineno) or child.lineno
                symbols.append(CodeSymbol(child.name, "class", child.lineno, end))
                visit(child, in_class=True)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(child, "end_lineno", child.lineno) or child.lineno
                kind = "method" if in_class else ("async_function" if isinstance(child, ast.AsyncFunctionDef) else "function")
                symbols.append(CodeSymbol(child.name, kind, child.lineno, end))
                visit(child, in_class=False)

    visit(tree)
    symbols.sort(key=lambda s: (s.start_line, -(s.end_line - s.start_line)))
    return symbols


def _detect_brace_symbol(line: str) -> tuple[str, str] | None:
    for regex, kind in (
        (_TS_FN_RE, "function"),
        (_TS_CLS_RE, "class"),
        (_TS_IFACE_RE, "interface"),
        (_TS_CONST_RE, "const"),
        (_RUST_FN_RE, "function"),
        (_GO_FUNC_RE, "function"),
    ):
        m = regex.match(line)
        if m:
            return m.group(1), kind
    m = _RUST_TYPE_RE.match(line)
    if m:
        return m.group(2), m.group(1)
    return None


def _extract_brace_symbols(source: str) -> list[CodeSymbol]:
    lines = source.splitlines()
    symbols: list[CodeSymbol] = []
    n = len(lines)
    for idx, line in enumerate(lines):
        detected = _detect_brace_symbol(line)
        if not detected:
            continue
        name, kind = detected
        start = idx + 1
        depth = 0
        opened = False
        end = start
        for j in range(idx, min(n, idx + 400)):
            cur = lines[j]
            opens = cur.count("{")
            closes = cur.count("}")
            if opens > 0:
                opened = True
            depth += opens - closes
            end = j + 1
            if opened and depth <= 0:
                break
        symbols.append(CodeSymbol(name, kind, start, end))
    return symbols


def extract_code_symbols(source: str, path: str = "") -> list[CodeSymbol]:
    """Извлечь символы (функции, классы, методы, типы) из исходного кода."""
    suffix = Path(path).suffix.lower() if path else ""
    if suffix == ".py" or (not suffix and ("def " in source or "class " in source)):
        py_syms = _extract_python_symbols(source)
        if py_syms:
            return py_syms
    return _extract_brace_symbols(source)


def enclosing_symbol_for_line(symbols: list[CodeSymbol], line: int) -> CodeSymbol | None:
    """Найти наименьший символ, содержащий 1-based строку `line`."""
    best: CodeSymbol | None = None
    best_span = 10**9
    for sym in symbols:
        if sym.start_line <= line <= sym.end_line:
            span = sym.end_line - sym.start_line
            if span < best_span:
                best = sym
                best_span = span
    return best


def _file_path_penalty(rel_path: str) -> float:
    low = rel_path.lower().replace("\\", "/")
    if any(seg in low for seg in ("/tests/", "/test/", "test_", "_test.", "/docs/", "/examples/", ".md", ".txt")):
        return 0.35
    if low.endswith(("__init__.py", "index.ts", "index.js", ".d.ts")):
        return 0.7
    return 1.0


def _node_kind_boost(kind: str) -> float:
    return {
        "function": 2.0,
        "async_function": 2.0,
        "method": 2.0,
        "class": 1.8,
        "interface": 1.8,
        "struct": 1.8,
        "trait": 1.8,
        "type": 1.6,
        "enum": 1.6,
        "const": 1.3,
    }.get(kind, 1.0)


def _iter_code_files(root: Path, max_files: int) -> list[Path]:
    files: list[Path] = []
    for cur_root, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for name in sorted(names):
            p = Path(cur_root) / name
            if p.suffix.lower() in _CODE_EXTS:
                files.append(p)
                if len(files) >= max_files:
                    return files
    return files


def sniper_search(
    root: Path | str,
    query: str,
    *,
    limit: int = 10,
    max_files: int = 250,
) -> list[SearchHit]:
    """Быстрый AST + BM25 sniper search по проекту без внешних зависимостей."""
    base = Path(root).resolve()
    q_terms = list(dict.fromkeys(tokenize_terms(query)))
    if not q_terms or not base.is_dir():
        return []

    candidates = _iter_code_files(base, max_files)
    if not candidates:
        return []

    # Собираем окна (3 строки) и считаем df для BM25.
    windows: list[tuple[str, int, str, Counter[str], list[CodeSymbol], str]] = []
    df: Counter[str] = Counter()
    total_len = 0

    for file_path in candidates:
        try:
            if file_path.stat().st_size > 512_000:
                continue
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rel = str(file_path.relative_to(base))
        stem_tokens = split_identifier(file_path.stem)
        lines = text.splitlines()
        if not lines:
            continue
        symbols = extract_code_symbols(text, rel)
        q_set = set(q_terms)
        for idx, line_text in enumerate(lines):
            line_tokens = tokenize_terms(line_text)
            if not (q_set & set(line_tokens)):
                # Также проверяем совпадение с именем символа на этой строке
                sym_here = enclosing_symbol_for_line(symbols, idx + 1)
                if not sym_here or not (q_set & set(split_identifier(sym_here.name))):
                    continue
            lo = max(0, idx - 1)
            hi = min(len(lines), idx + 2)
            win_text = "\n".join(lines[lo:hi])
            win_tokens = tokenize_terms(win_text) + stem_tokens
            tf = Counter(win_tokens)
            total_len += sum(tf.values())
            for term in set(tf):
                if term in q_set:
                    df[term] += 1
            windows.append((rel, idx + 1, line_text.strip(), tf, symbols, win_text))

    if not windows:
        return []

    n_docs = len(windows)
    avgdl = max(1.0, total_len / n_docs)
    k1, b = 1.5, 0.5
    hits: list[SearchHit] = []
    q_set = set(q_terms)

    for rel, line_no, line_text, tf, symbols, win_text in windows:
        dl = max(1, sum(tf.values()))
        bm25 = 0.0
        matched_q = 0
        for term in q_terms:
            freq = tf.get(term, 0)
            if freq <= 0:
                continue
            matched_q += 1
            idf = max(0.2, math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5)))
            bm25 += idf * (freq * (k1 + 1.0)) / (freq + k1 * (1.0 - b + b * dl / avgdl))

        if bm25 <= 0:
            continue
        coverage = matched_q / len(q_terms)
        coverage_boost = 1.0 + (coverage ** 1.5) * 2.0
        sym = enclosing_symbol_for_line(symbols, line_no)
        sym_boost = 1.0
        if sym is not None:
            sym_boost = _node_kind_boost(sym.kind)
            if q_set & set(split_identifier(sym.name)):
                sym_boost *= 2.0
        score = bm25 * coverage_boost * sym_boost * _file_path_penalty(rel)
        snippet = win_text if len(win_text) <= 400 else line_text[:400]
        hits.append(SearchHit(path=rel, line=line_no, score=round(score, 4), symbol=sym, snippet=snippet))

    hits.sort(key=lambda h: (-h.score, h.path, h.line))
    # Дедупликация близких строк в одном файле
    selected: list[SearchHit] = []
    seen_lines: dict[str, list[int]] = {}
    for hit in hits:
        prev = seen_lines.setdefault(hit.path, [])
        if any(abs(hit.line - ln) < 3 for ln in prev):
            continue
        prev.append(hit.line)
        selected.append(hit)
        if len(selected) >= limit:
            break
    return selected


class ReadTracker:
    """Shared read cache: дедуплицирует повторные чтения неизменённых файлов между шагами и воркерами."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._file_hashes: dict[str, str] = {}
        self._slice_hashes: dict[tuple[str, int, int | None], str] = {}

    @staticmethod
    def _norm(path: str | Path) -> str:
        return str(Path(path).resolve())

    @staticmethod
    def _digest(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()

    def record(self, path: str | Path, content: str) -> str:
        key = self._norm(path)
        digest = self._digest(content)
        with self._lock:
            prev = self._file_hashes.get(key)
            if prev is not None and prev != digest:
                self._clear_slices_locked(key)
            self._file_hashes[key] = digest
        return digest

    def check_or_record_slice(
        self,
        path: str | Path,
        full_content: str,
        slice_content: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> tuple[bool, str]:
        """Вернуть `(True, digest)` если этот же файл и срез уже читались без изменений."""
        key = self._norm(path)
        full_digest = self._digest(full_content)
        slice_digest = self._digest(slice_content)
        slice_key = (key, max(0, offset), limit)
        with self._lock:
            prev_file = self._file_hashes.get(key)
            if prev_file is not None and prev_file != full_digest:
                self._clear_slices_locked(key)
            self._file_hashes[key] = full_digest
            prev_slice = self._slice_hashes.get(slice_key)
            if prev_slice == slice_digest:
                return True, full_digest
            self._slice_hashes[slice_key] = slice_digest
            return False, full_digest

    def _clear_slices_locked(self, key: str) -> None:
        stale = [k for k in self._slice_hashes if k[0] == key]
        for k in stale:
            del self._slice_hashes[k]

    def invalidate(self, path: str | Path) -> None:
        key = self._norm(path)
        with self._lock:
            self._file_hashes.pop(key, None)
            self._clear_slices_locked(key)

    def clear(self) -> None:
        with self._lock:
            self._file_hashes.clear()
            self._slice_hashes.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"files": len(self._file_hashes), "slices": len(self._slice_hashes)}
