"""AGENT-03: версии промптов, CAS указателя, откат, неизменяемые bundle'ы и pin запуска (PostgreSQL)."""

import asyncio
import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import prompts
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=61)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def publish(sessionmaker, kind, name, content, expected=None):
    async with transaction(sessionmaker) as session:
        return await prompts.publish(session, kind=kind, name=name, content=content, author_id=OWNER, expected_revision=expected)


async def seed(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await prompts.seed_defaults(session, author_id=OWNER)


async def bundle(sessionmaker, role="researcher", subrole=None):
    async with transaction(sessionmaker) as session:
        return await prompts.resolve_bundle(session, role=role, subrole=subrole)


async def test_seed_creates_starting_versions_once(sessionmaker):
    created = await seed(sessionmaker)
    assert set(created) == {"common/common", "role/researcher", "role/finder", "role/browser", "role/coder", "role/reviewer", "role/recruiter", "role/designer", "role/scout", "role/integrator", "role/qa-runner", "role/librarian", "role/vault-keeper", "role/deployer", "role/coder-clean", "role/harness-keeper", "role/roy-master", "role/ramzes-keeper", "role/sentinel", "role/gd-writer", "role/gd-sound", "role/gd-balancer", "role/translator", "role/editor", "role/channel-analyst", "role/fixer", "role/key-validator", "role/pool-keeper", "role/acceptance", "role/documentalist", "role/contenter", "role/applier", "role/finding-researcher", "role/finding-claimer", "role/finding-auditor", "role/action-judge", "role/decision-auditor"}
    assert await seed(sessionmaker) == []
    async with transaction(sessionmaker) as session:
        assert (await prompts.current(session, kind="role", name="coder")).version.version_no == 1


async def test_a_run_pinned_to_a_bundle_keeps_its_text_while_new_versions_go_to_new_runs(sessionmaker):
    await seed(sessionmaker)
    pinned = await bundle(sessionmaker)
    async with transaction(sessionmaker) as session:
        before = await prompts.render_bundle(session, pinned.bundle_id)
        pointer = await prompts.current(session, kind="role", name="researcher")
    await publish(sessionmaker, "role", "researcher", "Новая роль исследователя v2", pointer.revision)

    async with transaction(sessionmaker) as session:
        assert await prompts.render_bundle(session, pinned.bundle_id) == before  # resume использует прежнюю версию
        fresh = await prompts.resolve_bundle(session, role="researcher")
        assert fresh.bundle_id != pinned.bundle_id and "Новая роль исследователя v2" in await prompts.render_bundle(session, fresh.bundle_id)
        again = await prompts.resolve_bundle(session, role="researcher")
    assert again == fresh  # тот же набор версий — тот же bundle


async def test_concurrent_edits_give_one_new_version_and_one_conflict(sessionmaker):
    await seed(sessionmaker)
    async with transaction(sessionmaker) as session:
        revision = (await prompts.current(session, kind="role", name="coder")).revision
    results = await asyncio.gather(
        publish(sessionmaker, "role", "coder", "правка А", revision), publish(sessionmaker, "role", "coder", "правка Б", revision),
        return_exceptions=True,
    )
    assert sum(isinstance(r, SwarmError) and r.code is ErrorCode.stale_revision for r in results) == 1
    async with transaction(sessionmaker) as session:
        versions = await prompts.history(session, kind="role", name="coder")
    assert sorted(v.version_no for v in versions) == [1, 2]


async def test_rollback_creates_a_new_version_and_leaves_history_and_bundles_untouched(sessionmaker):
    await seed(sessionmaker)
    async with transaction(sessionmaker) as session:
        first = await prompts.current(session, kind="role", name="finder")
    second = await publish(sessionmaker, "role", "finder", "вторая редакция", first.revision)
    async with transaction(sessionmaker) as session:
        back = await prompts.rollback(session, kind="role", name="finder", version_id=first.version.version_id, author_id=OWNER, expected_revision=second.revision)
        history = await prompts.history(session, kind="role", name="finder")
    assert back.version.version_no == 3 and back.version.rollback_of == first.version.version_id
    assert back.version.content_digest == first.version.content_digest
    assert [v.version_no for v in history] == [3, 2, 1]
    async with transaction(sessionmaker) as session:
        other = await prompts.current(session, kind="role", name="coder")
        with pytest.raises(SwarmError) as caught:
            await prompts.rollback(session, kind="role", name="finder", version_id=other.version.version_id, author_id=OWNER, expected_revision=back.revision)
    assert caught.value.code is ErrorCode.not_found  # чужая цель


async def test_bad_targets_secrets_and_sizes_are_rejected(sessionmaker):
    async def refused(code, *args):
        with pytest.raises(SwarmError) as caught:
            await publish(sessionmaker, *args)
        assert caught.value.code is code, caught.value

    await refused(ErrorCode.validation_error, "role", "claim", "текст")
    await refused(ErrorCode.validation_error, "subrole", "coder:source-review", "текст")
    await refused(ErrorCode.validation_error, "common", "common", "   ")
    await refused(ErrorCode.validation_error, "common", "common", "x" * 70000)
    await refused(ErrorCode.validation_error, "common", "common", "ключ sk-" + "a1B2" * 12)
    await refused(ErrorCode.not_found, "role", "coder", "текст", "5")  # правка несуществующей цели с revision
    await publish(sessionmaker, "common", "common", "первая")
    await refused(ErrorCode.stale_revision, "common", "common", "вторая", None)


async def test_versions_and_bundles_are_append_only(sessionmaker, owner_sessionmaker):
    await seed(sessionmaker)
    await bundle(sessionmaker)
    for table in ("prompt_versions", "prompt_bundles"):
        async with transaction(owner_sessionmaker) as session:
            with pytest.raises(Exception, match="B21"):
                await session.execute(text(f"DELETE FROM {table}"))


async def test_a_missing_prompt_means_no_bundle(sessionmaker):
    with pytest.raises(SwarmError) as caught:
        await bundle(sessionmaker)
    assert caught.value.code is ErrorCode.not_found


async def test_two_parallel_first_publications_of_one_target_are_ordered_not_conflicting(sessionmaker):
    async def publish_first(text):
        async with transaction(sessionmaker) as session:
            return await prompts.publish(session, kind="role", name="researcher", content=text, author_id=OWNER, expected_revision=None)

    results = await asyncio.gather(publish_first("первая"), publish_first("вторая"), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, Exception)]
    failed = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1 and len(failed) == 1 and failed[0].code is ErrorCode.stale_revision  # проигравший получает CAS-ответ
