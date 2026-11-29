"""editor (pg): вердикт pass/rework записывается в журнал editor_reviews, статус черновика не меняется.

Таблица `editor_reviews` создаётся фикстурой тем же DDL, что передан сборщику в отчёте
(после миграции `CREATE TABLE IF NOT EXISTS` станет холостым).
"""

import uuid

import pytest
from sqlalchemy import text as sql_text

from swarmdeck.core.db import transaction
from swarmdeck.db.roles import RUNTIME
from swarmdeck.services import editor, posts
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=74)

DDL = (
    """
    CREATE TABLE IF NOT EXISTS editor_reviews (
        review_id uuid PRIMARY KEY,
        owner_id uuid NOT NULL,
        post_id uuid NOT NULL REFERENCES post_drafts(id) ON DELETE CASCADE,
        post_revision bigint NOT NULL,
        verdict text NOT NULL CHECK (verdict IN ('pass','rework')),
        issues jsonb NOT NULL DEFAULT '[]'::jsonb,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_editor_reviews_post ON editor_reviews (post_id, created_at DESC)",
    f"GRANT SELECT, INSERT ON editor_reviews TO {RUNTIME}",
)


@pytest.fixture
async def editor_schema(owner_engine):
    async with owner_engine.begin() as conn:
        for stmt in DDL:
            await conn.execute(sql_text(stmt))


async def test_pass_verdict_stored_and_status_untouched(sessionmaker, editor_schema):
    async with transaction(sessionmaker) as session:
        draft = await posts.create(
            session, OWNER, html='Факт: релиз. <a href="https://example.com">Первоисточник</a>.', title="Релиз"
        )
        verdict = await editor.review_draft(session, OWNER, draft.id)
        stored = await editor.latest_verdict(session, OWNER, draft.id)
    assert verdict.verdict == "pass" and verdict.issues == ()
    assert stored["verdict"] == "pass" and stored["post_revision"] == 1 and stored["issues"] == []
    async with transaction(sessionmaker) as session:  # редактор статус черновика НЕ меняет: одобряет владелец
        assert (await posts.get(session, OWNER, draft.id)).status == "draft"


async def test_rework_verdict_with_blockers(sessionmaker, editor_schema):
    fake_key = "sk-" + "b2" * 15  # синтетика, собрана на лету
    async with transaction(sessionmaker) as session:
        draft = await posts.create(session, OWNER, html=f"Смотрите: {fake_key}", title="x")
        verdict = await editor.review_draft(session, OWNER, draft.id)
        count = await session.scalar(sql_text("SELECT count(*) FROM editor_reviews"))
    assert verdict.verdict == "rework"
    assert any(i.code == "secret_found" and i.blocker for i in verdict.issues)
    assert count == 1
    async with transaction(sessionmaker) as session:  # значение секрета в журнал не пишется (B7)
        raw = await session.scalar(sql_text("SELECT issues::text FROM editor_reviews"))
    assert fake_key not in raw and "llm_key" in raw


async def test_reviews_history_and_require_source_link(sessionmaker, editor_schema):
    async with transaction(sessionmaker) as session:
        draft = await posts.create(session, OWNER, html="Факт без ссылки.", title="x")
        soft = await editor.review_draft(session, OWNER, draft.id)
        hard = await editor.review_draft(session, OWNER, draft.id, require_source_link=True)
        history = await editor.list_reviews(session, OWNER, draft.id)
    assert soft.verdict == "pass" and hard.verdict == "rework"
    assert [h["verdict"] for h in history] == ["rework", "pass"]  # новые сверху


async def test_latest_verdict_none_and_unknown_post(sessionmaker, editor_schema):
    async with transaction(sessionmaker) as session:
        assert await editor.latest_verdict(session, OWNER, uuid.uuid4()) is None
        with pytest.raises(SwarmError):
            await editor.review_draft(session, OWNER, uuid.uuid4())  # нет такого черновика
        with pytest.raises(SwarmError):
            await editor.list_reviews(session, OWNER, "не-uuid")
