"""C17: адресация, права, целостность, закрепления и runtime-привилегии."""

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from dontdo.guards import space
from dontdo.guards.space import FsStat
from swarmdeck.services.artifacts import (
    ArtifactStorage,
    get_artifact_meta,
    list_pins,
    list_task_artifacts,
    open_artifact,
    pin_artifact,
    put_artifact,
    unpin_artifact,
)
from swarmdeck.wire.c17_artifacts import ArtifactClassification
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=101)
CREATOR = uuid.UUID(int=201)
OTHER_OWNER = uuid.UUID(int=301)
REF = uuid.UUID(int=401)


async def save(sessionmaker, storage, *, owner=OWNER, classification="owner_private", content=b"data"):
    async with sessionmaker() as session:
        result = await put_artifact(
            session,
            storage,
            owner_id=owner,
            created_by=CREATOR,
            content=content,
            mime_type="text/plain",
            classification=classification,
        )
        await session.commit()
        return result


async def test_put_is_idempotent_and_deduplicates_only_within_owner_and_classification(
    sessionmaker, tmp_path, recorded_events
):
    trusted = uuid.UUID(int=501)
    storage = ArtifactStorage(tmp_path / "store", trusted_model_safe_producers={CREATOR, trusted})
    first = await save(sessionmaker, storage)
    repeat = await save(sessionmaker, storage)
    model_safe = await save(sessionmaker, storage, classification="model_safe")
    other_owner = await save(sessionmaker, storage, owner=OTHER_OWNER)

    assert first.artifact_id == repeat.artifact_id
    assert model_safe.artifact_id != first.artifact_id
    assert other_owner.artifact_id != first.artifact_id
    assert first.content_digest == model_safe.content_digest == other_owner.content_digest
    assert len(recorded_events) == 3
    assert "storage_key" not in first.model_dump()


async def test_deduplicated_content_remains_listed_for_each_task(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "store")
    tasks = (uuid.UUID(int=601), uuid.UUID(int=602))
    artifact_ids = []
    for task_id in tasks:
        async with sessionmaker() as session:
            result = await put_artifact(
                session,
                storage,
                owner_id=OWNER,
                created_by=CREATOR,
                content=b"same task artifact",
                mime_type="text/plain",
                task_id=task_id,
            )
            await session.commit()
            artifact_ids.append(result.artifact_id)

    assert artifact_ids[0] == artifact_ids[1]
    for task_id in tasks:
        async with sessionmaker() as session:
            listed = await list_task_artifacts(session, owner_id=OWNER, task_id=task_id)
        assert [artifact.artifact_id for artifact in listed] == [artifact_ids[0]]


async def test_storage_verifies_digest_and_size_before_read(sessionmaker, tmp_path, recorded_events):
    storage = ArtifactStorage(tmp_path / "store")
    metadata = await save(sessionmaker, storage)
    with storage._blob_path(OWNER, ArtifactClassification.owner_private, metadata.content_digest).open(
        "wb"
    ) as blob:
        blob.write(b"tampered")

    with pytest.raises(SwarmError) as caught:
        open_artifact(storage, metadata)
    assert caught.value.code is ErrorCode.dependency_unavailable


async def test_insufficient_space_refuses_before_creating_any_blob(sessionmaker, tmp_path, monkeypatch):
    root = tmp_path / "store"
    storage = ArtifactStorage(root)
    monkeypatch.setattr(space, "statvfs", lambda _path: FsStat(0, 0))

    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await put_artifact(
                session,
                storage,
                owner_id=OWNER,
                created_by=CREATOR,
                content=b"data",
                mime_type="text/plain",
            )
        assert caught.value.code is ErrorCode.resource_wait
        assert not session.in_transaction()
    assert list(root.iterdir()) == []


async def test_limit_is_rejected_without_truncation_or_disk_write(sessionmaker, tmp_path):
    root = tmp_path / "store"
    storage = ArtifactStorage(root)
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await put_artifact(
                session,
                storage,
                owner_id=OWNER,
                created_by=CREATOR,
                content=b"three",
                mime_type="text/plain",
                max_bytes=2,
            )
        assert caught.value.code is ErrorCode.payload_too_large
        assert not session.in_transaction()
    assert list(root.iterdir()) == []


async def test_secret_is_not_ordinary_read_and_foreign_equals_missing(
    sessionmaker, tmp_path, recorded_events
):
    storage = ArtifactStorage(tmp_path / "store")
    secret = await save(sessionmaker, storage, classification="secret", content=b"synthetic-token")
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as secret_error:
            await get_artifact_meta(session, owner_id=OWNER, artifact_id=secret.artifact_id)
        assert secret_error.value.code is ErrorCode.not_found
        secret_meta = await get_artifact_meta(
            session, owner_id=OWNER, artifact_id=secret.artifact_id, include_secret=True
        )
        await session.commit()
    with pytest.raises(SwarmError) as read_error:
        open_artifact(storage, secret_meta)
    assert read_error.value.code is ErrorCode.forbidden

    missing = str(uuid.UUID(int=999))
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as foreign_error:
            await get_artifact_meta(session, owner_id=OTHER_OWNER, artifact_id=secret.artifact_id)
        with pytest.raises(SwarmError) as missing_error:
            await get_artifact_meta(session, owner_id=OWNER, artifact_id=missing)
    assert foreign_error.value.code is missing_error.value.code is ErrorCode.not_found


async def test_pin_count_is_scoped_and_runtime_cannot_delete_artifacts(
    sessionmaker, tmp_path, recorded_events
):
    storage = ArtifactStorage(tmp_path / "store")
    artifact = await save(sessionmaker, storage)
    async with sessionmaker() as session:
        await pin_artifact(
            session,
            owner_id=OWNER,
            artifact_id=artifact.artifact_id,
            kind="favorite",
            ref_id=REF,
        )
        await pin_artifact(
            session,
            owner_id=OWNER,
            artifact_id=artifact.artifact_id,
            kind="favorite",
            ref_id=REF,
        )
        await session.commit()
    async with sessionmaker() as session:
        assert len(await list_pins(session, owner_id=OWNER, artifact_id=artifact.artifact_id)) == 1
        with pytest.raises(DBAPIError):
            await session.execute(
                text("DELETE FROM artifacts WHERE artifact_id = CAST(:artifact_id AS uuid)"),
                {"artifact_id": artifact.artifact_id},
            )
        await session.rollback()
    async with sessionmaker() as session:
        assert len(await list_pins(session, owner_id=OWNER, artifact_id=artifact.artifact_id)) == 1
        assert (await get_artifact_meta(
            session, owner_id=OWNER, artifact_id=artifact.artifact_id
        )).artifact_id == artifact.artifact_id
        await unpin_artifact(
            session,
            owner_id=OWNER,
            artifact_id=artifact.artifact_id,
            kind="favorite",
            ref_id=REF,
        )
        await session.commit()
    async with sessionmaker() as session:
        assert await list_pins(session, owner_id=OWNER, artifact_id=artifact.artifact_id) == []


async def test_model_safe_requires_server_configured_producer(sessionmaker, tmp_path):
    storage = ArtifactStorage(tmp_path / "store")
    async with sessionmaker() as session:
        with pytest.raises(SwarmError) as caught:
            await put_artifact(
                session,
                storage,
                owner_id=OWNER,
                created_by=CREATOR,
                content=b"safe",
                mime_type="text/plain",
                classification=ArtifactClassification.model_safe,
            )
        assert caught.value.code is ErrorCode.forbidden
        assert not session.in_transaction()


async def test_content_metadata_updates_are_rejected_even_for_table_owner(
    owner_sessionmaker, sessionmaker, tmp_path, recorded_events
):
    storage = ArtifactStorage(tmp_path / "store")
    artifact = await save(sessionmaker, storage)
    async with owner_sessionmaker() as session:
        with pytest.raises(DBAPIError):
            await session.execute(
                text("UPDATE artifacts SET bytes = bytes + 1 WHERE artifact_id = CAST(:id AS uuid)"),
                {"id": artifact.artifact_id},
            )
        await session.rollback()
