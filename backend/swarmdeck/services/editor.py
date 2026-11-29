"""Редактор (editor; РОЛИ-2026-10-17, домен «Контент»): финальная вычитка поста перед публикацией.

Механические проверки — кодом (ПД-1), без модели и без сети:
- блокеры: битый/пустой Telegram HTML, секретоподобные строки (`dontdo.guards.secrets.find_in_text`,
  B2/B6/B7 — в замечания попадают только виды находок, не значения), персональные данные (e-mail, телефоны),
  markdown-остатки (в Telegram они отрендерятся буквально);
- замечания (не блокируют): нет ссылки на первоисточник, КАПС-волна, длинные абзацы-«простыни».

Вердикт: `pass` (можно нести владельцу на одобрение) / `rework` (вернуть автору с замечаниями).
Редактор ничего не публикует и статус черновика не меняет: одобряет владелец (A3). Вердикты лежат в
таблице `editor_reviews` (миграция — в отчёте сборщику; здесь raw SQL, как в `postman`); сервис commit не делает.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text as sql_text

from dontdo.guards.secrets import find_in_text
from swarmdeck import telegram_html as th
from swarmdeck.services import posts
from swarmdeck.wire.errors import ErrorCode, SwarmError

VERDICTS = ("pass", "rework")
ISSUES_LIMIT = 50
REVIEWS_LIMIT = 20

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<![\w])(?:\+?\d[\d\s()\-]{8,}\d)(?![\w])")
_MARKDOWN_RE = re.compile(r"```|\*\*|__|^\s{0,3}#{1,6}\s|\[[^\]\n]{1,120}\]\((?:https?|tg):", re.MULTILINE)
_CAPS_WORD_RE = re.compile(r"\b[A-ZА-ЯЁ]{3,}\b")
_LINK_RE = re.compile(r'<a\s+href="([^"]+)"')
_LONG_PARAGRAPH = 1200  # видимых знаков без перевода строки — «простыня», читается тяжело


@dataclass(frozen=True)
class EditorIssue:
    """Одно замечание: code — машинный, detail — человеку (без значений секретов и персональных данных)."""

    code: str
    detail: str
    blocker: bool


@dataclass(frozen=True)
class EditorVerdict:
    verdict: str  # "pass" | "rework"
    issues: tuple[EditorIssue, ...] = field(default_factory=tuple)
    visible_length: int = 0
    links: tuple[str, ...] = field(default_factory=tuple)


def _visible_text(html_src: str) -> str:
    import html as _html

    res = th.check(html_src)
    return _html.unescape("".join(t.raw for t in res.tokens if t.kind == "text"))


def extract_links(html_src: str) -> list[str]:
    """Ссылки поста (из тегов <a href>): редактор сверяет факты по первоисточнику через fetch."""
    return [m.group(1) for m in _LINK_RE.finditer(html_src)][:20]


def verdict_of(issues: list[EditorIssue] | tuple[EditorIssue, ...]) -> str:
    return "rework" if any(issue.blocker for issue in issues) else "pass"


def review_html(html_src: str, *, require_source_link: bool = False) -> EditorVerdict:
    """Чистая вычитка черновика: список замечаний + вердикт. Без БД и сети."""
    issues: list[EditorIssue] = []
    checked = th.check(html_src)
    if not checked.ok:
        issues.append(EditorIssue("invalid_html", "; ".join(checked.errors)[:500], True))
    text = _visible_text(html_src)
    links = extract_links(html_src)
    if text:
        secret_kinds = sorted(set(find_in_text(text)))
        if secret_kinds:
            issues.append(EditorIssue("secret_found", "секретоподобные строки: " + ", ".join(secret_kinds), True))
        if _EMAIL_RE.search(text):
            issues.append(EditorIssue("personal_data", "e-mail в тексте поста", True))
        if _PHONE_RE.search(text):
            issues.append(EditorIssue("personal_data", "телефонный номер в тексте поста", True))
        if _MARKDOWN_RE.search(html_src):
            issues.append(EditorIssue("markdown_leftover", "markdown-разметка отрендерится буквально", True))
        if not links:
            issues.append(EditorIssue("no_source_link", "нет ссылки на первоисточник", require_source_link))
        caps_run = longest_caps_run(text)
        if caps_run >= 4:
            issues.append(EditorIssue("shouting", f"КАПС-волна: {caps_run} слов подряд", False))
        longest = max((len(line) for line in text.splitlines()), default=0)
        if longest > _LONG_PARAGRAPH:
            issues.append(EditorIssue("wall_of_text", f"абзац на {longest} знаков без разбивки", False))
    return EditorVerdict(
        verdict=verdict_of(issues),
        issues=tuple(issues[:ISSUES_LIMIT]),
        visible_length=checked.visible_length,
        links=tuple(links),
    )


def longest_caps_run(text: str) -> int:
    """Самая длинная цепочка СЛОВ КАПСОМ подряд (длина слова ≥ 3)."""
    best = run = 0
    for word in text.split():
        if _CAPS_WORD_RE.fullmatch(word):
            run += 1
            best = max(best, run)
        else:
            run = 0
    return best


# ---- Журнал вердиктов (таблица editor_reviews заводится миграцией сборщика) ----------------------------------


async def review_draft(session, owner_id, post_id, *, require_source_link: bool = False) -> EditorVerdict:
    """Вычитка черновика + запись вердикта в `editor_reviews`. Статус черновика НЕ меняется (одобряет владелец)."""
    row = await posts.get(session, owner_id, post_id)
    verdict = review_html(row.html, require_source_link=require_source_link)
    import json

    await session.execute(
        sql_text(
            """
            INSERT INTO editor_reviews (review_id, owner_id, post_id, post_revision, verdict, issues)
            VALUES (:id, :owner, :post, :rev, :verdict, CAST(:issues AS jsonb))
            """
        ),
        {
            "id": uuid.uuid4(),
            "owner": owner_id,
            "post": row.id,
            "rev": row.revision,
            "verdict": verdict.verdict,
            "issues": json.dumps(
                [{"code": i.code, "detail": i.detail, "blocker": i.blocker} for i in verdict.issues],
                ensure_ascii=False,
            ),
        },
    )
    return verdict


async def latest_verdict(session, owner_id, post_id) -> dict[str, Any] | None:
    """Последний вердикт по черновику (для панели/бота); None — редактор пост ещё не смотрел."""
    try:
        pid = post_id if isinstance(post_id, uuid.UUID) else uuid.UUID(str(post_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    row = (
        await session.execute(
            sql_text(
                """
                SELECT verdict, issues, post_revision, created_at FROM editor_reviews
                WHERE owner_id = :owner AND post_id = :post
                ORDER BY created_at DESC LIMIT 1
                """
            ),
            {"owner": owner_id, "post": pid},
        )
    ).first()
    if row is None:
        return None
    return {
        "verdict": row[0],
        "issues": row[1],
        "post_revision": row[2],
        "created_at": row[3].isoformat() if row[3] else None,
    }


async def list_reviews(session, owner_id, post_id, *, limit: int = REVIEWS_LIMIT) -> list[dict[str, Any]]:
    """История вердиктов по черновику, новые сверху (rework-циклы видны владельцу)."""
    try:
        pid = post_id if isinstance(post_id, uuid.UUID) else uuid.UUID(str(post_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise SwarmError(ErrorCode.validation_error) from exc
    rows = await session.execute(
        sql_text(
            """
            SELECT verdict, issues, post_revision, created_at FROM editor_reviews
            WHERE owner_id = :owner AND post_id = :post
            ORDER BY created_at DESC LIMIT :lim
            """
        ),
        {"owner": owner_id, "post": pid, "lim": min(max(int(limit), 1), 100)},
    )
    return [
        {
            "verdict": r[0],
            "issues": r[1],
            "post_revision": r[2],
            "created_at": r[3].isoformat() if r[3] else None,
        }
        for r in rows
    ]
