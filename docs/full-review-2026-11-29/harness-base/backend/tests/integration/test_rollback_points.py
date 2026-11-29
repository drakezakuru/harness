from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import text

from swarmdeck.services import approvals, rollback
from swarmdeck.services.artifacts import ArtifactStorage, put_artifact
from swarmdeck.services.rollback import DomainCapture, DomainRevert, RollbackContext
from swarmdeck.testing.factories import make_operation, make_run, make_task
from swarmdeck.wire.c21_rollback import RollbackCaptureDTO
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture
def available_filesystem_capacity(monkeypatch):
    monkeypatch.setattr(
        rollback.os,
        "statvfs",
        lambda _path: SimpleNamespace(f_bavail=1024, f_frsize=4096, f_favail=1024),
    )


async def _seed_task_run(owner_engine):
    async with owner_engine.begin() as conn:
        task_id = await make_task(conn)
        run_id = await make_run(conn, task_id)
    return task_id, run_id


def _files_request(task_id: uuid.UUID, *, paths=("work.txt",), allowlist=("work.txt",)):
    return RollbackCaptureDTO(
        scope="task",
        reason="до изменения workspace",
        trigger="pre_workspace_bulk",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["files"],
        paths=list(paths),
        allowlist=list(allowlist),
    )


async def _capture(sessionmaker, task_id, workspace_root, snapshot_root, *, paths=("work.txt",), allowlist=("work.txt",), handlers=None):
    async with sessionmaker.begin() as session:
        return await rollback.capture_rollback_point(
            session,
            _files_request(task_id, paths=paths, allowlist=allowlist),
            workspace_root=workspace_root,
            snapshot_root=snapshot_root,
            handlers=handlers,
        )


@pytest.mark.usefixtures("available_filesystem_capacity")
async def test_r21_restores_agent_file_keeps_owner_work_and_reports_external_effect(
    owner_engine, sessionmaker, tmp_path: Path, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    (workspace / "work.txt").write_text("before", encoding="utf-8")
    (workspace / "owner.txt").write_text("owner before", encoding="utf-8")
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    assert point.state == "ready" and point.file_snapshot_ref == f"snap://{point.rollback_point_id}"

    (workspace / "work.txt").write_text("agent mutation", encoding="utf-8")
    (workspace / "owner.txt").write_text("owner dirty work", encoding="utf-8")
    async with owner_engine.begin() as conn:
        operation_id = await make_operation(
            conn,
            task_id=task_id,
            safety="nonrepeatable",
            state="dispatched",
        )
    revert_id = uuid.uuid4()
    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=revert_id,
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
            workspace_root=workspace,
            snapshot_root=snapshots,
            allowlist=("work.txt",),
        )
    assert receipt.state == "partial"
    assert receipt.reverted_domains == ["files"]
    assert receipt.unreverted_effect_ids == [str(operation_id)]
    assert (workspace / "work.txt").read_text(encoding="utf-8") == "before"
    assert (workspace / "owner.txt").read_text(encoding="utf-8") == "owner dirty work"

    (workspace / "work.txt").write_text("later mutation", encoding="utf-8")
    async with sessionmaker.begin() as session:
        replay = await rollback.revert_rollback_point(
            session,
            revert_id=revert_id,
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
            workspace_root=workspace,
            snapshot_root=snapshots,
            allowlist=("work.txt",),
        )
    assert replay == receipt
    assert (workspace / "work.txt").read_text(encoding="utf-8") == "later mutation"
    async with owner_engine.connect() as conn:
        operation_state = await conn.scalar(
            text("SELECT state FROM external_operations WHERE operation_id=:id"),
            {"id": operation_id},
        )
    assert operation_state == "dispatched"
    assert "rollback.reverted" in [item.event_type for item in recorded_events]


@pytest.mark.usefixtures("available_filesystem_capacity")
async def test_stale_revision_refuses_to_touch_files(owner_engine, sessionmaker, tmp_path: Path, recorded_events):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    target = workspace / "work.txt"
    target.write_text("before", encoding="utf-8")
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    target.write_text("newer mutation", encoding="utf-8")
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("UPDATE tasks SET revision=revision+1, updated_at=now() WHERE id=:id"),
            {"id": task_id},
        )

    with pytest.raises(SwarmError) as caught:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=uuid.uuid4(),
                rollback_point_id=uuid.UUID(point.rollback_point_id),
                expected_revision="1",
                workspace_root=workspace,
                snapshot_root=snapshots,
                allowlist=("work.txt",),
            )
    assert caught.value.code == ErrorCode.stale_revision
    assert target.read_text(encoding="utf-8") == "newer mutation"


async def test_capture_without_capacity_or_policy_is_invalid_and_unrevertable(
    owner_engine, sessionmaker, tmp_path: Path, monkeypatch, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    (workspace / "work.txt").write_text("before", encoding="utf-8")

    monkeypatch.setattr(
        rollback.os,
        "statvfs",
        lambda _path: SimpleNamespace(f_bavail=0, f_frsize=4096, f_favail=0),
    )
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    assert point.state == "invalid"
    with pytest.raises(SwarmError) as no_space:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=uuid.uuid4(),
                rollback_point_id=uuid.UUID(point.rollback_point_id),
                expected_revision="1",
                workspace_root=workspace,
                snapshot_root=snapshots,
                allowlist=("work.txt",),
            )
    assert no_space.value.code == ErrorCode.state_conflict

    disabled_request = _files_request(task_id)
    disabled_request = disabled_request.model_copy(update={"policy_enabled": False})
    async with sessionmaker.begin() as session:
        disabled = await rollback.capture_rollback_point(
            session, disabled_request, workspace_root=workspace, snapshot_root=snapshots
        )
    assert disabled.state == "invalid"
    with pytest.raises(SwarmError) as disabled_revert:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=uuid.uuid4(),
                rollback_point_id=uuid.UUID(disabled.rollback_point_id),
                expected_revision="1",
                workspace_root=workspace,
                snapshot_root=snapshots,
                allowlist=("work.txt",),
            )
    assert disabled_revert.value.code == ErrorCode.state_conflict


async def test_a_file_above_the_snapshot_limit_makes_the_point_invalid_instead_of_filling_memory(
    owner_engine, sessionmaker, tmp_path: Path, monkeypatch
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace, snapshots = tmp_path / "agent", tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    (workspace / "work.txt").write_text("x" * 100, encoding="utf-8")
    monkeypatch.setattr(rollback, "FILE_SNAPSHOT_LIMIT", 50)
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    assert point.state == "invalid" and not list(snapshots.iterdir())


async def test_capture_rejects_traversal_and_symlink_escape(
    owner_engine, sessionmaker, tmp_path: Path, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    outside = tmp_path / "owner.txt"
    outside.write_text("owner", encoding="utf-8")
    (workspace / "escape").symlink_to(outside)

    for unsafe_path in ("../owner.txt", "escape"):
        with pytest.raises(SwarmError) as caught:
            await _capture(
                sessionmaker,
                task_id,
                workspace,
                snapshots,
                paths=(unsafe_path,),
                allowlist=(unsafe_path,),
            )
        assert caught.value.code == ErrorCode.forbidden
    assert outside.read_text(encoding="utf-8") == "owner"

    snapshot_storage = tmp_path / "snapshot-storage"
    (snapshot_storage / "nested").mkdir(parents=True)
    snapshot_alias = tmp_path / "snapshot-alias"
    snapshot_alias.symlink_to(snapshot_storage, target_is_directory=True)
    with pytest.raises(SwarmError) as escaped_snapshot:
        await _capture(
            sessionmaker,
            task_id,
            workspace,
            snapshot_alias / "nested",
        )
    assert escaped_snapshot.value.code == ErrorCode.forbidden


class BeforeImageRows:
    async def capture(self, session, context: RollbackContext) -> DomainCapture:
        del context
        row = (
            await session.execute(
                text("SELECT id, value, revision FROM rollback_test_rows WHERE id=1")
            )
        ).mappings().one()
        return DomainCapture(
            {
                "rows": [
                    {
                        "table": "rollback_test_rows",
                        "pk": row["id"],
                        "before_image": dict(row),
                    }
                ]
            }
        )

    async def revert(
        self, session, context: RollbackContext, manifest: dict[str, Any]
    ) -> DomainRevert:
        del context
        for item in manifest["rows"]:
            before = item["before_image"]
            current = (
                await session.execute(
                    text("SELECT id, value, revision FROM rollback_test_rows WHERE id=:id"),
                    {"id": item["pk"]},
                )
            ).mappings().one_or_none()
            if current is None or current["revision"] != before["revision"]:
                return DomainRevert(False, "row_changed_after_point")
            await session.execute(
                text(
                    "UPDATE rollback_test_rows SET value=:value "
                    "WHERE id=:id AND revision=:revision"
                ),
                {"value": before["value"], "id": item["pk"], "revision": before["revision"]},
            )
        return DomainRevert(True)


async def test_db_rows_handler_uses_before_image_only_when_row_revision_matches(
    owner_engine, sessionmaker, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    async with owner_engine.begin() as conn:
        await conn.execute(
            text(
                "CREATE TABLE rollback_test_rows (id integer PRIMARY KEY, value text NOT NULL, "
                "revision integer NOT NULL)"
            )
        )
        await conn.execute(text("GRANT SELECT, UPDATE ON rollback_test_rows TO swarmdeck_runtime"))
        await conn.execute(
            text("INSERT INTO rollback_test_rows (id, value, revision) VALUES (1, 'before', 1)")
        )
    handler = BeforeImageRows()
    first_request = RollbackCaptureDTO(
        scope="task",
        reason="before rows",
        trigger="pre_rows",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["db_rows"],
    )
    async with sessionmaker.begin() as session:
        first = await rollback.capture_rollback_point(
            session, first_request, handlers={"db_rows": handler}
        )
    async with sessionmaker.begin() as session:
        unchanged = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(first.rollback_point_id),
            expected_revision="1",
            handlers={"db_rows": handler},
        )
    assert unchanged.state == "reverted" and unchanged.reverted_domains == ["db_rows"]

    async with sessionmaker.begin() as session:
        second = await rollback.capture_rollback_point(
            session, first_request, handlers={"db_rows": handler}
        )
    async with owner_engine.begin() as conn:
        await conn.execute(
            text("UPDATE rollback_test_rows SET value='agent edit', revision=revision+1 WHERE id=1")
        )
    async with sessionmaker.begin() as session:
        conflict = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(second.rollback_point_id),
            expected_revision="1",
            handlers={"db_rows": handler},
        )
    assert conflict.state == "partial"
    assert [item.model_dump() for item in conflict.skipped_domains] == [
        {"domain": "db_rows", "reason": "row_changed_after_point"}
    ]
    async with owner_engine.connect() as conn:
        value = await conn.scalar(text("SELECT value FROM rollback_test_rows WHERE id=1"))
    assert value == "agent edit"


async def test_db_rows_default_handler_snapshots_allowlisted_rows_and_preview_is_read_only(
    owner_engine, sessionmaker, tmp_path
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    owner_id = uuid.uuid4()
    storage = ArtifactStorage(tmp_path / "artifact-store")

    async def add_artifact_link(content: bytes) -> uuid.UUID:
        async with sessionmaker() as session:
            artifact = await put_artifact(
                session,
                storage,
                owner_id=owner_id,
                created_by=owner_id,
                content=content,
                mime_type="text/plain",
                task_id=task_id,
            )
            await session.commit()
        return artifact.artifact_id

    artifact_id = await add_artifact_link(b"first artifact")
    request = RollbackCaptureDTO(
        scope="task",
        reason="before task row change",
        trigger="pre_step",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["db_rows"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, request)
        point_row = await session.get(rollback.RollbackPoint, uuid.UUID(point.rollback_point_id))
    assert point.state == "ready"
    assert point_row is not None
    assert point_row.manifest["db_rows"]["table"] == "artifact_tasks"
    assert point_row.manifest["db_rows"]["rows"][0]["artifact_id"] == str(artifact_id)

    async with sessionmaker.begin() as session:
        preview = await rollback.preview_rollback_point(
            session,
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
        )
        assert preview["domains"] == [
            {
                "domain": "db_rows",
                "available": True,
                "table": "artifact_tasks",
                "snapshot_rows": 1,
                "current_rows": 1,
                "conflict": False,
            }
        ]

    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
        )
    assert receipt.state == "reverted" and receipt.reverted_domains == ["db_rows"]

    async with sessionmaker.begin() as session:
        second_point = await rollback.capture_rollback_point(session, request)
    await add_artifact_link(b"second artifact")
    async with sessionmaker.begin() as session:
        preview = await rollback.preview_rollback_point(
            session,
            rollback_point_id=uuid.UUID(second_point.rollback_point_id),
            expected_revision="1",
        )
    assert preview["domains"][0]["conflict"] is True

    async with sessionmaker.begin() as session:
        conflict = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(second_point.rollback_point_id),
            expected_revision="1",
        )
    assert conflict.state == "partial"
    assert [item.model_dump() for item in conflict.skipped_domains] == [
        {"domain": "db_rows", "reason": "row_changed_after_point"}
    ]
    async with owner_engine.connect() as conn:
        count = await conn.scalar(
            text("SELECT count(*) FROM artifact_tasks WHERE task_id=:task_id"),
            {"task_id": task_id},
        )
    assert count == 2


class IncompatibleSchema:
    async def capture(self, session, context: RollbackContext) -> DomainCapture:
        del session, context
        return DomainCapture({"compatible": False})

    async def revert(
        self, session, context: RollbackContext, manifest: dict[str, Any]
    ) -> DomainRevert:
        del session, context, manifest
        return DomainRevert(False, "incompatible_schema")


async def test_unregistered_and_incompatible_domains_are_partial_not_reverted(
    owner_engine, sessionmaker, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    config_request = RollbackCaptureDTO(
        scope="task",
        reason="before config",
        trigger="pre_config",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["config"],
    )
    async with sessionmaker.begin() as session:
        config_point = await rollback.capture_rollback_point(session, config_request)
    async with sessionmaker.begin() as session:
        config_receipt = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(config_point.rollback_point_id),
            expected_revision="1",
        )
    assert config_receipt.state == "partial"
    assert [item.model_dump() for item in config_receipt.skipped_domains] == [
        {"domain": "config", "reason": "handler_unavailable"}
    ]

    schema_request = config_request.model_copy(update={"domains": ["db_schema"]})
    async with sessionmaker.begin() as session:
        schema_point = await rollback.capture_rollback_point(
            session, schema_request, handlers={"db_schema": IncompatibleSchema()}
        )
    async with sessionmaker.begin() as session:
        schema_receipt = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(schema_point.rollback_point_id),
            expected_revision="1",
            handlers={"db_schema": IncompatibleSchema()},
        )
    assert schema_receipt.state == "partial"
    assert schema_receipt.state != "reverted"
    assert [item.model_dump() for item in schema_receipt.skipped_domains] == [
        {"domain": "db_schema", "reason": "incompatible_schema"}
    ]


async def test_run_task_revert_requires_owner_and_release_requires_approval(
    owner_engine, sessionmaker, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    request = RollbackCaptureDTO(
        scope="task",
        reason="before config",
        trigger="pre_config",
        task_id=str(task_id),
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["config"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, request)
    with pytest.raises(SwarmError) as denied:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=uuid.uuid4(),
                rollback_point_id=uuid.UUID(point.rollback_point_id),
                expected_revision="1",
                owner_action=False,
            )
    assert denied.value.code == ErrorCode.forbidden

    system_request = RollbackCaptureDTO(
        scope="system",
        reason="before config",
        trigger="pre_config",
        task_id=None,
        run_id=None,
        release_id=None,
        consistency_epoch="1",
        expected_revision="1",
        domains=["config"],
    )
    async with sessionmaker.begin() as session:
        system_point = await rollback.capture_rollback_point(session, system_request)
    revert_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    with pytest.raises(SwarmError) as approval:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=revert_id,
                rollback_point_id=uuid.UUID(system_point.rollback_point_id),
                expected_revision="1",
                owner_id=owner_id,
                approval_id=None,
            )
    assert approval.value.code == ErrorCode.approval_required
    target = rollback.revert_approval_target(
        revert_id,
        uuid.UUID(system_point.rollback_point_id),
        "1",
    )
    async with sessionmaker.begin() as session:
        c05_approval = await approvals.create_approval(
            session, owner_id=owner_id, target=target, approved=True
        )
    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=revert_id,
            rollback_point_id=uuid.UUID(system_point.rollback_point_id),
            expected_revision="1",
            owner_id=owner_id,
            approval_id=c05_approval.approval_id,
        )
    assert receipt.state == "partial"



async def test_release_revert_consumes_c05_approval(sessionmaker, recorded_events):
    request = RollbackCaptureDTO(
        scope="release",
        reason="before release change",
        trigger="pre_release",
        task_id=None,
        run_id=None,
        release_id=str(uuid.uuid4()),
        consistency_epoch="1",
        expected_revision="1",
        domains=["config"],
    )
    async with sessionmaker.begin() as session:
        point = await rollback.capture_rollback_point(session, request)

    revert_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    rollback_point_id = uuid.UUID(point.rollback_point_id)
    with pytest.raises(SwarmError) as denied:
        async with sessionmaker.begin() as session:
            await rollback.revert_rollback_point(
                session,
                revert_id=revert_id,
                rollback_point_id=rollback_point_id,
                expected_revision="1",
                owner_id=owner_id,
                approval_id=None,
            )
    assert denied.value.code == ErrorCode.approval_required

    target = rollback.revert_approval_target(revert_id, rollback_point_id, "1")
    async with sessionmaker.begin() as session:
        approval = await approvals.create_approval(
            session, owner_id=owner_id, target=target, approved=True
        )
    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=revert_id,
            rollback_point_id=rollback_point_id,
            expected_revision="1",
            owner_id=owner_id,
            approval_id=approval.approval_id,
        )
    assert receipt.state == "partial"


@pytest.mark.usefixtures("available_filesystem_capacity")
async def test_revert_rejects_snapshot_manifest_path_traversal(
    owner_engine, sessionmaker, tmp_path: Path, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    target = workspace / "work.txt"
    target.write_text("before", encoding="utf-8")
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    snapshot_dir = snapshots / point.rollback_point_id
    traversal_dir = snapshot_dir / "file-.."
    traversal_dir.mkdir()
    outside = tmp_path / "outside-snapshot.txt"
    outside.write_text("before", encoding="utf-8")
    malicious_key = "file-../../../../outside-snapshot.txt"
    assert (snapshot_dir / malicious_key).resolve(strict=False) == outside

    async with owner_engine.begin() as conn:
        manifest = await conn.scalar(
            text("SELECT manifest FROM rollback_points WHERE rollback_point_id=:id"),
            {"id": uuid.UUID(point.rollback_point_id)},
        )
        manifest["files"]["entries"][0]["key"] = malicious_key
        await conn.execute(
            text(
                "UPDATE rollback_points SET manifest=CAST(:manifest AS jsonb) "
                "WHERE rollback_point_id=:id"
            ),
            {"manifest": json.dumps(manifest), "id": uuid.UUID(point.rollback_point_id)},
        )

    target.write_text("agent mutation", encoding="utf-8")
    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
            workspace_root=workspace,
            snapshot_root=snapshots,
            allowlist=("work.txt",),
        )
    assert receipt.state == "partial"
    assert [item.model_dump() for item in receipt.skipped_domains] == [
        {"domain": "files", "reason": "manifest_invalid"}
    ]
    assert target.read_text(encoding="utf-8") == "agent mutation"
    assert outside.read_text(encoding="utf-8") == "before"


@pytest.mark.usefixtures("available_filesystem_capacity")
async def test_revert_rejects_snapshot_symlink_escape(
    owner_engine, sessionmaker, tmp_path: Path, recorded_events
):
    task_id, _run_id = await _seed_task_run(owner_engine)
    workspace = tmp_path / "agent"
    snapshots = tmp_path / "snapshots"
    workspace.mkdir()
    snapshots.mkdir()
    target = workspace / "work.txt"
    target.write_text("before", encoding="utf-8")
    point = await _capture(sessionmaker, task_id, workspace, snapshots)
    snapshot_dir = snapshots / point.rollback_point_id
    external_snapshot = tmp_path / "external-snapshot"
    external_snapshot.mkdir()
    (external_snapshot / "file-000000").write_bytes(
        (snapshot_dir / "file-000000").read_bytes()
    )
    snapshot_dir.rename(tmp_path / "captured-snapshot")
    snapshot_dir.symlink_to(external_snapshot, target_is_directory=True)

    target.write_text("agent mutation", encoding="utf-8")
    async with sessionmaker.begin() as session:
        receipt = await rollback.revert_rollback_point(
            session,
            revert_id=uuid.uuid4(),
            rollback_point_id=uuid.UUID(point.rollback_point_id),
            expected_revision="1",
            workspace_root=workspace,
            snapshot_root=snapshots,
            allowlist=("work.txt",),
        )
    assert receipt.state == "partial"
    assert [item.model_dump() for item in receipt.skipped_domains] == [
        {"domain": "files", "reason": "snapshot_unsafe"}
    ]
    assert target.read_text(encoding="utf-8") == "agent mutation"
