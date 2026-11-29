"""Telegram Bot API HTML: сборка из структуры поста, строгая проверка, длина и безопасное деление.

Только подмножество из https://core.telegram.org/bots/api#html-style. Отправки здесь нет.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any

MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024

_INLINE_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "tg-spoiler", "span", "a", "tg-emoji", "code"}
_ALLOWED_ATTRS: dict[str, frozenset[str]] = {
    "span": frozenset({"class"}),
    "a": frozenset({"href"}),
    "tg-emoji": frozenset({"emoji-id"}),
    "code": frozenset({"class"}),
    "pre": frozenset(),
    "blockquote": frozenset({"expandable"}),
}
ALLOWED_TAGS = frozenset(_INLINE_TAGS | {"pre", "blockquote"})
_TOKEN = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)((?:\s[^<>]*)?)>")
_ATTR = re.compile(r"""\s+([A-Za-z][A-Za-z0-9-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'))?""")
_ENTITY = re.compile(r"&(?:lt|gt|amp|quot|#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6});")
_LANG = re.compile(r"language-[A-Za-z0-9_+#.-]{1,32}")
_HREF = re.compile(r"(?:https?|tg)://[^\s<>\"']+", re.I)
_EMOJI_ID = re.compile(r"[0-9]{1,24}")


class HtmlError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Token:
    kind: str  # text | open | close
    raw: str
    name: str = ""
    attrs: tuple[tuple[str, str], ...] = ()


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _tokenize(src: str, errors: list[str]) -> list[Token]:
    out: list[Token] = []
    pos = 0

    def text(chunk: str) -> None:
        if not chunk:
            return
        if "<" in chunk or ">" in chunk:
            errors.append("«<» и «>» в тексте нужно писать как &lt; и &gt;")
        stripped = _ENTITY.sub("", chunk)
        if "&" in stripped:
            errors.append("«&» в тексте нужно писать как &amp;")
        out.append(Token("text", chunk))

    for m in _TOKEN.finditer(src):
        text(src[pos : m.start()])
        pos = m.end()
        closing, name, rest = m.group(1) == "/", m.group(2).lower(), m.group(3)
        if name not in ALLOWED_TAGS:
            errors.append(f"тег <{name}> не поддерживается")
            continue
        if closing:
            if rest.strip():
                errors.append(f"в закрывающем теге </{name}> не должно быть атрибутов")
            out.append(Token("close", m.group(0), name))
            continue
        attrs: list[tuple[str, str]] = []
        used = 0
        for a in _ATTR.finditer(rest):
            if a.start() != used:
                break
            used = a.end()
            val = a.group(2) if a.group(2) is not None else a.group(3)
            attrs.append((a.group(1).lower(), html.unescape(val) if val is not None else ""))
        if rest[used:].strip():
            errors.append(f"не удалось разобрать атрибуты <{name}>")
        out.append(Token("open", m.group(0), name, tuple(attrs)))
    text(src[pos:])
    return out


def _check_attrs(tok: Token, errors: list[str]) -> None:
    allowed = _ALLOWED_ATTRS.get(tok.name, frozenset())
    attrs = dict(tok.attrs)
    if len(attrs) != len(tok.attrs):
        errors.append(f"повтор атрибута в <{tok.name}>")
    for key in attrs:
        if key not in allowed:
            errors.append(f"атрибут «{key}» не разрешён в <{tok.name}>")
    if tok.name == "span" and attrs.get("class") != "tg-spoiler":
        errors.append("<span> допустим только с class=\"tg-spoiler\"")
    if tok.name == "a":
        href = attrs.get("href", "")
        if not _HREF.fullmatch(href):
            errors.append("ссылка <a> должна иметь href со схемой http, https или tg")
    if tok.name == "tg-emoji" and not _EMOJI_ID.fullmatch(attrs.get("emoji-id", "")):
        errors.append("<tg-emoji> требует числовой emoji-id")
    if tok.name == "code" and "class" in attrs and not _LANG.fullmatch(attrs["class"]):
        errors.append("class у <code> должен быть вида language-xxx")
    if tok.name == "blockquote" and attrs.get("expandable", "") not in ("",):
        errors.append("blockquote expandable пишется без значения")


@dataclass
class Checked:
    ok: bool
    errors: list[str]
    visible_length: int
    limit: int
    tokens: list[Token] = field(default_factory=list, repr=False)


def visible_text(src: str) -> str:
    """Текст без тегов, сущности раскодированы (то, что считает Telegram)."""
    errors: list[str] = []
    return "".join(html.unescape(t.raw) for t in _tokenize(src, errors) if t.kind == "text")


def check(src: str, *, caption: bool = False) -> Checked:
    limit = CAPTION_LIMIT if caption else MESSAGE_LIMIT
    errors: list[str] = []
    tokens = _tokenize(src, errors)
    stack: list[Token] = []
    for tok in tokens:
        if tok.kind == "text":
            continue
        if tok.kind == "open":
            _check_attrs(tok, errors)
            names = [t.name for t in stack]
            if "pre" in names or "code" in names:
                if not (tok.name == "code" and names and names[-1] == "pre" and names.count("code") == 0):
                    errors.append(f"внутри <pre>/<code> нельзя вкладывать <{tok.name}>")
            if tok.name == "blockquote" and "blockquote" in names:
                errors.append("blockquote нельзя вкладывать в blockquote")
            if tok.name == "pre" and names:
                errors.append("<pre> допустим только на верхнем уровне или внутри blockquote")
            if tok.name == "a" and "a" in names:
                errors.append("ссылка внутри ссылки недопустима")
            if tok.name == "tg-emoji" and "tg-emoji" in names:
                errors.append("tg-emoji нельзя вкладывать")
            stack.append(tok)
        else:
            if not stack or stack[-1].name != tok.name:
                errors.append(f"неверная вложенность: </{tok.name}> без парного открытия")
                if tok.name in [t.name for t in stack]:
                    while stack and stack[-1].name != tok.name:
                        stack.pop()
                    stack.pop()
            else:
                stack.pop()
    for tok in stack:
        errors.append(f"тег <{tok.name}> не закрыт")
    visible = sum(utf16_len(html.unescape(t.raw)) for t in tokens if t.kind == "text")
    if visible == 0 and not errors:
        errors.append("пост пустой")
    if visible > limit:
        errors.append(f"длина {visible} больше лимита {limit}")
    return Checked(not errors, errors, visible, limit, tokens)


def validate(src: str, *, caption: bool = False) -> str:
    res = check(src, caption=caption)
    if not res.ok:
        raise HtmlError(res.errors)
    return src


def esc(text: str) -> str:
    """Экранирует только &, <, > (Telegram не требует большего)."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass(frozen=True)
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    spoiler: bool = False
    code: bool = False
    href: str | None = None
    emoji_id: str | None = None


Inline = str | Span


def render_inline(parts: Inline | list[Inline]) -> str:
    if isinstance(parts, (str, Span)):
        parts = [parts]
    out = []
    for p in parts:
        if isinstance(p, str):
            out.append(esc(p))
            continue
        s = esc(p.text)
        if p.emoji_id is not None:
            s = f'<tg-emoji emoji-id="{html.escape(p.emoji_id)}">{s}</tg-emoji>'
        if p.code:
            s = f"<code>{s}</code>"
        for flag, tag in ((p.bold, "b"), (p.italic, "i"), (p.underline, "u"), (p.strike, "s")):
            if flag:
                s = f"<{tag}>{s}</{tag}>"
        if p.spoiler:
            s = f"<tg-spoiler>{s}</tg-spoiler>"
        if p.href is not None:
            s = f'<a href="{html.escape(p.href, quote=True)}">{s}</a>'
        out.append(s)
    return "".join(out)


@dataclass(frozen=True)
class Paragraph:
    parts: list[Inline]


@dataclass(frozen=True)
class Bullets:
    items: list[list[Inline]]


@dataclass(frozen=True)
class Pre:
    code: str
    language: str | None = None


@dataclass(frozen=True)
class Quote:
    parts: list[Inline]
    expandable: bool = False


Block = Paragraph | Bullets | Pre | Quote


def render_block(b: Block) -> str:
    if isinstance(b, Paragraph):
        return render_inline(b.parts)
    if isinstance(b, Bullets):
        return "\n".join("• " + render_inline(i) for i in b.items)
    if isinstance(b, Pre):
        body = esc(b.code)
        if b.language:
            return f'<pre><code class="language-{html.escape(b.language)}">{body}</code></pre>'
        return f"<pre>{body}</pre>"
    tag = "blockquote expandable" if b.expandable else "blockquote"
    return f"<{tag}>{render_inline(b.parts)}</blockquote>"


def render_post(title: str | None, blocks: list[Block], *, caption: bool = False) -> str:
    """Блоки через пустую строку; результат всегда проходит validate()."""
    parts = [f"<b>{esc(title)}</b>"] if title else []
    parts += [render_block(b) for b in blocks]
    return validate("\n\n".join(parts), caption=caption)


def _inline_from_dict(v: Any) -> list[Inline]:
    if isinstance(v, str):
        return [v]
    if not isinstance(v, list):
        raise HtmlError(["текст блока должен быть строкой или списком"])
    out: list[Inline] = []
    for p in v:
        if isinstance(p, str):
            out.append(p)
        elif isinstance(p, dict) and isinstance(p.get("text"), str):
            keys = {"text", "bold", "italic", "underline", "strike", "spoiler", "code", "href", "emoji_id"}
            if set(p) - keys:
                raise HtmlError(["неизвестные поля в фрагменте текста"])
            out.append(Span(**p))
        else:
            raise HtmlError(["фрагмент текста должен быть строкой или объектом с text"])
    return out


def post_from_dict(data: dict[str, Any], *, caption: bool = False) -> str:
    """{title?, blocks:[{type: paragraph|bullets|pre|quote, ...}]} → HTML."""
    blocks: list[Block] = []
    for b in data.get("blocks") or []:
        kind = b.get("type") if isinstance(b, dict) else None
        if kind == "paragraph":
            blocks.append(Paragraph(_inline_from_dict(b.get("text"))))
        elif kind == "bullets":
            blocks.append(Bullets([_inline_from_dict(i) for i in b.get("items") or []]))
        elif kind == "pre":
            blocks.append(Pre(str(b.get("code", "")), b.get("language")))
        elif kind == "quote":
            blocks.append(Quote(_inline_from_dict(b.get("text")), bool(b.get("expandable"))))
        else:
            raise HtmlError([f"неизвестный тип блока: {kind!r}"])
    return render_post(data.get("title"), blocks, caption=caption)


def split_message(src: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Делит валидный HTML на части ≤ limit: по абзацам, иначе по строкам/словам с переоткрытием тегов."""
    res = check(src, caption=limit == CAPTION_LIMIT)
    structural = [e for e in res.errors if not e.startswith("длина")]
    if structural:
        raise HtmlError(structural)
    if res.visible_length <= limit:
        return [src]

    parts: list[str] = []
    cur: list[Token] = []
    cur_len = 0
    stack: list[Token] = []

    def closers() -> str:
        return "".join(f"</{t.name}>" for t in reversed(stack))

    def flush() -> None:
        nonlocal cur, cur_len
        body = "".join(t.raw for t in cur).rstrip("\n")
        if utf16_len(visible_text(body)) > 0 or body.strip():
            parts.append(body + closers())
        cur = [Token("open", t.raw, t.name, t.attrs) for t in stack]
        cur_len = 0

    for tok in res.tokens:
        if tok.kind == "open":
            cur.append(tok)
            stack.append(tok)
            continue
        if tok.kind == "close":
            cur.append(tok)
            stack.pop()
            continue
        for piece in _text_pieces(tok.raw, limit):
            n = utf16_len(html.unescape(piece))
            if cur_len + n > limit and cur_len > 0:
                flush()
            cur.append(Token("text", piece))
            cur_len += n
    if any(t.kind == "text" and t.raw.strip() for t in cur):
        flush()
    return [p for p in parts if p.strip()]


def _text_pieces(raw: str, limit: int) -> list[str]:
    """Режет текст на куски: абзац → строка → слово → жёсткий разрез, не ломая сущности."""
    pieces = re.split(r"(?<=\n\n)", raw)
    out: list[str] = []
    for p in pieces:
        if utf16_len(html.unescape(p)) <= limit:
            out.append(p)
            continue
        for q in re.split(r"(?<=\n)", p):
            if utf16_len(html.unescape(q)) <= limit:
                out.append(q)
                continue
            for w in re.split(r"(?<= )", q):
                if utf16_len(html.unescape(w)) <= limit:
                    out.append(w)
                    continue
                chunk = ""
                for tok in re.findall(r"&[^;\s]{1,10};|.", w, re.S):
                    if utf16_len(html.unescape(chunk + tok)) > limit:
                        out.append(chunk)
                        chunk = ""
                    chunk += tok
                if chunk:
                    out.append(chunk)
    return out
