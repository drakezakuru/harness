"""A2 stage03 без БД: серверная файловая граница на реальной файловой системе и сборка маршрутов/admission."""

from __future__ import annotations

import hashlib
import os
import stat
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness.workspace_manifest import canonical_bytes, digest_of_bytes, parse_entries

from dontdo.guards import harness_workspace as guard
from swarmdeck.services import harness_bindings, harness_context, workspace_revisions
from swarmdeck.services.harness_workspace_store import MarkerConflict, StoreError, WorkspaceStore
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER, NODE, UPLOAD = (uuid.UUID(int=i) for i in (9301, 9302, 9303))
STAGING = "stg-" + "b" * 32
LOCATOR = f"{OWNER}/{NODE}/{STAGING}"
FILES = {"src/a.py": (b"print('a')\n", 0o644), "bin/run.sh": (b"#!/bin/sh\n", 0o755), "README": (b"hello", 0o600)}


def entries_for(files):
    return parse_entries(
        {"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest(), "mode": m} for p, (b, m) in files.items()
    )


def write_tree(root, files):
    for rel, (data, mode) in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.chmod(path, mode)


@pytest.fixture
def store(tmp_path):
    return WorkspaceStore(tmp_path / "root")


@pytest.fixture
def staged(store):
    staging = store.root / "staging" / LOCATOR
    staging.mkdir(parents=True)
    write_tree(staging, FILES)
    return staging


def freeze(store, entries, generation=2):
    finding, tmp = store.stage_copy(LOCATOR, STAGING, entries)
    if finding.ok:
        store.promote_frozen(tmp, UPLOAD, generation)
    return finding


def test_complete_tree_is_read_hashed_and_frozen_readonly(store, staged):
    entries = entries_for(FILES)
    finding = freeze(store, entries)
    assert finding.ok and finding.digest == digest_of_bytes(canonical_bytes(entries))
    assert (finding.files, finding.total_bytes) == (3, sum(len(b) for b, _ in FILES.values()))
    frozen = store.root / "frozen" / f"{UPLOAD}.g2"
    for rel, (data, mode) in FILES.items():
        assert (frozen / rel).read_bytes() == data
        assert stat.S_IMODE((frozen / rel).stat().st_mode) == (mode & 0o555) | 0o400
    assert not os.access(frozen / "src", os.W_OK) or os.geteuid() == 0
    assert store.check_frozen(UPLOAD, 2, entries).ok


@pytest.mark.parametrize("mutation,code", [
    (lambda root: (root / "src/a.py").write_bytes(b"print('X')\n"), "content_mismatch"),
    (lambda root: (root / "src/a.py").write_bytes(b"short"), "size_mismatch"),
    (lambda root: (root / "src/a.py").write_bytes(b"print('a')\n" + b"x"), "size_mismatch"),
    (lambda root: (root / "README").unlink(), "missing_file"),
    (lambda root: (root / "extra.txt").write_bytes(b"x"), "extra_file"),
    (lambda root: os.chmod(root / "README", 0o644), "mode_mismatch"),
    (lambda root: (root / "empty").mkdir(), "extra_dir"),
    (lambda root: os.symlink("/etc/hostname", root / "link"), "unsupported_entry"),
    (lambda root: os.link(root / "README", root / "src/hard"), "unsupported_entry"),
    (lambda root: os.link(root / "README", root / "README.alias") or (root / "src/a.py").unlink(), "unsupported_entry"),
])
def test_verify_detects_addition_omission_and_change_and_leaves_no_copy(store, staged, mutation, code):
    entries = entries_for(FILES)
    mutation(staged)
    finding, tmp = store.stage_copy(LOCATOR, STAGING, entries)
    assert not finding.ok and finding.digest is None and tmp is None
    assert finding.code == code
    assert list((store.root / "frozen").iterdir()) == []


def test_missing_staging_tree_is_not_verified(store):
    finding, tmp = store.stage_copy(LOCATOR, STAGING, entries_for(FILES))
    assert (finding.ok, finding.code, tmp) == (False, "missing_tree", None)


def test_staging_change_after_freeze_cannot_reach_published_bytes(store, staged):
    entries = entries_for(FILES)
    finding = freeze(store, entries)
    (staged / "src/a.py").write_bytes(b"tampered after verify")  # writer продолжает менять staging
    digest = finding.digest
    ref = guard.registry_ref(UPLOAD, 2)
    store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    store.finalize_publish(ref, UPLOAD, 2, digest)
    assert (store.published_path(ref) / "src/a.py").read_bytes() == FILES["src/a.py"][0]
    assert store.inspect_published(ref, UPLOAD, 2, digest, entries) == "published"


def test_tampered_frozen_copy_is_refused_before_publish(store, staged):
    entries = entries_for(FILES)
    digest = freeze(store, entries).digest
    frozen = store.root / "frozen" / f"{UPLOAD}.g2"
    os.chmod(frozen / "src", 0o700)
    os.chmod(frozen / "src/a.py", 0o600)
    (frozen / "src/a.py").write_bytes(b"x")
    with pytest.raises(StoreError, match="frozen_changed"):
        store.prepare_publish(guard.registry_ref(UPLOAD, 2), UPLOAD, 2, digest, entries)
    assert not (store.root / "published" / guard.registry_ref(UPLOAD, 2)).exists()


def test_publish_is_two_step_idempotent_and_published_tree_is_readonly(store, staged):
    entries = entries_for(FILES)
    digest = freeze(store, entries).digest
    ref = guard.registry_ref(UPLOAD, 2)
    marker = store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    assert store.inspect_published(ref, UPLOAD, 2, digest, entries) == "intent"  # marker есть, каталога нет
    assert store.prepare_publish(ref, UPLOAD, 2, digest, entries) == marker
    assert store.finalize_publish(ref, UPLOAD, 2, digest) == marker
    assert store.finalize_publish(ref, UPLOAD, 2, digest) == marker  # повтор не публикует второй раз
    assert store.prepare_publish(ref, UPLOAD, 2, digest, entries) == marker
    published = store.published_path(ref)
    assert not (store.root / "frozen" / f"{UPLOAD}.g2").exists()
    assert stat.S_IMODE(published.stat().st_mode) == 0o500
    if os.geteuid() != 0:
        with pytest.raises(PermissionError):
            (published / "new").write_bytes(b"x")
        with pytest.raises(PermissionError):
            (published / "src/a.py").write_bytes(b"x")
    assert store.read_marker(ref)["digest"] == digest


def test_foreign_marker_and_unmarked_directory_are_conflicts_not_overwritten(store, staged):
    entries = entries_for(FILES)
    digest = freeze(store, entries).digest
    ref = guard.registry_ref(UPLOAD, 2)
    (store.root / "published" / ref).mkdir()
    with pytest.raises(MarkerConflict):
        store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    assert store.inspect_published(ref, UPLOAD, 2, digest, entries) == "conflict"
    (store.root / "published" / ref).rmdir()
    store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    with pytest.raises(MarkerConflict):
        store.prepare_publish(ref, UPLOAD, 2, "f" * 64, entries)


def test_crash_after_rename_before_commit_is_adopted_on_retry(store, staged):
    entries = entries_for(FILES)
    digest = freeze(store, entries).digest
    ref = guard.registry_ref(UPLOAD, 2)
    store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    store.finalize_publish(ref, UPLOAD, 2, digest)  # «commit не случился»: на диске уже опубликовано
    assert store.prepare_publish(ref, UPLOAD, 2, digest, entries)  # activate повторяется и опирается на marker
    assert store.inspect_published(ref, UPLOAD, 2, digest, entries) == "published"


def test_published_bytes_changed_after_the_fact_are_reported(store, staged):
    entries = entries_for(FILES)
    digest = freeze(store, entries).digest
    ref = guard.registry_ref(UPLOAD, 2)
    store.prepare_publish(ref, UPLOAD, 2, digest, entries)
    store.finalize_publish(ref, UPLOAD, 2, digest)
    target = store.published_path(ref)
    os.chmod(target / "src", 0o700)
    os.chmod(target / "src/a.py", 0o600)
    (target / "src/a.py").write_bytes(b"evil")
    assert store.inspect_published(ref, UPLOAD, 2, digest, entries) == "conflict"
    with pytest.raises(MarkerConflict):
        store.prepare_publish(ref, UPLOAD, 2, digest, entries)


def test_staging_locator_cannot_escape_root(store):
    for locator in ("../x/y/z", f"{OWNER}/{NODE}/stg-" + "c" * 32, f"{OWNER}/{NODE}/../{STAGING}"):
        with pytest.raises(guard.GuardViolation):
            store.stage_copy(locator, STAGING, entries_for(FILES))


# --- admission / binding / routes wiring --------------------------------------------------------

CHAT = uuid.UUID(int=9304)


def _session(*, chat_archived=None, node_locked=True):
    scalars = [NODE if node_locked else None, SimpleNamespace(archived_at=chat_archived)]
    return SimpleNamespace(scalar=AsyncMock(side_effect=scalars))


@pytest.mark.asyncio
async def test_admission_requires_active_registry_revision_and_locks_it(monkeypatch):
    ref = guard.registry_ref(UPLOAD, 1)
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile",
                        AsyncMock(return_value=dict(enabled=True, approval_state="active")))
    lock = AsyncMock(return_value=SimpleNamespace(revision_ref=ref))
    monkeypatch.setattr(harness_context.workspace_revisions, "lock_active_revision", lock)
    context = await harness_context.validate(
        _session(), owner_id=OWNER, execution="harness", server_id=str(NODE), chat_session_id=str(CHAT),
        workspace_revision=ref)
    assert context == dict(execution="harness", server_id=str(NODE), chat_session_id=str(CHAT), workspace_revision=ref)
    lock.assert_awaited_once()
    assert lock.await_args.kwargs == dict(owner_id=OWNER, node_id=NODE, ref=ref)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ErrorCode.not_found, ErrorCode.state_conflict])
async def test_admission_propagates_registry_refusal(monkeypatch, failure):
    ref = guard.registry_ref(UPLOAD, 1)
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile",
                        AsyncMock(return_value=dict(enabled=True, approval_state="active")))
    monkeypatch.setattr(harness_context.workspace_revisions, "lock_active_revision",
                        AsyncMock(side_effect=SwarmError(failure)))
    with pytest.raises(SwarmError) as caught:
        await harness_context.validate(
            _session(), owner_id=OWNER, execution="harness", server_id=str(NODE), chat_session_id=str(CHAT),
            workspace_revision=ref)
    assert caught.value.code is failure


@pytest.mark.asyncio
async def test_admission_node_disabled_between_profile_and_lock_is_conflict(monkeypatch):
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile",
                        AsyncMock(return_value=dict(enabled=True, approval_state="active")))
    with pytest.raises(SwarmError) as caught:
        await harness_context.validate(
            _session(node_locked=False), owner_id=OWNER, execution="harness", server_id=str(NODE),
            chat_session_id=str(CHAT), workspace_revision=guard.registry_ref(UPLOAD, 1))
    assert caught.value.code is ErrorCode.state_conflict


@pytest.mark.asyncio
async def test_local_receipt_revision_is_still_not_admitted(monkeypatch):
    monkeypatch.setattr(harness_context.roy_nodes, "get_node_profile",
                        AsyncMock(return_value=dict(enabled=True, approval_state="active")))
    session = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(archived_at=None)))
    with pytest.raises(SwarmError) as caught:
        await harness_context.validate(
            session, owner_id=OWNER, execution="harness", server_id=str(NODE), chat_session_id=str(CHAT),
            workspace_revision="rev-local-receipt")
    assert caught.value.code is ErrorCode.unsupported_feature


def _binding(ref):
    return harness_bindings.Binding(
        owner_id=str(OWNER), server_id=str(NODE), task_id=str(uuid.UUID(int=1)), run_id=str(uuid.UUID(int=2)),
        chat_session_id=str(CHAT), runtime_session_id=str(uuid.UUID(int=3)), workspace_ref=str(uuid.UUID(int=1)),
        workspace_revision=ref, attempt_no=1, run_epoch=1, lease_id=str(uuid.UUID(int=4)), stop_epoch=0,
        restore_epoch=0)


@pytest.mark.asyncio
async def test_binding_without_admitted_namespace_is_not_reinterpreted():
    session = SimpleNamespace(scalar=AsyncMock(side_effect=AssertionError("no lookups for legacy tasks")))
    for params in ({}, {"other": 1}, None):
        await harness_bindings._check_admitted_context(
            session, SimpleNamespace(params=params), _binding("fixture-1"), owner_id=str(OWNER))


@pytest.mark.asyncio
@pytest.mark.parametrize("context", [
    None, {"execution": "default"},
    {"execution": "harness", "server_id": str(uuid.UUID(int=77)), "chat_session_id": str(CHAT), "workspace_revision": "R"},
    {"execution": "harness", "server_id": str(NODE), "chat_session_id": str(uuid.UUID(int=78)), "workspace_revision": "R"},
    {"execution": "harness", "server_id": str(NODE), "chat_session_id": str(CHAT), "workspace_revision": "other"},
])
async def test_binding_must_match_admitted_context(context):
    ref = guard.registry_ref(UPLOAD, 1)
    if context is not None and context.get("workspace_revision") == "R":
        context = {**context, "workspace_revision": ref}
    session = SimpleNamespace(scalar=AsyncMock(return_value=NODE))
    with pytest.raises(harness_bindings.BindingError):
        await harness_bindings._check_admitted_context(
            session, SimpleNamespace(params={"harness_v1": context}), _binding(ref), owner_id=str(OWNER))


@pytest.mark.asyncio
async def test_binding_fails_closed_for_unknown_node_or_inactive_revision(monkeypatch):
    ref = guard.registry_ref(UPLOAD, 1)
    context = {"execution": "harness", "server_id": str(NODE), "chat_session_id": str(CHAT), "workspace_revision": ref}
    task = SimpleNamespace(params={"harness_v1": context})
    with pytest.raises(harness_bindings.BindingError):
        await harness_bindings._check_admitted_context(
            SimpleNamespace(scalar=AsyncMock(return_value=None)), task, _binding(ref), owner_id=str(OWNER))
    monkeypatch.setattr(harness_bindings, "lock_active_revision", AsyncMock(side_effect=SwarmError(ErrorCode.state_conflict)))
    with pytest.raises(harness_bindings.BindingError):
        await harness_bindings._check_admitted_context(
            SimpleNamespace(scalar=AsyncMock(return_value=NODE)), task, _binding(ref), owner_id=str(OWNER))
    monkeypatch.setattr(harness_bindings, "lock_active_revision", AsyncMock(return_value=SimpleNamespace()))
    await harness_bindings._check_admitted_context(
        SimpleNamespace(scalar=AsyncMock(return_value=NODE)), task, _binding(ref), owner_id=str(OWNER))


def test_owner_task_exposes_only_the_four_harness_fields():
    from swarmdeck.api.routes.tasks import harness_view

    good = {"execution": "harness", "server_id": "s", "chat_session_id": "c", "workspace_revision": "r", "x": "leak"}
    assert harness_view({"harness_v1": good}) == {k: good[k] for k in good if k != "x"}
    for params in ({}, None, {"harness_v1": None}, {"harness_v1": {"execution": "harness"}}, {"harness_v1": "bad"}):
        assert harness_view(params) is None


def test_verify_and_activate_routes_exist_and_share_store_dependency():
    from swarmdeck.api.routes import harness_uploads

    paths = {(route.path, tuple(sorted(route.methods))) for route in harness_uploads.router.routes}
    assert ("/api/harness/uploads/{upload_id}/verify", ("POST",)) in paths
    assert ("/api/harness/uploads/{upload_id}/activate", ("POST",)) in paths
    with pytest.raises(SwarmError) as caught:
        harness_uploads._store(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())))
    assert caught.value.code is ErrorCode.dependency_unavailable
    assert workspace_revisions.VERIFY_LEASE.total_seconds() > 0
