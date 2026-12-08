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


_BRACE_NOISE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|//[^\n]*')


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
            cur = _BRACE_NOISE.sub("", lines[j])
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
    import stat
    from harness.secret_paths import is_secret_read_denied, is_vcs_or_config_path

    files: list[Path] = []
    try:
        root_dev = os.lstat(root).st_dev
    except OSError:
        return files
    for cur_root, dirs, names in os.walk(root, followlinks=False):
        cur_path = Path(cur_root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in _SKIP_DIRS or d.startswith(".") or d == ".harness":
                continue
            dp = cur_path / d
            try:
                dst = os.lstat(dp)
            except OSError:
                continue
            if stat.S_ISLNK(dst.st_mode) or dst.st_dev != root_dev:
                continue
            rel_d = dp.relative_to(root).as_posix()
            if is_secret_read_denied(rel_d) or is_vcs_or_config_path(rel_d):
                continue
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for name in sorted(names):
            p = cur_path / name
            try:
                fst = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode) or not stat.S_ISREG(fst.st_mode) or fst.st_dev != root_dev or fst.st_nlink != 1:
                continue
            rel = p.relative_to(root).as_posix()
            if is_secret_read_denied(rel) or is_vcs_or_config_path(rel):
                continue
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

    from harness.atomic_write import safe_open_read_bytes
    from harness.safety import redact

    for file_path in candidates:
        rel = file_path.relative_to(base).as_posix()
        try:
            raw, _, _ = safe_open_read_bytes(base, rel, max_bytes=512_000)
            text = redact(raw.decode("utf-8", errors="replace"))
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug("code_search skipped %s: %s", rel, type(exc).__name__)
            continue
        stem_tokens = [t for t in split_identifier(file_path.stem) if t in q_terms]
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
        snippet = redact(win_text if len(win_text) <= 400 else line_text[:400])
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
    """Scoped read cache keyed by `(agent_id, context_epoch, norm_path, unit)` with raw-bytes sha256."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._file_hashes: dict[tuple[str, int, str, str], str] = {}
        self._full_reads: dict[tuple[str, int, str, str], bool] = {}
        self._slice_hashes: dict[tuple[str, int, str, str, int, int | None], str] = {}

    @staticmethod
    def _norm(path: str | Path) -> str:
        return str(Path(path).resolve())

    @staticmethod
    def _digest(content: str | bytes) -> str:
        raw = content if isinstance(content, bytes) else content.encode("utf-8", errors="replace")
        return hashlib.sha256(raw).hexdigest()

    def record(
        self,
        path: str | Path,
        content: str | bytes,
        *,
        agent_id: str = "default",
        context_epoch: int = 0,
        full_read: bool = True,
        unit: str = "chars",
    ) -> str:
        norm_p = self._norm(path)
        f_key = (agent_id, context_epoch, norm_p, unit)
        digest = self._digest(content)
        with self._lock:
            prev = self._file_hashes.get(f_key)
            if prev is not None and prev != digest:
                self._clear_slices_locked(f_key)
            self._file_hashes[f_key] = digest
            self._full_reads[f_key] = full_read
        return digest

    def check_or_record_slice(
        self,
        path: str | Path,
        full_content: str | bytes,
        slice_content: str | bytes,
        *,
        offset: int = 0,
        limit: int | None = None,
        raw_bytes: bytes | None = None,
        agent_id: str = "default",
        context_epoch: int = 0,
        full_read: bool = True,
        unit: str = "chars",
    ) -> tuple[bool, str]:
        """Вернуть `(True, digest)` если этот же файл и срез уже читались без изменений."""
        norm_p = self._norm(path)
        f_key = (agent_id, context_epoch, norm_p, unit)
        full_digest = self._digest(raw_bytes if raw_bytes is not None else full_content)
        slice_digest = self._digest(slice_content)
        slice_key = (*f_key, max(0, offset), limit)
        with self._lock:
            for key in tuple(self._file_hashes):
                if key[:3] == f_key[:3] and self._file_hashes[key] != full_digest:
                    self._clear_slices_locked(key)
                    self._file_hashes.pop(key)
                    self._full_reads.pop(key, None)
            self._file_hashes[f_key] = full_digest
            self._full_reads[f_key] = self._full_reads.get(f_key, False) or full_read
            prev_slice = self._slice_hashes.get(slice_key)
            if prev_slice == slice_digest:
                return True, full_digest
            self._slice_hashes[slice_key] = slice_digest
            return False, full_digest

    def _clear_slices_locked(self, f_key: tuple[str, int, str, str]) -> None:
        stale = [k for k in self._slice_hashes if k[:4] == f_key]
        for k in stale:
            del self._slice_hashes[k]

    def get_base_sha256(self, path: str | Path, *, agent_id: str = "default", context_epoch: int = 0, unit: str = "chars") -> tuple[str, bool] | None:
        f_key = (agent_id, context_epoch, self._norm(path), unit)
        with self._lock:
            digest = self._file_hashes.get(f_key)
            if digest is None:
                return None
            return digest, self._full_reads.get(f_key, False)

    def invalidate(
        self,
        path: str | Path,
        *,
        agent_id: str | None = None,
        context_epoch: int | None = None,
        new_digest: str | None = None,
    ) -> None:
        norm_p = self._norm(path)
        with self._lock:
            keys = [
                k for k in self._file_hashes
                if k[2] == norm_p
                and (agent_id is None or k[0] == agent_id)
                and (context_epoch is None or k[1] == context_epoch)
            ]
            for k in keys:
                self._clear_slices_locked(k)
                if new_digest is not None and agent_id is not None and context_epoch is not None:
                    self._file_hashes[k] = new_digest
                else:
                    self._file_hashes.pop(k, None)
                    self._full_reads.pop(k, None)

    def invalidate_agent(self, agent_id: str) -> None:
        with self._lock:
            for k in [k for k in self._file_hashes if k[0] == agent_id]:
                self._file_hashes.pop(k, None)
                self._full_reads.pop(k, None)
            for k in [k for k in self._slice_hashes if k[0] == agent_id]:
                self._slice_hashes.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._file_hashes.clear()
            self._full_reads.clear()
            self._slice_hashes.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"files": len(self._file_hashes), "slices": len(self._slice_hashes)}
