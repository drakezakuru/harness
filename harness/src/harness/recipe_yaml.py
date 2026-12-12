"""S134-09: bounded, data-only recipe YAML subset, plus strict JSON documents."""

from __future__ import annotations

import json
import math
import re
from typing import Any

MAX_BYTES = 256 * 1024
MAX_DEPTH = 16
MAX_KEY = 128
_JSON = json.JSONDecoder()
_JSON_COLON = re.compile(r"\s*:")
_BAD_TEXT = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
_PAIR = re.compile(r"""([^\s:'"[\]{},]+|'(?:[^']|'')*'|"(?:[^"\\]|\\.)*") *:(?: +|$)""")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_LITERAL = {"true": True, "false": False, "null": None, "~": None}


class RecipeYamlError(ValueError):
    """Never include file contents in diagnostics."""

    code = "recipe_yaml_unsupported"

    def __init__(self, line: int) -> None:
        self.line = line
        super().__init__(f"{self.code}: строка {line}")


def _key(key: str, seen: dict | set, line: int) -> None:
    if not key or len(key) > MAX_KEY or key == "<<" or key in seen or _BAD_TEXT.search(key):
        raise RecipeYamlError(line)


def _json(text: str, line: int, depth: int = 0, *, inline: bool = False) -> Any:
    # Scan delimiters outside strings *before* invoking the recursive decoder.
    # Maintain object-local keys to report the duplicate's line, even for \u escapes.
    stack: list[set[str] | None] = []
    i = 0
    try:
        while i < len(text):
            c = text[i]
            if c == '"':
                value, i = _JSON.raw_decode(text, i)
                if _BAD_TEXT.search(value):
                    raise RecipeYamlError(line)
                if stack and stack[-1] is not None and _JSON_COLON.match(text, i):
                    _key(value, stack[-1], line)
                    stack[-1].add(value)
                continue
            if c in "[{":
                if (inline and c == "{") or depth + len(stack) >= MAX_DEPTH:
                    raise RecipeYamlError(line)
                stack.append(set() if c == "{" else None)
            elif c in "]}":
                if not stack:
                    raise RecipeYamlError(line)
                stack.pop()
            elif c == "\n":
                line += 1
            i += 1

        def finite(number: str) -> float:
            result = float(number)
            if not math.isfinite(result):
                raise ValueError
            return result

        return json.loads(text, parse_float=finite, parse_constant=finite)
    except RecipeYamlError:
        raise
    except json.JSONDecodeError as exc:
        raise RecipeYamlError(exc.lineno if not inline else line) from None
    except (ValueError, RecursionError):
        raise RecipeYamlError(line) from None


def _uncomment(text: str) -> str:
    quote = ""
    escaped = False
    for i, c in enumerate(text):
        if escaped:
            escaped = False
        elif quote:
            if c == "\\" and quote == '"':
                escaped = True
            elif c == quote:
                quote = ""
        elif c in "'\"" and (not i or text[i - 1] in " [,'"):
            quote = c
        elif c == "#" and (not i or text[i - 1].isspace()):
            return text[:i].rstrip()
    return text.rstrip()


def _scalar(text: str, line: int, depth: int) -> Any:
    if text[0] in '"[' or _NUMBER.fullmatch(text):
        return _json(text, line, depth, inline=True)
    if text.startswith("'"):
        if not re.fullmatch(r"'(?:[^']|'')*'", text):
            raise RecipeYamlError(line)
        return text[1:-1].replace("''", "'")
    if (text[0] in "!&*%|>{}]@`," or text in ("-", "?", "---", "...")
            or text.startswith(("- ", "? ", ": ", "--- ", "... ")) or ": " in text or text.endswith(":")):
        raise RecipeYamlError(line)
    return _LITERAL.get(text, text)


class _Parser:
    def __init__(self, text: str) -> None:
        self.lines = text.split("\n")
        self.i = 0

    def peek(self) -> tuple[int, str]:
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            indent = len(raw) - len(raw.lstrip(" "))
            if "\t" in raw:
                raise RecipeYamlError(self.i + 1)
            value = _uncomment(raw[indent:])
            if value:
                return indent, value
            self.i += 1
        return -1, ""

    def block_text(self, indent: int, folded: bool) -> str:
        content: list[str] = []
        margin = 0
        while self.i < len(self.lines):
            raw = self.lines[self.i]
            if raw.strip():
                spaces = len(raw) - len(raw.lstrip(" "))
                if spaces <= indent:
                    break
                margin = margin or spaces
                if spaces < margin:
                    raise RecipeYamlError(self.i + 1)
            content.append(raw[margin:] if raw.strip() else "")
            self.i += 1
        while content and not content[-1]:
            content.pop()
        if not content:
            return ""
        if folded:
            # Fold ordinary adjacent lines, preserve paragraphs and extra indentation.
            parts = []
            for index, value in enumerate(content):
                prev = content[index - 1] if index else ""
                if index:
                    if prev and value and not prev.startswith(" ") and not value.startswith(" "):
                        parts.append(" ")
                    elif not (prev and not value and not prev.startswith(" ")):
                        parts.append("\n")
                parts.append(value)
            return "".join(parts) + "\n"
        return "\n".join(content) + "\n"

    def block(self, indent: int, depth: int) -> dict | list:
        if depth > MAX_DEPTH:
            raise RecipeYamlError(self.i + 1)
        result: dict[str, Any] = {}
        items = []
        while True:
            size, value = self.peek()
            if size < indent:
                return items if items else result
            line = self.i + 1
            sequence = value == "-" or value.startswith("- ")
            if size != indent or (items and not sequence) or (result and sequence):
                raise RecipeYamlError(line)
            if sequence:
                tail = value[1:].lstrip()
                if _PAIR.match(tail) or tail == "-" or tail.startswith("- "):
                    # Expand '- name: ...' into the first row of a nested block.
                    offset = indent + len(value) - len(tail)
                    self.lines[self.i] = " " * offset + tail
                    items.append(self.block(offset, depth + 1))
                    continue
            else:
                pair = _PAIR.match(value)
                if not pair:
                    raise RecipeYamlError(line)
                key = _scalar(pair[1], line, depth)
                if not isinstance(key, str):
                    raise RecipeYamlError(line)
                _key(key, result, line)
                tail = value[pair.end():]
            self.i += 1
            if not tail:
                child, _ = self.peek()
                parsed = self.block(child, depth + 1) if child > indent else None
            elif tail in ("|", ">"):
                parsed = self.block_text(indent, folded=tail == ">")
            else:
                parsed = _scalar(tail, line, depth)
            if sequence:
                items.append(parsed)
            else:
                result[key] = parsed


def loads(source: bytes | str) -> Any:
    """Decode one UTF-8 document. No constructors, tags, references or YAML flow maps."""
    try:
        if len(source) > MAX_BYTES or (isinstance(source, str) and len(source.encode()) > MAX_BYTES):
            raise RecipeYamlError(1)
        text = source.decode("utf-8") if isinstance(source, bytes) else source
    except UnicodeError as exc:
        newline = b"\n" if isinstance(source, bytes) else "\n"
        raise RecipeYamlError(source.count(newline, 0, exc.start) + 1) from None
    text = text.replace("\r\n", "\n")
    if bad := _BAD_TEXT.search(text):
        raise RecipeYamlError(text.count("\n", 0, bad.start()) + 1)
    if text.lstrip().startswith(("{", "[")):
        return _json(text, 1)
    parser = _Parser(text)
    indent, _ = parser.peek()
    if indent != 0:
        raise RecipeYamlError(parser.i + 1 if indent > 0 else 1)
    return parser.block(0, 1)
