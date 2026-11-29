"""Разбор и сериализация YAML-наборов скиллов.

Используется безопасное подмножество YAML без внешних зависимостей: mappings,
block/flow sequences, block scalars (`|`, `>`), кавычки, булевы и null. Этого
достаточно для схемы набора и делает формат воспроизводимым в любом venv.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any

from .models import SkillLoadError, SkillSet

_INT_RE = re.compile(r"^-?\d+$")
_LIST_KEYS = ("conflicts_with",)
_SCALAR_KEYS = ("slug", "version", "origin", "instructions")
_BOOL_KEYS = ("disabled",)
_ALL_KEYS = frozenset({*_LIST_KEYS, *_SCALAR_KEYS, *_BOOL_KEYS, "applies"})
_SCOPE_KEYS = ("swarms", "models", "tools")


def _strip_comment(text: str) -> str:
    quote: str | None = None
    for index, char in enumerate(text):
        if quote:
            if char == quote and not (quote == '"' and index > 0 and text[index - 1] == "\\"):
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index].rstrip()
    return text.rstrip()


def _split_key_value(text: str) -> tuple[str, str] | None:
    quote: str | None = None
    depth = 0
    for index, char in enumerate(text):
        if quote:
            if char == quote and not (quote == '"' and index > 0 and text[index - 1] == "\\"):
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == ":" and depth == 0 and (index + 1 == len(text) or text[index + 1].isspace()):
            return text[:index].strip(), text[index + 1 :].strip()
    return None


def _parse_scalar(token: str) -> Any:
    token = token.strip()
    if token.startswith('"'):
        try:
            return json.loads(token)
        except (ValueError, TypeError):
            return token.strip('"')
    if token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("''", "'")
    if token in ("", "null", "~", "Null", "NULL"):
        return None
    if token.lower() == "true":
        return True
    if token.lower() == "false":
        return False
    if _INT_RE.fullmatch(token):
        return int(token)
    return token


def _split_flow_items(token: str) -> list[str]:
    items: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    for char in token:
        if quote:
            buffer.append(char)
            if char == quote and not (quote == '"' and len(buffer) > 1 and buffer[-2] == "\\"):
                quote = None
            continue
        if char in ('"', "'"):
            quote = char
            buffer.append(char)
        elif char == ",":
            items.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
    if buffer or items:
        items.append("".join(buffer).strip())
    return items


def _parse_flow_list(token: str) -> list[Any]:
    token = token.strip()
    if not (token.startswith("[") and token.endswith("]")):
        return [] if token == "" else [_parse_scalar(token)]
    inner = token[1:-1].strip()
    if not inner:
        return []
    return [_parse_scalar(item) for item in _split_flow_items(inner) if item != ""]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_sequence(lines: list[str], start: int, level: int) -> tuple[list[str], int]:
    values: list[str] = []
    index = start
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if _indent(line) < level or not stripped.startswith("- "):
            break
        values.append(str(_parse_scalar(_strip_comment(stripped[2:].strip()))))
        index += 1
    return values, index


def _parse_mapping(lines: list[str], start: int, level: int) -> tuple[dict[str, Any], int]:
    result: dict[str, Any] = {}
    index = start
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if _indent(line) < level:
            break
        if _indent(line) > level:
            raise SkillLoadError(f"unexpected indentation: {stripped!r}")
        pair = _split_key_value(stripped)
        if pair is None:
            raise SkillLoadError(f"expected key: value, got {stripped!r}")
        key, value = pair
        if key not in _SCOPE_KEYS:
            raise SkillLoadError(f"unknown scope key: {key!r}")
        if value:
            result[key] = [str(item) for item in _parse_flow_list(value)]
            index += 1
            continue
        nested, index = _parse_sequence(lines, index + 1, level + 2)
        if nested:
            result[key] = nested
    return result, index


def _parse_block_scalar(
    lines: list[str], start: int, parent_level: int, header: str
) -> tuple[str, int]:
    style = header[0]
    chomp = header[1:2] if len(header) > 1 else ""
    body: list[str] = []
    index = start
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if stripped and _indent(line) <= parent_level:
            break
        body.append(line)
        index += 1
    while body and not body[-1].strip():
        body.pop()
    if not body:
        return "", index
    block_level = min(_indent(line) for line in body if line.strip())
    dedented = [line[block_level:] if line.strip() else "" for line in body]
    if style == "|":
        text = "\n".join(dedented)
    else:
        parts: list[str] = []
        for line in dedented:
            if line == "":
                parts.append("\n")
            elif parts and parts[-1] == " ":
                parts[-1] = line
            elif parts and parts[-1] != "\n":
                parts.append(" ")
                parts.append(line)
            else:
                parts.append(line)
        text = "".join(parts)
    if chomp == "-":
        text = text.rstrip("\n")
    else:
        text = text.rstrip("\n") + "\n"
    return text, index


def load_skill_set(text: str) -> SkillSet:
    """Разбирает один YAML-документ в `SkillSet`."""
    lines = text.splitlines()
    data: dict[str, Any] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            index += 1
            continue
        if _indent(line) != 0:
            raise SkillLoadError(f"unexpected indentation: {stripped!r}")
        pair = _split_key_value(stripped)
        if pair is None:
            raise SkillLoadError(f"expected key: value, got {stripped!r}")
        key, value = pair
        if key not in _ALL_KEYS:
            raise SkillLoadError(f"unknown key: {key!r}")
        if key == "applies":
            if value:
                raise SkillLoadError("applies must be a mapping")
            scope, index = _parse_mapping(lines, index + 1, 2)
            data[key] = scope
            continue
        if key in _BOOL_KEYS:
            data[key] = _parse_scalar(value) if value else False
            index += 1
            continue
        if key in _LIST_KEYS:
            if value:
                data[key] = _parse_flow_list(value)
                index += 1
            else:
                values, index = _parse_sequence(lines, index + 1, 2)
                data[key] = values
            continue
        if key in _SCALAR_KEYS and value.startswith(("|", ">")):
            parsed, index = _parse_block_scalar(lines, index + 1, 0, value)
            data[key] = parsed
            continue
        data[key] = _parse_scalar(value) if value else None
        index += 1

    for key in _SCALAR_KEYS:
        if key in data and data[key] is not None:
            data[key] = str(data[key])
    try:
        return SkillSet.model_validate(data)
    except Exception as exc:
        raise SkillLoadError(str(exc)) from exc


def load_skill_sets(text: str) -> list[SkillSet]:
    """Разбирает несколько документов, разделённых `---`."""
    documents: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.strip() == "---":
            if any(item.strip() for item in current):
                documents.append("\n".join(current))
            current = []
        else:
            current.append(line)
    if any(item.strip() for item in current):
        documents.append("\n".join(current))
    return [load_skill_set(document) for document in documents]


def _quote(value: str) -> str:
    if value == "" or any(char in value for char in ":#[]{},&*!|>'\"%@`"):
        return json.dumps(value, ensure_ascii=False)
    if value != value.strip() or "\n" in value:
        return json.dumps(value, ensure_ascii=False)
    lowered = value.lower()
    if lowered in ("true", "false", "null", "~") or _INT_RE.fullmatch(value):
        return json.dumps(value, ensure_ascii=False)
    return value


def dump_skill_set(skill: SkillSet) -> str:
    """Сериализует набор в канонический YAML (стабильный порядок ключей)."""
    scope = skill.applies
    lines = [
        f"slug: {_quote(skill.slug)}",
        f"version: {_quote(skill.version)}",
        "applies:",
    ]
    for key in _SCOPE_KEYS:
        values = getattr(scope, key)
        rendered = "[" + ", ".join(_quote(item) for item in values) + "]" if values else "[]"
        lines.append(f"  {key}: {rendered}")
    lines.append(f"disabled: {'true' if skill.disabled else 'false'}")
    conflicts = "[" + ", ".join(_quote(item) for item in skill.conflicts_with) + "]" if skill.conflicts_with else "[]"
    lines.append(f"conflicts_with: {conflicts}")
    lines.append(f"origin: {_quote(skill.origin) if skill.origin is not None else 'null'}")
    indented = "\n".join(f"  {line}" if line else "" for line in skill.instructions.splitlines())
    lines.append("instructions: |-")
    lines.append(indented)
    return "\n".join(lines) + "\n"


def iter_skill_sets(texts: Iterable[str]) -> list[SkillSet]:
    result: list[SkillSet] = []
    for text in texts:
        result.extend(load_skill_sets(text))
    return result
