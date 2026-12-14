"""Optional non-mutating recovery hint for text typed in the wrong keyboard layout (EN<->RU).

The user's prompt is never rewritten; callers may show the suggestion as a side hint only.
"""

from __future__ import annotations

from dataclasses import dataclass

_EN = "qwertyuiop[]asdfghjkl;'zxcvbnm,.`QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>~"
_RU = "йцукенгшщзхъфывапролджэячсмитьбюёЙЦУКЕНГШЩЗХЪФЫВАПРОЛДЖЭЯЧСМИТЬБЮЁ"
_EN_TO_RU = dict(zip(_EN, _RU))
_RU_TO_EN = dict(zip(_RU, _EN))
_COMMON_RU = frozenset({
    "привет", "как", "дела", "почему", "что", "это", "сделай", "добавь", "исправь",
    "запусти", "тесты", "файл", "ошибка", "спасибо", "пожалуйста", "проект", "код",
    "помоги", "проверь", "покажи", "напиши", "удали", "объясни", "поиск", "хорошо",
})
_COMMON_EN = frozenset({
    "hello", "world", "the", "fix", "add", "run", "test", "tests", "file", "please",
    "thanks", "error", "what", "how", "why", "code", "project", "build", "this",
    "help", "check", "show", "write", "delete", "explain", "search", "bug",
})


@dataclass(frozen=True)
class LayoutHint:
    original: str
    suggestion: str
    direction: str  # "en->ru" or "ru->en"

    def format_side_hint(self) -> str:
        return f"Layout hint ({self.direction}): {self.suggestion}"


def convert_en_to_ru(text: str) -> str:
    return "".join(_EN_TO_RU.get(c, c) for c in text)


def convert_ru_to_en(text: str) -> str:
    return "".join(_RU_TO_EN.get(c, c) for c in text)


def _words(text: str) -> list[str]:
    return [w.strip(".,!?;:\"'()").lower() for w in text.split() if w.strip(".,!?;:\"'()")]


def suggest(text: str) -> LayoutHint | None:
    """Return a side hint or None. Never mutates ``text``; conservative on ambiguity."""
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 4:
        return None
    ascii_n = sum(1 for c in letters if c.isascii())
    cyr_n = sum(1 for c in letters if "а" <= c.lower() <= "я" or c.lower() == "ё")
    if ascii_n == len(letters):
        conv, direction = convert_en_to_ru(text), "en->ru"
        src_known, dst_known = _COMMON_EN, _COMMON_RU
    elif cyr_n == len(letters):
        conv, direction = convert_ru_to_en(text), "ru->en"
        src_known, dst_known = _COMMON_RU, _COMMON_EN
    else:
        return None
    src_words, dst_words = _words(text), _words(conv)
    if not src_words or any(w in src_known for w in src_words):
        return None
    # Require a known word in the converted form; avoids false positives on real text.
    if not any(w in dst_known for w in dst_words):
        return None
    return LayoutHint(original=text, suggestion=conv, direction=direction)
