"""C17: descriptor-safe owner files, version history and compare-and-swap saves."""

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from swarmdeck.core.models.artifacts import ArtifactRow
from swarmdeck.services.artifacts import ArtifactStorage, get_artifact_meta, open_artifact
from swarmdeck.services.files import (
    finalize_file_write,
    get_file_meta,
    history,
    list_files,
    publish_file_write,
    read_file,
    register_file,
    write_file,
)
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=601)
ROOT_ID = uuid.UUID(int=701)


def workspace(tmp_path, name="notes.md", content="first\n"):
    root = tmp_path / "workspace"
    root.mkdir(parents=True)
    (root / name).write_text(content, encoding="utf-8")
    return root, {ROOT_ID: root}


async def register(sessionmaker, storage, roots, name="notes.md", classification="owner_private"):
    async with sessionmaker() as session:
        metadata = await register_file(
            session,
            storage,
            roots,
            owner_id=OWNER,
            root_id=ROOT_ID,
            relative_name=name,
            classification=classification,
        )
        await session.commit()
    async with sessionmaker() as session:
        stored = await get_file_meta(
            session, roots, owner_id=OWNER, file_id=metadata.file_id
        )
        await session.commit()
    assert stored == metadata
    return metadata


async def save_version(sessionmaker, storage, roots, metadata, *, text, expected_revision="1"):
    async with sessionmaker() as session:
        pending = await write_file(
            session,
            storage,
            roots,
            metadata,
            owner_id=OWNER,
            expected_revision=expected_revision,
            expected_digest=metadata.content_digest,
            text=text,
        )
        await session.commit()
    publish_file_write(roots, pending)
    async with sessionmaker() as session:
        result = await finalize_file_write(session, pending)
        await session.commit()
    return result


async def test_save_is_cas_published_and_previous_revision_is_an_artifact(
    sessionmaker, tmp_path, recorded_events
):
    root, roots = workspace(tmp_path)
    storage = ArtifactStorage(tmp_path / "artifact-store")
    initial = await register(sessionmaker, storage, roots)

    async with sessionmaker() as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                text("UPDATE protected_files SET relative_name = 'outside.txt' WHERE file_id = CAST(:id AS uuid)"),
                {"id": initial.file_id},
            )
        await session.rollback()

    async with sessionmaker() as session:
        current, value = await read_file(
            session, roots, owner_id=OWNER, file_id=initial.file_id
        )
        assert current == initial
        assert value == "first\n"
        versions = await history(session, roots, owner_id=OWNER, file_id=initial.file_id)
        assert len(versions) == 1
        await session.commit()

    async with sessionmaker() as session:
        pending = await write_file(
            session,
            storage,
            roots,
            initial,
            owner_id=OWNER,
            expected_revision="1",
            expected_digest=initial.content_digest,
            text="second\n",
        )
        assert session.in_transaction()
        await session.commit()

    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await read_file(session, roots, owner_id=OWNER, file_id=initial.file_id)
        assert caught.value.code is ErrorCode.state_conflict
        await session.rollback()

    publish_file_write(roots, pending)
    async with sessionmaker() as session:
        updated = await finalize_file_write(session, pending)
        await session.commit()
    assert updated.revision == "2"
    assert (root / "notes.md").read_text(encoding="utf-8") == "second\n"

    async with sessionmaker() as session:
        metadata, value = await read_file(
            session, roots, owner_id=OWNER, file_id=initial.file_id
        )
        versions = await history(session, roots, owner_id=OWNER, file_id=initial.file_id)
        first_artifact_id = await session.scalar(
            select(ArtifactRow.artifact_id).where(
                ArtifactRow.owner_id == OWNER,
                ArtifactRow.content_digest == versions[0].content_digest,
            )
        )
        previous_artifact = await get_artifact_meta(
            session, owner_id=OWNER, artifact_id=first_artifact_id
        )
        await session.commit()
    assert metadata.revision == "2"
    assert value == "second\n"
    assert [item.revision for item in versions] == ["1", "2"]
    with open_artifact(storage, previous_artifact) as stream:
        assert stream.read() == b"first\n"


async def test_two_concurrent_saves_with_same_revision_have_one_winner(
    sessionmaker, tmp_path, recorded_events
):
    workspace(tmp_path)
    roots = {ROOT_ID: tmp_path / "workspace"}
    storage = ArtifactStorage(tmp_path / "artifact-store")
    initial = await register(sessionmaker, storage, roots)
    first_ready = asyncio.Event()
    second_started = asyncio.Event()
    allow_first_commit = asyncio.Event()

    async def first_writer():
        async with sessionmaker() as session:
            pending = await write_file(
                session,
                storage,
                roots,
                initial,
                owner_id=OWNER,
                expected_revision="1",
                expected_digest=initial.content_digest,
                text="winner\n",
            )
            first_ready.set()
            await allow_first_commit.wait()
            await session.commit()
        publish_file_write(roots, pending)
        async with sessionmaker() as session:
            await finalize_file_write(session, pending)
            await session.commit()
        return "saved"

    async def second_writer():
        await first_ready.wait()
        second_started.set()
        async with sessionmaker() as session:
            try:
                pending = await write_file(
                    session,
                    storage,
                    roots,
                    initial,
                    owner_id=OWNER,
                    expected_revision="1",
                    expected_digest=initial.content_digest,
                    text="loser\n",
                )
            except SwarmError as exc:
                await session.rollback()
                return exc.code
            await session.commit()
        publish_file_write(roots, pending)
        async with sessionmaker() as session:
            await finalize_file_write(session, pending)
            await session.commit()
        return "saved"

    first = asyncio.create_task(first_writer())
    await first_ready.wait()
    second = asyncio.create_task(second_writer())
    await second_started.wait()
    allow_first_commit.set()
    outcomes = await asyncio.gather(first, second)
    assert outcomes.count("saved") == 1
    assert outcomes.count(ErrorCode.stale_revision) == 1
    assert (roots[ROOT_ID] / "notes.md").read_text(encoding="utf-8") == "winner\n"


async def test_secret_files_are_not_visible_to_model_safe_reads(
    sessionmaker, tmp_path, recorded_events
):
    root, roots = workspace(tmp_path, name="private.txt", content="synthetic-private-value\n")
    storage = ArtifactStorage(tmp_path / "artifact-store")
    metadata = await register(sessionmaker, storage, roots, "private.txt", "secret")
    async with sessionmaker() as session:
        assert await list_files(
            session, roots, owner_id=OWNER, root_id=ROOT_ID, model_safe_only=True
        ) == []
        with pytest.raises(SwarmError) as caught:
            await read_file(
                session,
                roots,
                owner_id=OWNER,
                file_id=metadata.file_id,
                model_safe_only=True,
            )
        assert caught.value.code is ErrorCode.not_found
        with pytest.raises(SwarmError) as history_error:
            await history(
                session,
                roots,
                owner_id=OWNER,
                file_id=metadata.file_id,
                model_safe_only=True,
            )
        assert history_error.value.code is ErrorCode.not_found
        await session.rollback()
    assert (root / "private.txt").read_text(encoding="utf-8") == "synthetic-private-value\n"


async def test_symlink_to_outside_is_rejected_for_register_and_read(
    sessionmaker, tmp_path, recorded_events
):
    root, roots = workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    storage = ArtifactStorage(tmp_path / "artifact-store")
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await register_file(
                session,
                storage,
                roots,
                owner_id=OWNER,
                root_id=ROOT_ID,
                relative_name="link.txt",
            )
        assert caught.value.code is ErrorCode.forbidden
        await session.rollback()

    metadata = await register(sessionmaker, storage, roots)
    (root / "notes.md").unlink()
    (root / "notes.md").symlink_to(outside)
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await read_file(session, roots, owner_id=OWNER, file_id=metadata.file_id)
        assert caught.value.code is ErrorCode.forbidden
        await session.rollback()


async def test_secret_like_name_and_oversized_write_are_rejected_before_staging(
    sessionmaker, tmp_path, recorded_events
):
    unsafe_name = "api_key=" + "syntheticsecret000000.txt"
    root, roots = workspace(tmp_path, name=unsafe_name)
    storage = ArtifactStorage(tmp_path / "artifact-store")
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await register_file(
                session,
                storage,
                roots,
                owner_id=OWNER,
                root_id=ROOT_ID,
                relative_name=unsafe_name,
            )
        assert caught.value.code is ErrorCode.validation_error
        await session.rollback()

    root, roots = workspace(tmp_path / "large")
    metadata = await register(sessionmaker, storage, roots)
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await write_file(
                session,
                storage,
                roots,
                metadata,
                owner_id=OWNER,
                expected_revision="1",
                expected_digest=metadata.content_digest,
                text="x" * (2 * 1024 * 1024 + 1),
            )
        assert caught.value.code is ErrorCode.payload_too_large
        assert not list(root.glob(".swarmdeck-*.stage"))
        await session.rollback()
