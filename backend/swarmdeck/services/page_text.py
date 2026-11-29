"""Читаемый текст страницы для модели: без разметки, скриптов, стилей, комментариев и явно скрытых блоков.

Сырой HTML тратит контекст модели на `<head>` и скрипты (предел `max_chars` по умолчанию 4000 символов, и на обычной странице
до самого предложения он не доходит). Здесь остаётся видимый текст; ссылки сохраняются адресами — по ним агент идёт дальше
и ссылается на источник. Это не защита от внедрения инструкций: текст страницы остаётся недоверенными данными, а скрытые
блоки отбрасываются только по явным признакам (`hidden`, `aria-hidden`, inline `display:none`/`visibility:hidden`).
Разбор — стандартный `html.parser`: линейный, без рекурсии; глубина и размер результата ограничены.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit

MAX_TEXT_CHARS = 500_000
MAX_DEPTH = 400
MAX_URL_CHARS = 300
_SKIPPED = frozenset({"script", "style", "noscript", "template", "svg", "iframe", "object", "embed", "canvas", "head", "title"})
_BLOCK = frozenset(
    {
        "p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "ul", "ol", "li", "table", "tr", "blockquote",
        "pre", "h1", "h2", "h3", "h4", "h5", "h6", "form", "fieldset", "figure", "figcaption", "dl", "dt", "dd", "details",
        "summary", "address", "hr", "br", "thead", "tbody", "tfoot",
    }
)
_VOID = frozenset({"br", "hr", "img", "input", "meta", "link", "source", "track", "wbr", "area", "base", "col", "param", "embed"})
_HIDDEN_STYLE = re.compile(r"(?i)(?:display\s*:\s*none|visibility\s*:\s*hidden)")
_SPACES = re.compile(r"[ \t\r\f\v\u00a0]+")
_TEXT_WHITESPACE = re.compile(r"[ \t\r\n\f\v\u00a0]+")  # как в браузере: перевод строки внутри текста — обычный пробел
_BLANK_LINES = re.compile(r"\n{3,}")


class _Extractor(HTMLParser):
    def __init__(self, base_url: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self._base = base_url
        self._parts: list[str] = []
        self._size = 0
        self._stack: list[tuple[str, bool]] = []
        self._hidden = 0
        self._title: list[str] = []
        self._in_title = False
        self._description: str | None = None
        self._link: str | None = None
        self._link_from = 0

    # ---- вывод ------------------------------------------------------------------------------------------------------

    def _emit(self, text: str) -> None:
        room = MAX_TEXT_CHARS - self._size
        if room <= 0:
            return
        text = text[:room]  # один огромный текстовый узел не должен выходить за предел
        self._parts.append(text)
        self._size += len(text)

    def _url(self, href: str | None) -> str | None:
        if not href:
            return None
        href = href.strip()
        try:
            absolute = urldefrag(urljoin(self._base or "", href))[0]
            scheme = urlsplit(absolute).scheme
        except ValueError:
            return None
        if scheme not in ("http", "https") or len(absolute) > MAX_URL_CHARS:
            return None
        return absolute

    # ---- разбор -----------------------------------------------------------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: (value or "") for name, value in attrs}
        if tag == "title":
            self._in_title = True
        if tag == "meta" and self._description is None:
            key = (values.get("name") or values.get("property") or "").lower()
            if key in ("description", "og:description") and values.get("content", "").strip():
                self._description = values["content"].strip()
        own_hidden = (
            "hidden" in values or values.get("aria-hidden", "").lower() == "true" or _HIDDEN_STYLE.search(values.get("style", "")) is not None
        )
        if tag in _VOID:
            if tag == "img" and not self._hidden and not own_hidden and values.get("alt", "").strip():
                self._emit(f" [изображение: {values['alt'].strip()[:200]}] ")
            elif tag in _BLOCK:
                self._emit("\n")
            return
        hidden = tag in _SKIPPED or own_hidden or (tag == "input" and values.get("type", "").lower() == "hidden")
        if len(self._stack) < MAX_DEPTH:  # сверхглубокая вложенность не копится в памяти: структура дальше «плоская»
            self._stack.append((tag, hidden))
            self._hidden += hidden
        if hidden or self._hidden:
            return
        if tag in _BLOCK:
            self._emit("\n- " if tag == "li" else "\n")
        if tag == "a":
            self._link, self._link_from = self._url(values.get("href")), len(self._parts)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        for index in range(len(self._stack) - 1, -1, -1):  # закрывающий тег без пары игнорируется, незакрытые вложенные — снимаются
            if self._stack[index][0] == tag:
                for _, was_hidden in self._stack[index:]:
                    self._hidden -= was_hidden
                del self._stack[index:]
                break
        else:
            return
        if self._hidden:
            return
        if tag == "a" and self._link is not None:
            label = "".join(self._parts[self._link_from:]).strip()
            if not label:
                self._emit(self._link)
            elif self._link not in label:
                self._emit(f" ({self._link})")
            self._link = None
        if tag in _BLOCK:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
        elif not self._hidden:
            self._emit(_TEXT_WHITESPACE.sub(" ", data))

    # ---- результат --------------------------------------------------------------------------------------------------

    def text(self) -> str:
        body = "".join(self._parts)
        lines = [_SPACES.sub(" ", line).strip() for line in body.split("\n")]
        body = _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
        head = []
        title = _SPACES.sub(" ", " ".join(self._title)).strip()
        if title:
            head.append(f"Заголовок: {title[:300]}")
        if self._description:
            head.append(f"Описание: {_SPACES.sub(' ', self._description)[:500]}")
        return "\n".join([*head, body] if head and body else head or [body]).strip()


def html_to_text(html: str, *, base_url: str | None = None) -> str:
    """Видимый текст HTML-страницы (заголовок, описание, содержимое). Битая разметка не вызывает ошибок."""
    extractor = _Extractor(base_url)
    extractor.feed(html)
    extractor.close()
    return extractor.text()
