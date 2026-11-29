"""B2 unit: проводка детей в `HarnessActuator` — допуск к порождению, слияние результата и уборка байтов.

Покрывает новые функции `runtime/harness.py` (`spawn_capable`, `produce_parent_result`, `cleanup_published_result`)
на реальных каталогах результата и настоящем `compute_result`/`merge_publish`. Без БД: это чистая часть публикации.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

from harness.server_runtime import compute_result, copy_tree, tree_manifest

from swarmdeck.runtime.harness import cleanup_published_result, produce_parent_result, spawn_capable
from swarmdeck.services import harness_children as hc
from swarmdeck.services import harness_results

OWNER, NODE = uuid.UUID(int=1), uuid.UUID(int=2)


def put(root: Path, rel: str, data: str, mode: int = 0o644) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    path.chmod(mode)


def prepared(*, run_id: uuid.UUID, manifest, capabilities=("children.spawn",)):
    bootstrap = None if capabilities is None else SimpleNamespace(capabilities=tuple(capabilities))
    return SimpleNamespace(owner_id=OWNER, node_id=NODE, run_id=run_id, manifest=tuple(manifest), bootstrap=bootstrap)


def result_dir(store: Path, run_id: uuid.UUID) -> Path:
    return store / harness_results.remote_path(OWNER, NODE, run_id)


# ---- допуск к порождению ----------------------------------------------------------------------------------------

def test_spawn_capable_true_only_when_bootstrap_grants_children_spawn():
    assert spawn_capable(prepared(run_id=uuid.uuid4(), manifest=(), capabilities=("task.control", "children.spawn")))
    assert not spawn_capable(prepared(run_id=uuid.uuid4(), manifest=(), capabilities=("task.control",)))
    assert not spawn_capable(prepared(run_id=uuid.uuid4(), manifest=(), capabilities=()))
    assert not spawn_capable(prepared(run_id=uuid.uuid4(), manifest=(), capabilities=None))  # тесты без bootstrap


# ---- публикация без детей: прежний путь compute_result ----------------------------------------------------------

def test_produce_parent_result_without_children_matches_compute_result(tmp_path):
    src = tmp_path / "input"
    put(src, "a.txt", "a0")
    put(src, "b.txt", "b0")
    manifest = tree_manifest(src)
    work = tmp_path / "run" / "work"
    copy_tree(src, work)
    put(work, "a.txt", "a1")          # собственная правка родителя
    put(work, "new.txt", "own")
    run_id = uuid.uuid4()
    files, deleted, merge = produce_parent_result(
        store_root=tmp_path / "store", prepared=prepared(run_id=run_id, manifest=manifest), run_dir=tmp_path / "run", parts=())
    assert merge is None and deleted == ()
    out = result_dir(tmp_path / "store", run_id)
    assert tree_manifest(out) == tuple(files) and [f.path for f in files] == ["a.txt", "new.txt"]
    assert (out / "a.txt").read_text() == "a1" and (out / "new.txt").read_text() == "own"


# ---- публикация с детьми: явное слияние и конфликты -------------------------------------------------------------

def _child_part(tmp_path: Path, store: Path, src: Path, name: str, edits: dict[str, str], deletes=()):
    """Ребёнок в отдельном реальном рабочем каталоге; его результат лежит там, где его ищет слияние."""
    work = tmp_path / f"work-{name}"
    copy_tree(src, work)
    for rel, data in edits.items():
        put(work, rel, data)
    for rel in deletes:
        (work / rel).unlink()
    run_id = uuid.uuid5(OWNER, name)
    out = result_dir(store, run_id)
    out.parent.mkdir(parents=True, exist_ok=True)
    result = compute_result(tree_manifest(src), work, out)
    return hc.ChildPart(name, run_id, OWNER, NODE, result.files, result.deleted)


def test_produce_parent_result_merges_child_files_and_returns_merge_evidence(tmp_path):
    src = tmp_path / "input"
    put(src, "a.txt", "a0")
    put(src, "b.txt", "b0")
    manifest = tree_manifest(src)
    store = tmp_path / "store"

    work = tmp_path / "run" / "work"
    copy_tree(src, work)
    put(work, "own.txt", "own-edit")
    part = _child_part(tmp_path, store, src, "root.1", {"child.txt": "child-edit", "a.txt": "a-by-child"})

    run_id = uuid.uuid4()
    files, deleted, merge = produce_parent_result(
        store_root=store, prepared=prepared(run_id=run_id, manifest=manifest), run_dir=tmp_path / "run", parts=(part,))
    assert merge is not None and merge["sources"] == ["root", "root.1"] and merge["conflicts"] == []
    assert [f.path for f in files] == ["a.txt", "child.txt", "own.txt"]  # объединение собственного и детского результата
    out = result_dir(store, run_id)
    assert tree_manifest(out) == tuple(files)
    assert (out / "a.txt").read_text() == "a-by-child" and (out / "own.txt").read_text() == "own-edit"
    # слияние ничего не оставило во временном каталоге родителя
    assert not (tmp_path / "run" / "own-result").exists()


def test_produce_parent_result_conflict_keeps_both_sides_out_of_files(tmp_path):
    src = tmp_path / "input"
    put(src, "a.txt", "a0")
    manifest = tree_manifest(src)
    store = tmp_path / "store"

    work = tmp_path / "run" / "work"
    copy_tree(src, work)
    put(work, "a.txt", "parent-version")
    part = _child_part(tmp_path, store, src, "root.1", {"a.txt": "child-version"})

    run_id = uuid.uuid4()
    files, _deleted, merge = produce_parent_result(
        store_root=store, prepared=prepared(run_id=run_id, manifest=manifest), run_dir=tmp_path / "run", parts=(part,))
    assert [c["path"] for c in merge["conflicts"]] == ["a.txt"]
    assert "a.txt" not in [f.path for f in files]  # конфликтующий путь в результат не попал
    out = result_dir(store, run_id)
    conflicts = out.parent / "conflicts"
    assert (conflicts / "root" / "a.txt").read_text() == "parent-version"
    assert (conflicts / "root.1" / "a.txt").read_text() == "child-version"


# ---- уборка несостоявшейся публикации ---------------------------------------------------------------------------

def test_cleanup_published_result_removes_bytes_and_conflicts_but_nothing_else(tmp_path):
    store = tmp_path / "store"
    run_id = uuid.uuid4()
    out = result_dir(store, run_id)
    put(out, "x.txt", "x")
    put(out.parent / "conflicts", "root.1/x.txt", "c")
    neighbour = result_dir(store, uuid.uuid4())
    put(neighbour, "keep.txt", "keep")
    cleanup_published_result(out)
    assert not out.exists() and not (out.parent / "conflicts").exists()
    assert (neighbour / "keep.txt").read_text() == "keep"  # соседний результат не тронут
