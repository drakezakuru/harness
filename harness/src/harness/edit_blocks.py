"""S135-02: SEARCH/REPLACE editing with exact-first matching and an honest diagnostic.

This is our own implementation (no Aider code): a search block is matched exactly first;
if that fails, only leading indentation is forgiven (line starts), the file's newline
style is preserved, one extra blank first line in a block is dropped, and a failure
returns a `Did you mean` line list plus the blocks already applied. The caller counts
consecutive failures and, after three, points the model at a full `write`.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from dataclasses import dataclass
from typing import Any

MAX_EDIT_BLOCKS = 50
MAX_SUGGESTIONS = 3
_SUGGEST_CHARS = 200
HASHLINE_HEX_LEN = 4
_ANCHOR_RE = re.compile(r"^\s*[Ll](\d+)\s*:\s*([0-9a-fA-F]{4,64})\s*$")
_HASHLINE_OPS = frozenset({"replace", "delete", "insert_after", "insert_before"})


class EditProtocolError(ValueError):
    """The block list itself is malformed (not a matching failure)."""


class SearchReplaceError(ValueError):
    """A SEARCH block did not apply; `kind` names why, `applied` lists earlier blocks."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        applied: tuple[str, ...] = (),
        suggestions: tuple[str, ...] = (),
        line: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.applied = tuple(applied)
        self.suggestions = tuple(suggestions)
        self.line = line


def _strip_one_leading_blank(text: str) -> str:
    """A model often starts a block with an empty line; exactly one is dropped."""
    if text.startswith("\r\n"):
        return text[2:]
    if text.startswith("\n"):
        return text[1:]
    return text


def normalize_edit_blocks(params: dict[str, Any]) -> list[dict[str, str]]:
    """Accept `search`+`replace` or a `blocks` list; return a clean list of blocks."""
    if "blocks" in params:
        if "search" in params or "replace" in params:
            raise EditProtocolError("edit: задайте либо search+replace, либо blocks, не оба")
        raw_blocks = params["blocks"]
        if not isinstance(raw_blocks, list) or not raw_blocks:
            raise EditProtocolError("edit: blocks должен быть непустым массивом")
        if len(raw_blocks) > MAX_EDIT_BLOCKS:
            raise EditProtocolError(f"edit: не больше {MAX_EDIT_BLOCKS} блоков за действие")
        blocks: list[dict[str, str]] = []
        for number, item in enumerate(raw_blocks, 1):
            if not isinstance(item, dict):
                raise EditProtocolError(f"edit: блок {number} должен быть объектом")
            extra = set(item) - {"search", "replace"}
            if extra:
                raise EditProtocolError(f"edit: лишние поля блока {number}: {', '.join(sorted(extra))}")
            search, replace = item.get("search"), item.get("replace")
            if not isinstance(search, str) or not search:
                raise EditProtocolError(f"edit: search блока {number} — непустая строка")
            if not isinstance(replace, str):
                raise EditProtocolError(f"edit: replace блока {number} — строка")
            blocks.append({"search": search, "replace": replace})
        cleaned = [_clean_block(block) for block in blocks]
        if any(not block["search"] for block in cleaned):
            raise EditProtocolError("edit: search блока пуст после удаления пустой первой строки")
        return cleaned
    if "search" not in params or "replace" not in params:
        raise EditProtocolError("edit: нужны search и replace (или blocks)")
    search, replace = params["search"], params["replace"]
    if not isinstance(search, str) or not search:
        raise EditProtocolError("edit: search — непустая строка")
    if not isinstance(replace, str):
        raise EditProtocolError("edit: replace — строка")
    cleaned = _clean_block({"search": search, "replace": replace})
    if not cleaned["search"]:
        raise EditProtocolError("edit: search пуст после удаления пустой первой строки")
    return [cleaned]


def _clean_block(block: dict[str, str]) -> dict[str, str]:
    return {
        "search": _strip_one_leading_blank(block["search"]),
        "replace": _strip_one_leading_blank(block["replace"]),
    }


def _newline_style(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _to_lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _restore_newlines(text: str, style: str) -> str:
    return text.replace("\n", "\r\n") if style == "\r\n" else text


def _line_number(text: str, position: int) -> int:
    return text.count("\n", 0, position) + 1


def _line_text(text: str, position: int) -> str:
    start = text.rfind("\n", 0, position) + 1
    end = text.find("\n", position)
    return text[start:end if end >= 0 else len(text)].strip()


def _matches(text: str, search: str) -> list[tuple[int, int, str]]:
    """All non-overlapping matches: exact first, then leading-indentation tolerant."""
    exact: list[tuple[int, int, str]] = []
    start = 0
    while len(exact) <= MAX_EDIT_BLOCKS:
        found = text.find(search, start)
        if found < 0:
            break
        exact.append((found, found + len(search), "exact"))
        start = found + max(1, len(search))
    if exact:
        return exact

    lines = search.split("\n")
    if not lines:
        return []
    pattern = r"\n[ \t]*".join(re.escape(line.lstrip(" \t")) for line in lines)
    # The first line must start a line: a mid-line fragment is not a block.
    pattern = r"^[ \t]*" + pattern
    flexible: list[tuple[int, int, str]] = []
    for match in re.finditer(pattern, text, flags=re.MULTILINE):
        flexible.append((match.start(), match.end(), "indent"))
        if len(flexible) > MAX_EDIT_BLOCKS:
            break
    return flexible


def _suggest(text: str, search: str) -> tuple[str, ...]:
    """`Did you mean`: the closest existing lines to the block's first meaningful line."""
    lines = text.split("\n")
    probes = [line.strip() for line in search.split("\n") if line.strip()]
    probes.sort(key=len, reverse=True)
    probes = probes[:2]
    stripped = [line.strip() for line in lines]
    seen: set[int] = set()
    out: list[str] = []
    for probe in probes:
        for candidate in difflib.get_close_matches(probe, stripped, n=MAX_SUGGESTIONS, cutoff=0.55):
            for index, line in enumerate(stripped):
                if index in seen or line != candidate:
                    continue
                seen.add(index)
                shown = lines[index].strip()[:_SUGGEST_CHARS]
                out.append(f"строка {index + 1}: {shown}")
                break
            if len(out) >= MAX_SUGGESTIONS:
                return tuple(out)
    return tuple(out)


def apply_search_replace(text: str, blocks: list[dict[str, str]]) -> str:
    """Apply blocks sequentially to the whole text; any failure rejects the whole edit."""
    if not blocks:
        raise EditProtocolError("edit: нет блоков SEARCH/REPLACE")
    style = _newline_style(text)
    work = _to_lf(text)
    applied: list[str] = []
    for number, block in enumerate(blocks, 1):
        search = _to_lf(block["search"])
        replace = _to_lf(block["replace"])
        matches = _matches(work, search)
        if not matches:
            suggestions = _suggest(work, search)
            raise SearchReplaceError(
                f"edit: точного совпадения SEARCH не найдено (блок {number}/{len(blocks)})",
                kind="not_found",
                applied=tuple(applied),
                suggestions=suggestions,
            )
        if len(matches) > 1:
            places = ", ".join(str(_line_number(work, match[0])) for match in matches[:5])
            raise SearchReplaceError(
                f"edit: SEARCH совпадает неоднозначно — {len(matches)} мест (строки {places}); "
                "добавь контекст до уникального совпадения (блок "
                f"{number}/{len(blocks)})",
                kind="ambiguous",
                applied=tuple(applied),
                suggestions=tuple(
                    f"строка {_line_number(work, match[0])}: "
                    f"{_line_text(work, match[0])[:200]}"
                    for match in matches[:MAX_SUGGESTIONS]
                ),
            )
        start, end, mode = matches[0]
        work = work[:start] + replace + work[end:]
        applied.append(f"{number}/{len(blocks)}" + (" (indent)" if mode == "indent" else ""))
    result = _restore_newlines(work, style)
    if result == text:
        raise SearchReplaceError(
            "edit: файл не изменился — search и replace совпадают после нормализации",
            kind="no_change",
            applied=tuple(applied),
        )
    return result


def format_edit_error(exc: SearchReplaceError, *, failures: int | None = None, limit: int = 3) -> str:
    """Observation text: what failed, what was applied, `Did you mean`, fallback hint."""
    lines = [str(exc)]
    if exc.applied:
        lines.append("Уже применённые блоки (этот edit не записан): " + ", ".join(exc.applied))
    if exc.suggestions:
        lines.append("Did you mean:")
        lines.extend(f"- {item}" for item in exc.suggestions)
    else:
        lines.append("Прочитай файл заново (read) и скопируй SEARCH из него без изменений; "
                     "допускается только другой ведущий отступ.")
    if failures is not None:
        lines.append(f"Неудачных edit подряд: {failures}/{limit}.")
        if failures >= limit:
            lines.append(
                "Достигнут предел edit: больше не повторяй SEARCH/REPLACE для этого файла — "
                "сделай read и перепиши файл целиком действием write."
            )
    return "\n".join(lines)


# --- H08-S05-05: optional hashline edit mode ----------------------------------------------------


class HashlineMismatchError(SearchReplaceError):
    """Strict refusal when any hashline anchor does not match the current file line hash."""

    def __init__(
        self,
        message: str,
        *,
        line: int,
        expected_hash: str,
        actual_hash: str | None = None,
        actual_line: str | None = None,
        kind: str = "hash_mismatch",
    ) -> None:
        suggestions: tuple[str, ...] = ()
        if actual_hash is not None and actual_line is not None:
            suggestions = (f"L{line}:{actual_hash}| {actual_line[:_SUGGEST_CHARS]}",)
        super().__init__(message, kind=kind, applied=(), suggestions=suggestions, line=line)
        self.expected_hash = expected_hash
        self.actual_hash = actual_hash
        self.actual_line = actual_line


@dataclass(frozen=True)
class HashlineEdit:
    """Normalized hashline edit targeting one line or an inclusive line range."""

    start_line: int
    start_hash: str
    end_line: int
    end_hash: str
    op: str = "replace"
    replace: str = ""


def line_hash(text: str, *, length: int = HASHLINE_HEX_LEN) -> str:
    """Short deterministic content hash for a single line (CRLF/LF-invariant)."""
    if not isinstance(text, str):
        raise EditProtocolError("hashline: text должен быть строкой")
    if length < 4 or length > 64:
        raise EditProtocolError("hashline: length должен быть в диапазоне 4..64")
    normalized = text.rstrip("\r\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:length]


def line_anchor(line_number: int, text: str, *, length: int = HASHLINE_HEX_LEN) -> str:
    """Format a deterministic `L<num>:<hash>` anchor for a 1-based line."""
    if type(line_number) is not int or line_number < 1:
        raise EditProtocolError("hashline: номер строки должен быть целым числом >= 1")
    return f"L{line_number}:{line_hash(text, length=length)}"


def parse_hashline_anchor(anchor: str) -> tuple[int, str]:
    """Parse `L<num>:<hex>` into `(line_number, lowercase_hash)`."""
    if not isinstance(anchor, str):
        raise EditProtocolError("hashline: якорь должен быть строкой вида L<num>:<hash>")
    match = _ANCHOR_RE.match(anchor)
    if match is None:
        raise EditProtocolError(f"hashline: некорректный якорь {anchor!r}; ожидается L<num>:<hash>")
    line_num = int(match.group(1))
    if line_num < 1:
        raise EditProtocolError("hashline: номер строки в якоре должен быть >= 1")
    return line_num, match.group(2).lower()


def format_hashlines(text: str, *, start_line: int = 1, length: int = HASHLINE_HEX_LEN) -> str:
    """Format file text as numbered hashline rows: `L<num>:<hash>| <line>`."""
    if type(start_line) is not int or start_line < 1:
        raise EditProtocolError("hashline: start_line должен быть целым числом >= 1")
    if not text:
        return ""
    lines = _to_lf(text).splitlines()
    return "\n".join(
        f"L{num}:{line_hash(line, length=length)}| {line}"
        for num, line in enumerate(lines, start=start_line)
    )


def normalize_hashline_edits(raw_edits: list[dict[str, Any]]) -> list[HashlineEdit]:
    """Validate and normalize a list of hashline edit descriptors."""
    if not isinstance(raw_edits, list) or not raw_edits:
        raise EditProtocolError("hashline: edits должен быть непустым списком")
    if len(raw_edits) > MAX_EDIT_BLOCKS:
        raise EditProtocolError(f"hashline: не больше {MAX_EDIT_BLOCKS} правок за действие")

    normalized: list[HashlineEdit] = []
    for idx, item in enumerate(raw_edits, 1):
        if isinstance(item, HashlineEdit):
            normalized.append(item)
            continue
        if not isinstance(item, dict):
            raise EditProtocolError(f"hashline: правка {idx} должна быть объектом")

        op = str(item.get("op") or "replace").strip().lower()
        if op not in _HASHLINE_OPS:
            raise EditProtocolError(
                f"hashline: неизвестная операция {op!r} в правке {idx} (допустимы: {', '.join(sorted(_HASHLINE_OPS))})"
            )

        if "anchor" in item:
            if "start" in item or "end" in item or "line" in item or "hash" in item:
                raise EditProtocolError(
                    f"hashline: в правке {idx} задайте либо anchor, либо start/end, либо line+hash"
                )
            start_line, start_hash = parse_hashline_anchor(item["anchor"])
            end_line, end_hash = start_line, start_hash
        elif "start" in item:
            start_line, start_hash = parse_hashline_anchor(item["start"])
            if "end" in item and item["end"] is not None:
                end_line, end_hash = parse_hashline_anchor(item["end"])
            else:
                end_line, end_hash = start_line, start_hash
            if end_line < start_line:
                raise EditProtocolError(f"hashline: в правке {idx} end ({end_line}) < start ({start_line})")
        elif "line" in item and "hash" in item:
            line_num = item["line"]
            hval = item["hash"]
            if type(line_num) is not int or line_num < 1:
                raise EditProtocolError(f"hashline: в правке {idx} line должен быть целым >= 1")
            if not isinstance(hval, str) or not re.fullmatch(r"[0-9a-fA-F]{4,64}", hval.strip()):
                raise EditProtocolError(f"hashline: в правке {idx} hash должен быть hex-строкой длины 4..64")
            start_line = end_line = line_num
            start_hash = end_hash = hval.strip().lower()
        else:
            raise EditProtocolError(
                f"hashline: в правке {idx} нужен anchor (L<num>:<hash>), start[/end] или line+hash"
            )

        if op == "delete":
            replace_text = ""
        else:
            rep = item.get("replace")
            if rep is None and op == "replace":
                # Allow replace=None as explicit line deletion shorthand
                op = "delete"
                replace_text = ""
            elif not isinstance(rep, str):
                raise EditProtocolError(f"hashline: в правке {idx} replace должен быть строкой")
            else:
                replace_text = rep

        normalized.append(
            HashlineEdit(
                start_line=start_line,
                start_hash=start_hash,
                end_line=end_line,
                end_hash=end_hash,
                op=op,
                replace=replace_text,
            )
        )

    # Reject overlapping line ranges before any verification/mutation
    by_start = sorted(normalized, key=lambda e: (e.start_line, e.end_line))
    for prev, curr in zip(by_start, by_start[1:]):
        if curr.start_line <= prev.end_line:
            raise EditProtocolError(
                f"hashline: пересекающиеся диапазоны L{prev.start_line}..L{prev.end_line} "
                f"и L{curr.start_line}..L{curr.end_line}"
            )
    return normalized


def _verify_anchor(lines: list[str], line_num: int, expected_hash: str) -> None:
    if line_num < 1 or line_num > len(lines):
        raise HashlineMismatchError(
            f"hashline: строка L{line_num} вне диапазона файла (всего строк: {len(lines)})",
            line=line_num,
            expected_hash=expected_hash,
            actual_hash=None,
            actual_line=None,
            kind="out_of_range",
        )
    actual_line = lines[line_num - 1]
    actual_hash = line_hash(actual_line, length=len(expected_hash))
    if actual_hash != expected_hash:
        raise HashlineMismatchError(
            f"hashline: несовпадение хеша в строке L{line_num} "
            f"(ожидался {expected_hash}, фактически {actual_hash}); файл изменился — прочитай заново",
            line=line_num,
            expected_hash=expected_hash,
            actual_hash=actual_hash,
            actual_line=actual_line,
            kind="hash_mismatch",
        )


def apply_hashline_edits(text: str, edits: list[dict[str, Any]] | list[HashlineEdit]) -> str:
    """Apply hashline edits atomically with strict refusal on any anchor hash mismatch."""
    normalized = normalize_hashline_edits(list(edits))  # type: ignore[arg-type]
    style = _newline_style(text)
    work = _to_lf(text)
    had_trailing_nl = work.endswith("\n")
    lines = work.splitlines()

    # Phase 1: strictly verify EVERY anchor before mutating anything.
    for edit in normalized:
        _verify_anchor(lines, edit.start_line, edit.start_hash)
        if edit.end_line != edit.start_line or edit.end_hash != edit.start_hash:
            _verify_anchor(lines, edit.end_line, edit.end_hash)

    # Phase 2: apply bottom-to-top so line numbers above remain exact.
    updated = list(lines)
    for edit in sorted(normalized, key=lambda e: (e.start_line, e.end_line), reverse=True):
        s_idx = edit.start_line - 1
        e_idx = edit.end_line  # slice exclusive end
        if edit.op == "delete":
            updated[s_idx:e_idx] = []
        elif edit.op == "insert_before":
            new_lines = _to_lf(edit.replace).split("\n")
            updated[s_idx:s_idx] = new_lines
        elif edit.op == "insert_after":
            new_lines = _to_lf(edit.replace).split("\n")
            updated[e_idx:e_idx] = new_lines
        else:  # replace
            new_lines = _to_lf(edit.replace).split("\n")
            updated[s_idx:e_idx] = new_lines

    joined = "\n".join(updated)
    if had_trailing_nl and updated:
        joined += "\n"
    result = _restore_newlines(joined, style)
    if result == text:
        raise SearchReplaceError(
            "hashline: файл не изменился после применения правок",
            kind="no_change",
        )
    return result


__all__ = [
    "EditProtocolError",
    "HASHLINE_HEX_LEN",
    "HashlineEdit",
    "HashlineMismatchError",
    "MAX_EDIT_BLOCKS",
    "SearchReplaceError",
    "apply_hashline_edits",
    "apply_search_replace",
    "format_edit_error",
    "format_hashlines",
    "line_anchor",
    "line_hash",
    "normalize_edit_blocks",
    "normalize_hashline_edits",
    "parse_hashline_anchor",
]
