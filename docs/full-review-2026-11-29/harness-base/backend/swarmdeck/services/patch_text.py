"""Ядро текстового патча: стратегии совпадения, уникальность, идемпотентность и защита пути (V4A).

Функции чистые: нет БД и нет записи файлов, поэтому каждое правило проверяется
юнит-тестом, а `ServicePort.patch` только читает/пишет байты и логирует отказ.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

MATCH_STRATEGIES = ("exact", "ignore_indent", "normalized_ws")
DEFAULT_STRATEGY = "exact"
MAX_HUNKS = 20
MAX_MATCHES = 10_000

_HUNK_KEYS = frozenset({"old", "new", "strategy", "replace_all"})
_STRATEGY_ALIASES = {
    "exact": "exact", "literal": "exact",
    "ignore_indent": "ignore_indent", "ignore-indent": "ignore_indent", "ignore_indentation": "ignore_indent",
    "normalized_ws": "normalized_ws", "normalized-whitespace": "normalized_ws",
    "normalize_ws": "normalized_ws", "normalize_whitespace": "normalized_ws",
}


def normalize_strategy(value: str) -> str:
    """Привести имя стратегии к каноническому виду; неизвестное имя остаётся неизвестным."""
    return _STRATEGY_ALIASES.get(value, value) if isinstance(value, str) else value


class PatchError(ValueError):
    """Отказ патча с машинным кодом и числом совпадений (безопасен для модели)."""

    def __init__(self, code: str, message: str, *, count: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.count = count


@dataclass(frozen=True)
class PatchHunk:
    old: str
    new: str
    strategy: str = DEFAULT_STRATEGY
    replace_all: bool = False


@dataclass(frozen=True)
class PatchResult:
    text: str
    applied: int
    already_applied: int
    match_counts: tuple[int, ...]
    strategies: tuple[str, ...]
    replace_all_flags: tuple[bool, ...]

    def summary(self, path: str) -> str:
        strategies = ",".join(dict.fromkeys(self.strategies))
        flags = "/".join("true" if flag else "false" for flag in dict.fromkeys(self.replace_all_flags))
        return (
            f"{path}: замен {self.applied}, уже применено {self.already_applied}, "
            f"совпадения {list(self.match_counts)} (strategy={strategies}, replace_all={flags})"
        )


def validate_patch_path(root: str, path: str) -> Path:
    """V4A: отвергнуть `..`, абсолютный путь вне рабочего каталога и выход через симлинк."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise PatchError("invalid_path", "V4A: путь должен быть непустой строкой без NUL")
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if ".." in parts:
        raise PatchError("path_traversal", f"V4A: путь {path!r} содержит '..' — traversal запрещён")
    base = Path(root).resolve()
    if not base.is_dir():
        raise PatchError("workspace_missing", "V4A: рабочий каталог запуска недоступен")
    candidate = Path(path)
    resolved = candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()
    if resolved != base and base not in resolved.parents:
        raise PatchError("path_outside_workspace", f"V4A: путь {path!r} вне рабочего каталога")
    return resolved


def _newline_of(text: str) -> str:
    crlf = text.count("\r\n")
    lone_cr = text.count("\r") - crlf
    if crlf:
        return "\r\n"
    if lone_cr > 0:
        return "\r"
    return "\n"


def _canonical(text: str, strategy: str) -> tuple[str, list[int], list[int]]:
    """Каноническая форма для стратегии плюс границы каждого символа в исходном тексте."""
    if strategy == "exact":
        return text, list(range(len(text))), [index + 1 for index in range(len(text))]
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    index = 0
    size = len(text)
    line_start = True
    while index < size:
        char = text[index]
        if char == "\r" and index + 1 < size and text[index + 1] == "\n":
            out.append("\n")
            starts.append(index)
            ends.append(index + 2)
            index += 2
            line_start = True
        elif char in "\r\n":
            out.append("\n")
            starts.append(index)
            ends.append(index + 1)
            index += 1
            line_start = True
        elif strategy == "ignore_indent" and line_start and char in " \t":
            index += 1
        elif strategy == "normalized_ws" and char.isspace():
            end = index
            while end < size and text[end].isspace():
                end += 1
            out.append(" ")
            starts.append(index)
            ends.append(end)
            index = end
            line_start = False
        else:
            out.append(char)
            starts.append(index)
            ends.append(index + 1)
            index += 1
            line_start = False
    return "".join(out), starts, ends


def find_spans(text: str, needle: str, strategy: str = DEFAULT_STRATEGY) -> list[tuple[int, int]]:
    """Все непересекающиеся вхождения `needle` в `text` по заданной стратегии."""
    strategy = normalize_strategy(strategy)
    if strategy not in MATCH_STRATEGIES:
        raise PatchError("invalid_strategy", f"стратегия {strategy!r} неизвестна")
    if not needle:
        raise PatchError("empty_old", "фрагмент `old` не может быть пустым")
    canon_text, starts, ends = _canonical(text, strategy)
    canon_needle, _, _ = _canonical(needle, strategy)
    if not canon_needle:
        raise PatchError("empty_old", "фрагмент `old` пуст после нормализации")
    spans: list[tuple[int, int]] = []
    position = 0
    while len(spans) < MAX_MATCHES:
        found = canon_text.find(canon_needle, position)
        if found < 0:
            break
        start, end = starts[found], ends[found + len(canon_needle) - 1]
        if strategy == "ignore_indent":
            line_start = text.rfind("\n", 0, start) + 1
            if not text[line_start:start].strip(" \t"):
                start = line_start
        spans.append((start, end))
        position = found + len(canon_needle)
    return spans


def _line_indent(text: str, index: int) -> str:
    line_start = text.rfind("\n", 0, index) + 1
    indent: list[str] = []
    for char in text[line_start:]:
        if char not in " \t":
            break
        indent.append(char)
    return "".join(indent)


def _replacement(text: str, start: int, new: str, strategy: str) -> str:
    newline = _newline_of(text)
    value = new.replace("\r\n", "\n").replace("\r", "\n")
    if newline != "\n":
        value = value.replace("\n", newline)
    if strategy == "ignore_indent":
        indent = _line_indent(text, start)
        if indent:
            value = newline.join(
                indent + line.lstrip(" \t") if line.strip() else line for line in value.split(newline)
            )
    return value


def _coerce_hunk(item: object, number: int, strategy: str, replace_all: bool) -> PatchHunk:
    if isinstance(item, PatchHunk):
        data = {"old": item.old, "new": item.new, "strategy": item.strategy, "replace_all": item.replace_all}
    elif isinstance(item, dict):
        data = dict(item)
    else:
        raise PatchError("invalid_hunk", f"Замена #{number}: нужен объект с old и new")
    keys = set(data)
    if not {"old", "new"} <= keys or keys - _HUNK_KEYS:
        raise PatchError("invalid_hunk", f"Замена #{number}: нужны поля old и new (плюс strategy/replace_all)")
    old, new = data["old"], data["new"]
    if not isinstance(old, str) or not old:
        raise PatchError("empty_old", f"Замена #{number}: `old` должен быть непустой строкой")
    if not isinstance(new, str):
        raise PatchError("invalid_hunk", f"Замена #{number}: `new` должен быть строкой")
    hunk_strategy = normalize_strategy(data.get("strategy", strategy))
    if hunk_strategy not in MATCH_STRATEGIES:
        raise PatchError("invalid_strategy", f"Замена #{number}: неизвестная стратегия {hunk_strategy!r}")
    hunk_replace_all = data.get("replace_all", replace_all)
    if not isinstance(hunk_replace_all, bool):
        raise PatchError("invalid_hunk", f"Замена #{number}: replace_all должен быть true или false")
    return PatchHunk(old, new, hunk_strategy, hunk_replace_all)


def apply_patch(
    text: str, hunks: object, *, strategy: str = DEFAULT_STRATEGY, replace_all: bool = False
) -> PatchResult:
    """Применить замены в памяти: при любом отказе исходный текст остаётся нетронутым."""
    strategy = normalize_strategy(strategy)
    if strategy not in MATCH_STRATEGIES:
        raise PatchError("invalid_strategy", f"неизвестная стратегия {strategy!r}")
    if not isinstance(hunks, (list, tuple)) or not 1 <= len(hunks) <= MAX_HUNKS:
        raise PatchError("invalid_hunks", f"hunks: список из 1–{MAX_HUNKS} замен")
    current = text
    applied = 0
    already = 0
    counts: list[int] = []
    strategies: list[str] = []
    flags: list[bool] = []
    for number, raw in enumerate(hunks, 1):
        hunk = _coerce_hunk(raw, number, strategy, replace_all)
        strategies.append(hunk.strategy)
        flags.append(hunk.replace_all)
        spans = find_spans(current, hunk.old, hunk.strategy)
        if not spans:
            identifiable = bool(hunk.new) and any(char.isalnum() for char in hunk.new)
            new_spans = find_spans(current, hunk.new, hunk.strategy) if identifiable else []
            if new_spans:
                already += 1
                counts.append(0)
                continue
            raise PatchError(
                "no_match",
                f"Замена #{number}: `old` не найден (стратегия {hunk.strategy}), файл не изменён.",
            )
        counts.append(len(spans))
        if len(spans) > 1 and not hunk.replace_all:
            raise PatchError(
                "ambiguous_match",
                f"Замена #{number}: совпадений {len(spans)} — не уникально; "
                "уточни `old` или поставь replace_all: true, файл не изменён.",
                count=len(spans),
            )
        source = current
        pieces = [
            (start, end, _replacement(source, start, hunk.new, hunk.strategy))
            for start, end in (spans if hunk.replace_all else spans[:1])
        ]
        for start, end, value in reversed(pieces):
            current = current[:start] + value + current[end:]
        applied += 1
    return PatchResult(current, applied, already, tuple(counts), tuple(strategies), tuple(flags))
