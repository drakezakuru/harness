"""translator (pg): глоссарий терминов и перевод черновика в новый черновик с отметкой «перевод».

Таблица `translation_terms` создаётся фикстурой тем же DDL, что передан сборщику в отчёте
(после миграции `CREATE TABLE IF NOT EXISTS` станет холостым). Переводящая модель замокана (`FakeChat`).
"""

import uuid

import pytest
from sqlalchemy import text as sql_text

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import posts, translator
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=73)

DDL = (
    """
    CREATE TABLE IF NOT EXISTS translation_terms (
        term_id uuid PRIMARY KEY,
        owner_id uuid NOT NULL,
        src_lang text NOT NULL CHECK (src_lang IN ('ru','en','zh')),
        dst_lang text NOT NULL CHECK (dst_lang IN ('ru','en','zh')),
        src_term text NOT NULL,
        dst_term text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (owner_id, src_lang, dst_lang, src_term)
    )
    """,
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON translation_terms TO {RUNTIME}",
)


@pytest.fixture
async def translator_schema(owner_engine):
    async with owner_engine.begin() as conn:
        for stmt in DDL:
            await conn.execute(sql_text(stmt))


class FakeChat:
    """Мок модели: журналирует запросы; отвечает заданным текстом или падает (`fail=True`)."""

    def __init__(self, reply: str = "", *, fail: bool = False) -> None:
        self.reply = reply
        self.fail = fail
        self.calls: list[list[dict]] = []

    async def __call__(self, messages):
        self.calls.append(messages)
        if self.fail:
            raise RuntimeError("boom")
        return self.reply


async def test_glossary_upsert_list_delete(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        await translator.upsert_term(session, OWNER, src_lang="ru", dst_lang="en", src_term="клейм", dst_term="claim")
        await translator.upsert_term(session, OWNER, src_lang="ru", dst_lang="en", src_term="клейм", dst_term="free-claim")
        await translator.upsert_term(session, OWNER, src_lang="ru", dst_lang="zh", src_term="клейм", dst_term="申领")
        en = await translator.list_terms(session, OWNER, src_lang="ru", dst_lang="en")
        zh = await translator.list_terms(session, OWNER, src_lang="ru", dst_lang="zh")
        count = await session.scalar(sql_text("SELECT count(*) FROM translation_terms"))
    assert count == 2  # повтор по паре языков обновил перевод, а не продублировал
    assert en == [translator.Term("клейм", "free-claim")]
    assert zh == [translator.Term("клейм", "申领")]
    async with transaction(sessionmaker) as session:
        assert await translator.delete_term(session, OWNER, uuid.uuid4()) is False  # чужой/несуществующий
        assert await translator.delete_term(
            session, OWNER, (await session.scalar(sql_text("SELECT term_id FROM translation_terms WHERE dst_lang='zh'")))
        ) is True
        assert await translator.list_terms(session, OWNER, src_lang="ru", dst_lang="zh") == []


async def test_glossary_validates_input(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError):
            await translator.upsert_term(session, OWNER, src_lang="de", dst_lang="en", src_term="x", dst_term="y")
        with pytest.raises(SwarmError):
            await translator.upsert_term(session, OWNER, src_lang="ru", dst_lang="en", src_term=" ", dst_term="y")


async def test_translate_draft_full_cycle(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        source = await posts.create(session, OWNER, html="<b>OpenAI</b> выкатила модель", title="Релиз")
        chat = FakeChat("<b>OpenAI</b> released a model\n\nТЕРМИНЫ:\nклейм = claim")
        draft = await translator.translate_draft(session, OWNER, source.id, dst_lang="en", chat=chat)
        learned = await translator.list_terms(session, OWNER, src_lang="ru", dst_lang="en")
    assert draft.id != source.id and draft.status == "draft"
    assert draft.title == "[en] Релиз"
    assert draft.source == "agent"
    assert draft.source_ref == translator.translation_ref(source.id, "ru", "en")
    assert "<b>OpenAI</b> released a model" in draft.html
    assert translator.footer("ru", "en") in draft.html  # отметка «перевод»
    assert "ТЕРМИНЫ" not in draft.html  # секция терминов в пост не попадает
    assert learned == [translator.Term("клейм", "claim")]
    assert "Переведи пост" in chat.calls[0][1]["content"]
    # выученный термин попадает в глоссарий следующего перевода
    async with transaction(sessionmaker) as session:
        another = await posts.create(session, OWNER, html="Ещё пост про клейм модели", title="x")
        chat2 = FakeChat("Another post about model claim")
        await translator.translate_draft(session, OWNER, another.id, dst_lang="en", chat=chat2)
    assert "- клейм = claim" in chat2.calls[0][1]["content"]


async def test_translate_draft_dedupes_by_ref(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        source = await posts.create(session, OWNER, html="Пост про релиз модели", title="Релиз")
        first = await translator.translate_draft(session, OWNER, source.id, dst_lang="en", chat=FakeChat("Model release"))
        second = await translator.translate_draft(session, OWNER, source.id, dst_lang="en", chat=FakeChat("Other text"))
        count = await session.scalar(sql_text("SELECT count(*) FROM post_drafts WHERE source_ref LIKE 'translation:%'"))
    assert first.id == second.id and count == 1  # повтор по (пост, язык) — не новый черновик


async def test_translate_draft_fallback_without_chat(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        source = await posts.create(session, OWNER, html="Пост про релиз модели", title="Релиз")
        draft = await translator.translate_draft(session, OWNER, source.id, dst_lang="en", chat=None)
        broken = await translator.translate_draft(
            session, OWNER, (await posts.create(session, OWNER, html="Ещё один пост про модель", title="x")).id,
            dst_lang="en", chat=FakeChat("```\n<b>незакрыт", ),  # ответ не пройдёт проверку HTML
        )
    assert "Пост про релиз модели" in draft.html and translator.FALLBACK_NOTE in draft.html
    assert "Ещё один пост про модель" in broken.html and translator.FALLBACK_NOTE in broken.html


async def test_translate_draft_rejects_bad_requests(sessionmaker, translator_schema):
    async with transaction(sessionmaker) as session:
        source = await posts.create(session, OWNER, html="Пост про релиз модели", title="Релиз")
        with pytest.raises(SwarmError):
            await translator.translate_draft(session, OWNER, source.id, dst_lang="ru")  # тот же язык
        with pytest.raises(SwarmError):
            await translator.translate_draft(session, OWNER, source.id, dst_lang="de")  # не поддержан
        with pytest.raises(SwarmError):
            await translator.translate_draft(session, OWNER, uuid.uuid4(), dst_lang="en")  # нет такого поста
