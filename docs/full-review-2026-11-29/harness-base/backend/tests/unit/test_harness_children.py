"""B2 unit: ключи порождения, контекст ребёнка harness, мост runtime→сервис, слияние результатов детей на реальных каталогах."""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import uuid
from pathlib import Path

import pytest
from harness.port import ToolError
from harness.server_runtime import ServerRuntimeError, compute_result, copy_tree, tree_manifest

from swarmdeck.services import harness_children as hc
from swarmdeck.services import harness_runtime, tasks
from swarmdeck.wire.errors import ErrorCode, SwarmError

OWNER, NODE = uuid.UUID(int=1), uuid.UUID(int=2)


def put(root: Path, rel: str, data: str, mode: int = 0o644) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(mode)


@pytest.fixture
def base(tmp_path):
    src = tmp_path / "input"
    put(src, "a.txt", "a0")
    put(src, "b.txt", "b0")
    put(src, "shared/c.txt", "c0")
    return src, tree_manifest(src)


def child_result(tmp_path, base_dir, name, edits, deletes=()):
    """Отдельный реальный рабочий каталог ребёнка от общего входа и опубликованный результат."""
    work = tmp_path / f"work-{name}"
    copy_tree(base_dir, work)
    for rel, data in edits.items():
        put(work, rel, data)
    for rel in deletes:
        (work / rel).unlink()
    out = tmp_path / "store" / hc.harness_results.remote_path(OWNER, NODE, uuid.uuid5(OWNER, name))  # где merge ищет байты ребёнка
    out.parent.mkdir(parents=True, exist_ok=True)
    return work, out, compute_result(tree_manifest(base_dir), work, out)


def part(key, out, result):
    return hc.ChildPart(key, uuid.uuid5(OWNER, key), OWNER, NODE, result.files, result.deleted)


# ---- ключи и контекст --------------------------------------------------------------------------------------------

def test_request_id_is_stable_per_parent_and_key_and_differs_otherwise():
    parent = uuid.uuid4()
    assert hc.request_id(parent, "root.1") == hc.request_id(parent, "root.1")
    assert hc.request_id(parent, "root.1") != hc.request_id(parent, "root.2")
    assert hc.request_id(parent, "root.1") != hc.request_id(uuid.uuid4(), "root.1")


@pytest.mark.parametrize("key", ["", "a b", "x/y", "ключ", "k" * 65, None, 5, "root.1\n", "root"])
def test_spawn_key_is_validated(key):
    with pytest.raises(SwarmError) as caught:
        hc._key(key)
    assert caught.value.code is ErrorCode.validation_error
    assert hc._key("root.1") == "root.1"


def test_child_inherits_exactly_the_harness_context_or_none():
    context = {"execution": "harness", "server_id": "s", "chat_session_id": "c", "workspace_revision": "r", "extra": "x"}
    assert tasks._harness_child_context({"harness_v1": context}) == {
        "execution": "harness", "server_id": "s", "chat_session_id": "c", "workspace_revision": "r"}
    for bad in ({"harness_v1": {}}, {"harness_v1": "x"}, {}, None, {"harness_v1": {**context, "server_id": ""}},
                {"harness_v1": {**context, "execution": "default"}}):
        assert tasks._harness_child_context(bad) is None


def test_harness_roots_get_spawn_but_never_sandbox_or_patches_and_children_cannot_spawn():
    root = harness_runtime.harness_capabilities("coder", important=False, ceiling=None)
    assert "children.spawn" in root and not set(root) & harness_runtime.WITHHELD
    ceiling = [c for c in root if c != "children.spawn"]  # потолок ребёнка, который кладёт spawn_child
    child = harness_runtime.harness_capabilities("coder", important=False, ceiling=ceiling)
    assert child is not None and "children.spawn" not in child and "task.control" in child
    assert set(child) <= set(root)


# ---- мост runtime → сервис ---------------------------------------------------------------------------------------

def test_bridge_maps_server_refusals_to_tool_errors_and_never_leaks_the_token(monkeypatch):
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        seen = {}

        async def refuse(session, **kw):
            seen.update(kw)
            raise SwarmError(ErrorCode.stale_run)

        class Tx:
            def __init__(self, sm):
                pass

            async def __aenter__(self):
                return object()

            async def __aexit__(self, *a):
                return False

        monkeypatch.setattr(hc, "spawn", refuse)
        import swarmdeck.core.db as db
        monkeypatch.setattr(db, "transaction", lambda sm: Tx(sm))
        task, run = uuid.uuid4(), uuid.uuid4()
        bridge = hc.ChildBridge(object(), loop, task_id=task, run_id=run, run_token="SECRET-TOKEN", timeout=5)
        with pytest.raises(ToolError) as caught:
            bridge.spawn("root.1", "coder", "цель")
        assert "stale_run" in str(caught.value) and "SECRET-TOKEN" not in str(caught.value)
        assert (seen["task_id"], seen["key"], seen["role"]) == (task, "root.1", "coder")
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)


# ---- слияние: два отдельных реальных рабочих каталога ------------------------------------------------------------

def test_disjoint_children_merge_deterministically_into_the_parent_result(tmp_path, base):
    src, manifest = base
    _, out1, r1 = child_result(tmp_path, src, "root.1", {"new1.py": "one", "shared/x.txt": "x"})
    _, out2, r2 = child_result(tmp_path, src, "root.2", {"a.txt": "a1"}, deletes=["b.txt"])
    own_work = tmp_path / "own"
    copy_tree(src, own_work)
    own = compute_result(manifest, own_work, tmp_path / "store" / "own")
    parts = (part("root.1", out1, r1), part("root.2", out2, r2))
    # стабильно при любом порядке детей: одинаковые файлы, удаления и digest слияния
    digests = set()
    for order, _name in ((parts, "m1"), (parts[::-1], "m2")):
        merged = hc.merge_publish(tmp_path / "store", owner_id=OWNER, node_id=uuid.uuid4(), run_id=uuid.uuid4(), base=manifest,
                                  own=own, own_dir=tmp_path / "store" / "own", parts=order)
        assert merged.conflicts == 0 and merged.deleted == ("b.txt",)
        assert [e.path for e in merged.files] == ["a.txt", "new1.py", "shared/x.txt"]
        digests.add(merged.evidence["merge"]["digest"])
    assert len(digests) == 1


def test_merge_publish_materialises_bytes_and_keeps_both_sides_of_a_conflict(tmp_path, base):
    src, manifest = base
    _, out1, r1 = child_result(tmp_path, src, "root.1", {"a.txt": "ONE", "b.txt": "b-edit", "ok1.txt": "1"})
    _, out2, r2 = child_result(tmp_path, src, "root.2", {"a.txt": "TWO", "ok2.txt": "2"}, deletes=["b.txt"])
    own_work = tmp_path / "own"
    copy_tree(src, own_work)
    own = compute_result(manifest, own_work, tmp_path / "store" / "own")
    run = uuid.uuid4()
    merged = hc.merge_publish(tmp_path / "store", owner_id=OWNER, node_id=NODE, run_id=run, base=manifest, own=own,
                              own_dir=tmp_path / "store" / "own", parts=(part("root.1", out1, r1), part("root.2", out2, r2)))
    out = tmp_path / "store" / "results" / str(OWNER) / str(NODE) / str(run) / "files"
    assert sorted(p.name for p in out.iterdir()) == ["ok1.txt", "ok2.txt"]  # конфликтующие пути в результат не попали
    assert {c["path"]: c["kind"] for c in merged.evidence["merge"]["conflicts"]} == {
        "a.txt": "both_modified", "b.txt": "delete_vs_edit"}
    conflicts = out.parent / "conflicts"
    assert (conflicts / "root.1" / "a.txt").read_text() == "ONE" and (conflicts / "root.2" / "a.txt").read_text() == "TWO"
    assert (conflicts / "root.1" / "b.txt").read_text() == "b-edit" and not (conflicts / "root.2" / "b.txt").exists()
    assert merged.conflicts == 2 and merged.deleted == ()
    assert [e.sha256 for e in merged.files] == [hashlib.sha256(b"1").hexdigest(), hashlib.sha256(b"2").hexdigest()]


def test_repeat_merge_publish_never_destroys_the_earlier_publication(tmp_path, base):
    src, manifest = base
    _, out1, r1 = child_result(tmp_path, src, "root.1", {"new.txt": "one", "a.txt": "A1"})
    own_work = tmp_path / "own"
    copy_tree(src, own_work)
    own = compute_result(manifest, own_work, tmp_path / "store" / "own")
    run = uuid.uuid4()
    kw = dict(owner_id=OWNER, node_id=NODE, run_id=run, base=manifest, own=own, own_dir=tmp_path / "store" / "own",
              parts=(part("root.1", out1, r1),))
    first = hc.merge_publish(tmp_path / "store", **kw)
    out = tmp_path / "store" / "results" / str(OWNER) / str(NODE) / str(run) / "files"
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    with pytest.raises(ServerRuntimeError):  # повтор после публикации — чистая ошибка, не затирание
        hc.merge_publish(tmp_path / "store", **kw)
    assert before and {p.name: p.read_bytes() for p in out.iterdir()} == before
    assert tree_manifest(out) == first.files


def test_tampered_child_bytes_abort_the_merge_and_leave_nothing(tmp_path, base):
    src, manifest = base
    _, out1, r1 = child_result(tmp_path, src, "root.1", {"new.txt": "original"})
    own_work = tmp_path / "own"
    copy_tree(src, own_work)
    own = compute_result(manifest, own_work, tmp_path / "store" / "own")
    target = out1 / "new.txt"
    target.chmod(0o644)
    target.write_text("TAMPERED")
    run = uuid.uuid4()
    with pytest.raises(ServerRuntimeError):
        hc.merge_publish(tmp_path / "store", owner_id=OWNER, node_id=NODE, run_id=run, base=manifest, own=own,
                         own_dir=tmp_path / "store" / "own", parts=(part("root.1", out1, r1),))
    assert not (tmp_path / "store" / "results" / str(OWNER) / str(NODE) / str(run)).exists() or not any(
        (tmp_path / "store" / "results" / str(OWNER) / str(NODE) / str(run) / "files").glob("*"))
    assert os.path.isdir(tmp_path / "store" / "own")
