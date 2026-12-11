"""Строгая проверка tar-архива скилла для мультифайловых скиллов (S137-12).

Архив — недоверенные данные: он разбирается и проверяется целиком в памяти, до какой-либо
записи на диск. Механика проверки (один корень, только обычные файлы и каталоги, запрет
symlink/hardlink/`..`/дублей, YAML без eval, `name` = id) — kilocode
`packages/opencode/src/kilocode/marketplace/skill-archive.ts` (MIT); код наш, только stdlib.

Контракт архива:

* ровно один корневой каталог, его имя равно id скилла; внутри обязателен ``SKILL.md``;
* типы членов — только обычный файл и каталог: symlink, hardlink, sparse, device, fifo
  и спец-заголовки отклоняются;
* путь — относительный, без ``..`` и ``.``, обратных слэшей, ``:`` (NTFS ADS), управляющих
  и форматирующих символов, имён Windows (``CON``, ``NUL``, ``COM1``…), хвостовых точек и
  пробелов; без скрытых (``.``-префикс), секретных и VCS/конфиг компонентов (канонический
  ``secret_paths``); без дублей и коллизий (casefold/NFKC);
* лимиты структурные — число членов, размер одного файла, суммарный размер. Это механика
  против tar-bomb, а не бюджет по токенам (A20);
* frontmatter ``SKILL.md`` разбирается строгим подмножеством YAML: без тегов, якорей,
  алиасов, конструкторов и неявного приведения типов. Парсер умеет только ``ключ: значение``,
  списки и block-скаляры — исполнимого в нём нет ничего;
* ``name`` в frontmatter обязан совпадать с id, ``description`` — непустая строка.

Права, владелец и время из архива не переносятся: файлы пишет установщик с фиксированными правами.
"""

from __future__ import annotations

import io
import os
import re
import stat
import tarfile
import unicodedata
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.secret_paths import is_secret_path, is_vcs_or_config_path

SKILL_FILE = "SKILL.md"
MAX_ARCHIVE_BYTES = 4 * 1024 * 1024   # входной архив (сжатый или нет)
MAX_TOTAL_BYTES = 8 * 1024 * 1024     # суммарный размер распакованных файлов
MAX_MEMBER_BYTES = 2 * 1024 * 1024    # один файл скилла
MAX_MEMBERS = 256
MAX_COMPONENT_CHARS = 255
MAX_FRONTMATTER_BYTES = 64 * 1024
MAX_FRONTMATTER_KEYS = 64
MAX_SEQUENCE_ITEMS = 64
MAX_SCALAR_CHARS = 16 * 1024

ARCHIVE_SUFFIXES: tuple[str, ...] = (".tar", ".tar.gz", ".tgz")
_GZIP_MAGIC = b"\x1f\x8b"

_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_KEY = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
_BLOCK_HEADER = re.compile(r"[|>][0-9]?[+-]?")
_HEX_ESCAPE = re.compile(r"\\(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})")
_SIMPLE_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "0": "\0"}
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", *(f"COM{digit}" for digit in "123456789"),
     *(f"LPT{digit}" for digit in "123456789")}
)
_INVALID_CHARS = frozenset('\\:<>|"?*')
_FORBIDDEN_START = frozenset("!&*{}[],?|>%@`'")
_SPECIAL_TYPES: dict[bytes, str] = {
    tarfile.SYMTYPE: "symlink",
    tarfile.LNKTYPE: "hardlink",
    tarfile.CHRTYPE: "char-device",
    tarfile.BLKTYPE: "block-device",
    tarfile.FIFOTYPE: "fifo",
    tarfile.CONTTYPE: "continued-file",
    tarfile.GNUTYPE_SPARSE: "sparse-file",
}


class SkillArchiveError(ValueError):
    """Архив скилла не прошёл строгую проверку. Код — короткий идентификатор причины."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class FrontmatterError(SkillArchiveError):
    """Frontmatter не разбирается строгим подмножеством YAML."""


def _clean(text: str, limit: int = 120) -> str:
    """Строка из недоверенного архива для сообщения об ошибке: без управляющих, ограничена."""
    squashed = "".join(
        ch if ch.isprintable() and not unicodedata.category(ch).startswith("C") else "?" for ch in text
    )
    return squashed if len(squashed) <= limit else squashed[: limit - 1] + "…"


def _reject(code: str, detail: str) -> None:
    raise SkillArchiveError(code, _clean(detail))


# --- frontmatter: строгое подмножество YAML, ничего исполняемого ---

def _frontmatter_error(message: str, line: str = "") -> None:
    where = f" (строка: {_clean(line, 80)!r})" if line else ""
    raise FrontmatterError("frontmatter", f"{message}{where}")


def _has_control(text: str) -> bool:
    return any(unicodedata.category(ch) in ("Cc", "Cf") and ch != "\t" for ch in text)


def _check_scalar(text: str, line: str, *, allow_newline: bool = False) -> str:
    if not allow_newline and _has_control(text):
        _frontmatter_error("управляющие и форматирующие символы в значении не допускаются", line)
    if allow_newline and any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in "\t\n" for ch in text):
        _frontmatter_error("управляющие и форматирующие символы в значении не допускаются", line)
    if len(text) > MAX_SCALAR_CHARS:
        _frontmatter_error(f"значение длиннее {MAX_SCALAR_CHARS} символов", line)
    return text


def _double_quoted(text: str, line: str) -> tuple[str, str]:
    """`"…"` до закрывающей кавычки; возвращает (значение, остаток строки)."""
    out: list[str] = []
    index = 1
    while index < len(text):
        ch = text[index]
        if ch == '"':
            return _check_scalar("".join(out), line), text[index + 1:]
        if ch != "\\":
            out.append(ch)
            index += 1
            continue
        escape = _HEX_ESCAPE.match(text, index)
        if escape is not None:
            out.append(chr(int(escape.group(0)[2:], 16)))
            index = escape.end()
            continue
        simple = _SIMPLE_ESCAPES.get(text[index + 1:index + 2])
        if simple is None:
            _frontmatter_error("неподдерживаемая экранирующая последовательность в кавычках", line)
        out.append(simple)
        index += 2
    _frontmatter_error("незакрытая двойная кавычка", line)
    raise AssertionError("unreachable")


def _single_quoted(text: str, line: str) -> tuple[str, str]:
    """`'…'` (внутри `''` — апостроф); возвращает (значение, остаток строки)."""
    out: list[str] = []
    index = 1
    while index < len(text):
        ch = text[index]
        if ch == "'":
            if text[index + 1:index + 2] == "'":
                out.append("'")
                index += 2
                continue
            return _check_scalar("".join(out), line), text[index + 1:]
        out.append(ch)
        index += 1
    _frontmatter_error("незакрытая одинарная кавычка", line)
    raise AssertionError("unreachable")


def _trailing(rest: str, line: str) -> None:
    rest = rest.strip()
    if rest and not rest.startswith("#"):
        _frontmatter_error("после значения ожидался конец строки или комментарий", line)


def _strip_comment_plain(text: str) -> str:
    """Plain-скаляр: комментарий — ` #` (пробел и `#`)."""
    index = text.find(" #")
    return (text if index < 0 else text[:index]).rstrip()


def _scalar(text: str, line: str) -> str:
    """Один скаляр из начала строки: plain, '…' или "…"."""
    text = text.strip()
    if text.startswith('"'):
        value, rest = _double_quoted(text, line)
    elif text.startswith("'"):
        value, rest = _single_quoted(text, line)
    else:
        value, rest = _strip_comment_plain(text), ""
        if not value:
            _frontmatter_error("пустое значение", line)
        if value[0] in _FORBIDDEN_START:
            _frontmatter_error("теги, якоря, алиасы и flow-структуры не поддерживаются", line)
        if ": " in value or value.endswith(":"):
            _frontmatter_error("двоеточие внутри простого значения; заключите значение в кавычки", line)
    _trailing(rest, line)
    return _check_scalar(value, line)


def _flow_sequence(text: str, line: str) -> list[str]:
    """`[a, b, "c d"]`: только скаляры через запятую, без вложенных структур."""
    inner = text[1:]
    items: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    index = 0
    tail = ""
    while index < len(inner):
        ch = inner[index]
        if quote is None and ch in "\"'":
            quote = ch
            buffer.append(ch)
        elif quote == '"' and ch == "\\":
            buffer.extend(inner[index:index + 2])
            index += 2
            continue
        elif quote is not None and ch == quote:
            if quote == "'" and inner[index + 1:index + 2] == "'":
                buffer.append("'")
                index += 2
                continue
            quote = None
            buffer.append(ch)
        elif quote is not None:
            buffer.append(ch)
        elif ch == "]":
            tail = inner[index + 1:]
            break
        elif ch == ",":
            items.append("".join(buffer))
            buffer = []
        else:
            buffer.append(ch)
        index += 1
    else:
        _frontmatter_error("незакрытый список `[...]`", line)
    _trailing(tail, line)
    items.append("".join(buffer))
    out: list[str] = []
    for piece in items:
        piece = piece.strip()
        if not piece:
            if len(items) == 1:
                continue
            _frontmatter_error("пустой элемент списка", line)
        if piece[0] not in "\"'" and any(mark in piece for mark in "[]{}"):
            _frontmatter_error("вложенные flow-структуры не поддерживаются", line)
        out.append(_scalar(piece, line))
        if len(out) > MAX_SEQUENCE_ITEMS:
            _frontmatter_error(f"в списке больше {MAX_SEQUENCE_ITEMS} элементов", line)
    return out


def _block_scalar(lines: list[str], start: int, header: str, line: str) -> tuple[str, int]:
    """`|` / `>` с необязательными индикаторами: текст — только более indented-строки."""
    head = _strip_comment_plain(header)
    if _BLOCK_HEADER.fullmatch(head) is None:
        _frontmatter_error("неподдерживаемый заголовок block-скаляра", line)
    folded = header[0] == ">"
    chomp = "-" if "-" in head else ("+" if "+" in head else "")
    collected: list[str] = []
    index = start
    while index < len(lines) and (not lines[index].strip() or lines[index][0] == " "):
        collected.append(lines[index])
        index += 1
    while collected and not collected[0].strip():
        collected.pop(0)
    while chomp != "+" and collected and not collected[-1].strip():
        collected.pop()
    if not collected:
        return "", index
    indent = len(collected[0]) - len(collected[0].lstrip(" "))
    if indent < 1:
        _frontmatter_error("у block-скаляра нет отступа", line)
    body: list[str] = []
    for raw in collected:
        text_line = raw.lstrip(" ")
        if not text_line:
            body.append("")
            continue
        if len(raw) - len(text_line) < indent:
            _frontmatter_error("строка block-скаляра выходит за отступ", raw)
        text_line = raw[indent:]
        if _has_control(text_line):
            _frontmatter_error("управляющие и форматирующие символы не допускаются", raw)
        if folded and text_line.startswith(" "):
            _frontmatter_error("более indented-строки в свёрнутом скаляре не поддерживаются", raw)
        body.append(text_line)
    if folded:
        parts: list[str] = []
        current: list[str] = []
        for item in body:
            if item == "":
                if current:
                    parts.append(" ".join(current))
                    current = []
            else:
                current.append(item)
        if current:
            parts.append(" ".join(current))
        text = "\n".join(parts)
    else:
        text = "\n".join(body)
    if chomp != "-" and text:
        text += "\n"
    return _check_scalar(text, line, allow_newline=True), index


def _block_sequence(lines: list[str], start: int, line: str) -> tuple[list[str], int]:
    """`- значение` на следующих строках, одинаковый отступ."""
    items: list[str] = []
    indent: int | None = None
    index = start
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if not raw.startswith(" "):
            break
        current = len(raw) - len(raw.lstrip(" "))
        if indent is None:
            indent = current
        if current != indent or not stripped.startswith("-"):
            _frontmatter_error("вложенные отображения не поддерживаются; допустим только список `- значение`", raw)
        item = stripped[1:].strip()
        if item.startswith("-"):
            _frontmatter_error("вложенные списки не поддерживаются", raw)
        items.append(_scalar(item, raw))
        if len(items) > MAX_SEQUENCE_ITEMS:
            _frontmatter_error(f"в списке больше {MAX_SEQUENCE_ITEMS} элементов", raw)
        index += 1
    return items, index


def _parse_mapping(lines: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        if line != line.lstrip(" ") or "\t" in line[: len(line) - len(line.lstrip())]:
            _frontmatter_error("ожидается `ключ: значение` без отступа; вложенные отображения не поддерживаются", line)
        if _has_control(line):
            _frontmatter_error("управляющие и форматирующие символы не допускаются", line)
        if stripped[0] in "-?&*!%@`":
            _frontmatter_error("теги, якоря, алиасы и сложные ключи не поддерживаются", line)
        key, separator, rest = line.partition(":")
        if not separator or not _KEY.fullmatch(key):
            _frontmatter_error("ожидается `ключ: значение`", line)
        if key in out:
            _frontmatter_error(f"повтор ключа {key}", line)
        if len(out) >= MAX_FRONTMATTER_KEYS:
            _frontmatter_error(f"больше {MAX_FRONTMATTER_KEYS} ключей", line)
        value = rest.strip()
        index += 1
        if value.startswith("["):
            parsed: Any = _flow_sequence(value, line)
        elif value[:1] in ("|", ">"):
            parsed, index = _block_scalar(lines, index, value, line)
        elif not value or value.startswith("#"):
            parsed, index = _block_sequence(lines, index, line)
            if not parsed:
                parsed = ""
        else:
            parsed = _scalar(value, line)
        out[key] = parsed
    return out


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Frontmatter ``---``…``---`` как строгое подмножественный YAML (значения — строки и списки строк).

    Без frontmatter — пустой словарь. Неизвестная синтаксическая конструкция — ошибка
    (fail-closed): теги ``!x``/``!!python/...``, якоря, алиасы, вложенные отображения,
    второй документ. Конструкторов типов нет, поэтому «исполнить» что-либо из YAML невозможно.
    """
    body = text[1:] if text.startswith("\ufeff") else text
    if "\r" in body:
        body = body.replace("\r\n", "\n")
        if "\r" in body:
            _frontmatter_error("одиночный `\\r` в тексте")
    lines = body.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    end: int | None = None
    for number in range(1, len(lines)):
        marker = lines[number].strip()
        if marker == "---":
            end = number
            break
        if marker == "..." or marker.startswith("--- "):
            _frontmatter_error("маркер конца/начала документа не поддерживается; закройте frontmatter строкой `---`")
    if end is None:
        _frontmatter_error("frontmatter не закрыт строкой `---`")
    assert end is not None
    block = lines[1:end]
    if len("\n".join(block).encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        _frontmatter_error(f"frontmatter больше {MAX_FRONTMATTER_BYTES} байт")
    return _parse_mapping(block)


def skill_meta(text: str, slug: str, *, required: bool) -> tuple[str, tuple[str, ...]]:
    """Идентичность скилла: `name` = id. Возвращает (description, tags).

    ``required=True`` (архив): frontmatter обязателен, ``description`` непустая.
    ``required=False`` (одиночный ``SKILL.md``): frontmatter необязателен, но объявленный
    ``name`` обязан совпасть с id.
    """
    try:
        meta = parse_frontmatter(text)
    except FrontmatterError as exc:
        raise SkillArchiveError(exc.code, f"{slug}/SKILL.md: {exc}") from exc
    name = meta.get("name")
    if name is None:
        if required:
            _reject("name_missing", f"{slug}/SKILL.md: в frontmatter нет `name`")
        return "", ()
    if not isinstance(name, str) or name != slug:
        _reject("name_mismatch", f"{slug}/SKILL.md: `name` = {_clean(str(name), 80)!r}, ожидалось {slug!r}")
    description = meta.get("description", "")
    if not isinstance(description, str):
        _reject("description_type", f"{slug}/SKILL.md: `description` должен быть строкой")
    description = description.strip()
    if required and not description:
        _reject("description_missing", f"{slug}/SKILL.md: пустая `description`")
    tags = meta.get("tags", [])
    if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
        _reject("tags_type", f"{slug}/SKILL.md: `tags` должен быть списком непустых строк")
    return description, tuple(tag.strip() for tag in tags)


# --- путь внутри архива ---

def check_component(component: str) -> str:
    """Один компонент пути (имя файла/каталога скилла). Возвращает ключ NFKC+casefold для коллизий."""
    if not component or len(component) > MAX_COMPONENT_CHARS:
        _reject("path_length", f"имя пустое или длиннее {MAX_COMPONENT_CHARS} символов")
    for ch in component:
        if ch in _INVALID_CHARS or unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
            _reject("path_char", component)
    if component.startswith(".") or component.endswith((" ", ".")):
        _reject("path_hidden", component)
    normalized = unicodedata.normalize("NFKC", component)
    if normalized != component:
        for ch in normalized:
            if ch in _INVALID_CHARS or unicodedata.category(ch) in ("Cc", "Cf", "Cs"):
                _reject("path_char", component)
        if normalized.startswith(".") or normalized.endswith((" ", ".")):
            _reject("path_hidden", component)
    if normalized.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        _reject("path_windows", component)
    try:
        if is_secret_path(component) or is_vcs_or_config_path(component):
            _reject("path_forbidden", component)
    except ValueError as exc:  # битовый путь из недоверенного архива — fail-closed
        if isinstance(exc, SkillArchiveError):
            raise
        _reject("path_char", component)
    return normalized.casefold()


# --- проверка архива ---

@dataclass(frozen=True)
class SkillArchive:
    """Проверенный архив: только разрешённые файлы с относительными путями внутри каталога скилла."""

    name: str
    description: str
    tags: tuple[str, ...]
    files: Mapping[str, bytes]

    @property
    def file_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.files))


def _check_member(
    member: tarfile.TarInfo, slug: str, files: Mapping[str, bytes], dirs: set[str], keys: dict[str, str],
) -> str:
    """Проверить один член архива; возвращает путь внутри каталога скилла (пусто — сам корень)."""
    shown = _clean(member.name)
    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
        special = _SPECIAL_TYPES.get(member.type, "special-member")
        _reject("member_type", f"{shown}: тип члена запрещён ({special})")
    if member.sparse is not None or (not member.isdir() and member.linkname):
        _reject("member_sparse", f"{shown}: sparse-файл или linkname запрещены")
    if any(header.startswith("GNU.sparse") for header in member.pax_headers):
        _reject("member_sparse", f"{shown}: GNU.sparse-заголовок pax запрещён")
    parts = member.name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _reject("path_traversal", f"{shown}: абсолютный путь, `..` или пустой компонент")
    if parts[0] != slug:
        _reject("single_root", f"{shown}: путь вне единственного корневого каталога {slug!r}")
    if len(parts) == 1:
        if not member.isdir():
            _reject("single_root", f"{shown}: файл на верхнем уровне архива")
        return ""
    rel = "/".join(parts[1:])
    folded = "/".join(check_component(component) for component in parts[1:])
    for depth in range(2, len(parts)):
        parent = "/".join(parts[1:depth])
        if parent in files:
            _reject("path_conflict", f"{shown}: родитель {parent} — файл")
    if rel in files or rel in dirs:
        _reject("duplicate_path", shown)
    if folded in keys and keys[folded] != rel:
        _reject("path_collision", f"{shown}: коллизия имён с {keys[folded]!r}")
    keys[folded] = rel
    if member.isdir():
        dirs.add(rel)
    return rel


def validate_skill_archive(data: bytes, slug: str) -> SkillArchive:
    """Строго проверить tar-архив скилла в памяти и вернуть его файлы. Никакой записи на диск."""
    if not _SLUG.fullmatch(slug) or ".." in slug:
        _reject("slug", f"недопустимое имя скилла {_clean(slug)!r}")
    if len(data) > MAX_ARCHIVE_BYTES:
        _reject("archive_size", f"архив больше {MAX_ARCHIVE_BYTES} байт")
    files: dict[str, bytes] = {}
    dirs: set[str] = set()
    keys: dict[str, str] = {}
    total = 0
    try:
        archive = tarfile.open(
            fileobj=io.BytesIO(data), mode="r:gz" if data[:2] == _GZIP_MAGIC else "r:",
            encoding="utf-8", errors="strict",
        )
    except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
        _reject("archive_broken", f"архив не открылся ({type(exc).__name__})")
    assert archive is not None
    try:
        count = 0
        for member in archive:
            count += 1
            if count > MAX_MEMBERS:
                _reject("too_many_members", f"в архиве больше {MAX_MEMBERS} членов")
            rel = _check_member(member, slug, files, dirs, keys)
            if not member.isfile() or not rel:
                continue
            if member.size > MAX_MEMBER_BYTES:
                _reject("member_size", f"{_clean(member.name)}: файл больше {MAX_MEMBER_BYTES} байт")
            total += member.size
            if total > MAX_TOTAL_BYTES:
                _reject("total_size", f"суммарный размер файлов больше {MAX_TOTAL_BYTES} байт")
            stream = archive.extractfile(member)
            if stream is None:
                _reject("archive_broken", f"{_clean(member.name)}: нет данных файла")
            with stream:
                payload = stream.read(member.size + 1)
            if len(payload) != member.size:
                _reject("archive_truncated", f"{_clean(member.name)}: данных меньше заявленного размера")
            files[rel] = payload
    except SkillArchiveError:
        raise
    except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as exc:
        _reject("archive_broken", f"архив не дочитался ({type(exc).__name__})")
    finally:
        archive.close()
    if SKILL_FILE not in files:
        _reject("skill_md_missing", f"в архиве нет {slug}/{SKILL_FILE}")
    try:
        text = files[SKILL_FILE].decode("utf-8")
    except UnicodeDecodeError:
        _reject("skill_md_encoding", f"{slug}/{SKILL_FILE} не является валидным UTF-8")
    description, tags = skill_meta(text, slug, required=True)
    return SkillArchive(name=slug, description=description, tags=tags, files=files)


def pack_skill_archive(skill_dir: Path | str, slug: str) -> bytes:
    """Собрать канонический tar-архив из каталога скилла (детерминированный, USTAR).

    Источник обязан сам проходить правила: обычные файлы и каталоги, без symlink/hardlink,
    без секретных и VCS путей. Результат прогоняется через `validate_skill_archive`
    (round-trip: упаковщик обязан производить только принимаемое).
    """
    root = Path(skill_dir)
    if not _SLUG.fullmatch(slug) or ".." in slug:
        _reject("slug", f"недопустимое имя скилла {_clean(slug)!r}")
    if root.is_symlink() or not root.is_dir():
        _reject("source", "каталог скилла не найден или является symlink")
    entries: list[tuple[str, bytes]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = sorted(name for name in dirnames if not (Path(dirpath) / name).is_symlink())
        for name in sorted(dirnames + filenames):
            path = Path(dirpath) / name
            rel = "/".join(path.relative_to(root).parts)
            check_component(rel.split("/")[-1])
            if is_secret_path(rel) or is_vcs_or_config_path(rel):
                _reject("path_forbidden", f"{slug}/{rel}")
            info = os.lstat(path)
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                _reject("source", f"{slug}/{rel}: не обычный файл (symlink/special)")
            if info.st_nlink != 1:
                _reject("source", f"{slug}/{rel}: жёсткая ссылка")
            entries.append((rel, path.read_bytes()))
    if not any(rel == SKILL_FILE for rel, _ in entries):
        _reject("skill_md_missing", f"в каталоге нет {SKILL_FILE}")
    buffer = io.BytesIO()
    try:
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            header = tarfile.TarInfo(slug)
            header.type = tarfile.DIRTYPE
            header.mode = 0o755
            tar.addfile(header)
            for rel, payload in entries:
                info = tarfile.TarInfo(f"{slug}/{rel}")
                info.size = len(payload)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(payload) if payload else None)
    except (tarfile.TarError, ValueError, OSError) as exc:
        _reject("pack", f"не удалось собрать архив ({type(exc).__name__})")
    data = buffer.getvalue()
    if len(data) > MAX_ARCHIVE_BYTES:
        _reject("archive_size", f"архив больше {MAX_ARCHIVE_BYTES} байт")
    validate_skill_archive(data, slug)
    return data


__all__ = [
    "ARCHIVE_SUFFIXES",
    "FrontmatterError",
    "MAX_ARCHIVE_BYTES",
    "MAX_MEMBER_BYTES",
    "MAX_MEMBERS",
    "MAX_TOTAL_BYTES",
    "SKILL_FILE",
    "SkillArchive",
    "SkillArchiveError",
    "check_component",
    "pack_skill_archive",
    "parse_frontmatter",
    "skill_meta",
    "validate_skill_archive",
]
