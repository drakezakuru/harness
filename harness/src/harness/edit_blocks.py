"""S135-02: SEARCH/REPLACE editing with exact-first matching and an honest diagnostic.

This is our own implementation (no Aider code): a search block is matched exactly first;
if that fails, only leading indentation is forgiven (line starts), the file's newline
style is preserved, one extra blank first line in a block is dropped, and a failure
returns a `Did you mean` line list plus the blocks already applied. The caller counts
consecutive failures and, after three, points the model at a full `write`.
"""

from __future__ import annotations

import difflib
import re
from typing import Any

MAX_EDIT_BLOCKS = 50
MAX_SUGGESTIONS = 3
_SUGGEST_CHARS = 200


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


__all__ = [
    "EditProtocolError",
    "MAX_EDIT_BLOCKS",
    "SearchReplaceError",
    "apply_search_replace",
    "format_edit_error",
    "normalize_edit_blocks",
]
