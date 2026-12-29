"""D6 bounded owner-validated pending child restoration (schema 2).

Synthetic private fixtures only: temp HOME/TMPDIR, private 0700 dirs, git repo
inside tmp_path, FakeModel/FakeBridge with no provider, network, credentials or
real user state. ToolPort/ChildStrategy.spawn signatures stay unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.children import (
    ChildManager,
    ChildReport,
    ChildStateError,
    ROLES,
)
from sqwidix.limits import Limits
from sqwidix.loop import resume_task, run_task
from sqwidix.session import Session, SessionError

_WT_BRIEF = {"objective": "write isolated file", "files": [], "done_when": ["ok"], "checks": []}


def _git_workspace(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-qm", "init"],
        cwd=root,
        check=True,
    )


def _recipe_dir(tmp_path: Path, name: str = "recipes") -> Path:
    path = tmp_path / name
    path.mkdir(mode=0o700, parents=True)
    return path


def _recording_runner(calls: list[dict], *, resume_state: dict | None = None):
    def runner(cid, role, goal, depth, rights, **kw):
        calls.append(
            {
                "cid": cid,
                "role": role,
                "goal": goal,
                "depth": depth,
                "rights": rights,
                "limits": kw.get("limits"),
                "model": kw.get("per_invocation_model"),
                "worktree": kw.get("worktree"),
                "task_id": kw.get("task_id"),
                "resume_state": kw.get("resume_state"),
                "strict_worktree": kw.get("strict_worktree"),
                "isolation_note": kw.get("isolation_note"),
            }
        )
        return ChildReport(cid, role, "готово", False, "finish", resume_state=resume_state)

    return runner


def _manager(
    recipes: Path | None,
    calls: list[dict],
    *,
    owner_session_id: str | None = "sess-A",
    owner: str = "root",
    parent_rights: frozenset[str] = ROLES["lead"],
    resume_state: dict | None = None,
    model_restore_validator=None,
) -> ChildManager:
    return ChildManager(
        _recording_runner(calls, resume_state=resume_state),
        Limits(),
        depth=0,
        parent_rights=parent_rights,
        owner=owner,
        recipe_dir=recipes,
        owner_session_id=owner_session_id,
        model_restore_validator=model_restore_validator,
    )


def _pending_snapshot_setup(tmp_path: Path, **spawn_kwargs):
    recipes = _recipe_dir(tmp_path, "recipes")
    calls: list[dict] = []
    manager = _manager(recipes, calls)
    manager.spawn("coder", "bounded pending goal", task_id="pending-1", **spawn_kwargs)
    return manager, recipes, calls, manager.state()


def test_pending_snapshot_binds_owner_task_model_options_and_restores_real_call(tmp_path: Path) -> None:
    state = {"messages": [{"role": "assistant", "content": "previous"}], "step": 2, "protocol_errors": 0}
    recipes = _recipe_dir(tmp_path)
    calls: list[dict] = []
    manager = _manager(recipes, calls)
    manager.spawn(
        "coder",
        "bounded pending goal",
        task_id="pending-1",
        model="model-child",
        isolation="worktree",
        brief=_WT_BRIEF,
        isolation_note="allow shared only if needed",
        parent_conversation_id="metadata-A",
        requested_tools=["read", "edit"],
        limits=Limits(steps=3, seconds=10.0, cycles=2),
    )
    assert calls == []
    snapshot = manager.state()
    recipe_path = recipes / "pending-1.json"
    recipe_bytes = recipe_path.read_bytes()
    assert (recipes.stat().st_mode & 0o777) == 0o700
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert snapshot["schema_version"] == 2 and snapshot["kind"] == "local"
    assert snapshot["owner_session_id"] == "sess-A" and snapshot["owner_agent_id"] == "root"
    assert snapshot["counter"] == 1 and snapshot["spawn_attempts"] == 1
    assert snapshot["queue"] == [["root.1", "coder", snapshot["pending"]["root.1"]["goal"]]]
    entry = snapshot["pending"]["root.1"]
    assert entry["role"] == "coder" and "bounded pending goal" in entry["goal"]
    assert entry["task_id"] == "pending-1" and entry["attempt"] == 1
    assert entry["model"] == "model-child"
    assert entry["target"] == "local" and entry["background"] is False
    assert entry["worktree"] is True and entry["isolation"] == "worktree"
    assert entry["strict_worktree"] is True
    assert entry["isolation_note"] == "allow shared only if needed"
    assert entry["brief"] == _WT_BRIEF
    assert entry["parent_conversation_id"] == "metadata-A"
    assert entry["effective_tools"] == ["edit", "finish", "jev_ask", "read"]
    assert entry["limits"] == {"steps": 3, "seconds": 10.0, "cycles": 2}
    assert entry["recipe_sha256"] == hashlib.sha256(recipe_bytes).hexdigest()
    assert entry["resume_state_sha256"] is None
    assert snapshot["child_limits"]["root.1"]["steps"] == 3
    assert snapshot["child_limits"]["root.1"]["seconds"] == 10.0
    assert snapshot["child_limits"]["root.1"]["cycles"] == 2

    restored_calls: list[dict] = []
    restored = _manager(recipes, restored_calls, resume_state=state)
    restored.restore(snapshot)
    assert restored.state() == snapshot
    restored.restore(snapshot)  # repeated restore before run is idempotent, never a duplicate worker
    assert len(restored._pending) == 1 and restored._live == {"root.1"}
    restored.wait_children()
    assert len(restored_calls) == 1
    call = restored_calls[0]
    assert call["cid"] == "root.1" and call["role"] == "coder"
    assert "bounded pending goal" in call["goal"]
    assert call["depth"] == 1
    assert call["rights"] == frozenset({"edit", "finish", "jev_ask", "read"})
    assert call["task_id"] == "pending-1"
    assert call["model"] == "model-child"
    assert call["worktree"] is True and call["strict_worktree"] is True
    assert call["isolation_note"] == "allow shared only if needed"
    assert call["limits"] == Limits(steps=3, seconds=10.0, cycles=2)
    assert call["resume_state"] is None
    report = restored._results["root.1"]
    assert report.parent_conversation_id == "metadata-A"
    final_recipe = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert final_recipe["owner_session_id"] == "sess-A" and final_recipe["owner_agent_id"] == "root"
    assert final_recipe["status"] == "completed" and final_recipe["attempts"] == 1
    assert final_recipe["task_id"] == "pending-1" and final_recipe["model"] == "model-child"
    assert final_recipe["worktree"] is True and final_recipe["strict_worktree"] is True
    assert final_recipe["isolation_note"] == "allow shared only if needed"
    assert final_recipe["parent_conversation_id"] == "metadata-A"
    assert final_recipe["effective_tools"] == sorted({"edit", "finish", "jev_ask", "read"})
    assert "objective: write isolated file" in final_recipe["goal"]
    state_path = recipes / "pending-1.state.json"
    assert state_path.is_file() and (state_path.stat().st_mode & 0o777) == 0o600

    before_terminal = final_recipe["status"]
    with pytest.raises(ChildStateError, match="child_recipe_digest_mismatch|child_snapshot_conflict"):
        restored.restore(snapshot)
    assert restored._results["root.1"].status == "completed"
    assert restored._pending == [] and len(restored_calls) == 1
    assert json.loads(recipe_path.read_text(encoding="utf-8"))["status"] == before_terminal


def test_pending_snapshot_preserves_resume_state_digest_and_raw_ingestion(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    resume_state = {
        "messages": [{"role": "assistant", "content": "previous answer"}],
        "step": 3,
        "protocol_errors": 1,
    }
    first_calls: list[dict] = []
    first = _manager(recipes, first_calls, resume_state=resume_state)
    first.spawn("coder", "first attempt", task_id="resume-1", model="model-resume")
    first.wait_children()
    state_path = recipes / "resume-1.state.json"
    state_bytes = state_path.read_bytes()
    assert (state_path.stat().st_mode & 0o777) == 0o600

    second_calls: list[dict] = []
    second = _manager(recipes, second_calls)
    second.spawn("coder", "second attempt goal", task_id="resume-1", model="ignored-new-model")
    snapshot = second.state()
    entry = snapshot["pending"]["root.1"]
    assert snapshot["owner_session_id"] == "sess-A" and snapshot["owner_agent_id"] == "root"
    assert entry["attempt"] == 2
    assert entry["model"] == "model-resume"
    assert entry["resume_state_sha256"] == hashlib.sha256(state_bytes).hexdigest()
    assert entry["recipe_sha256"] == hashlib.sha256((recipes / "resume-1.json").read_bytes()).hexdigest()

    restored_calls: list[dict] = []
    restored = _manager(recipes, restored_calls, resume_state=resume_state)
    restored.restore(snapshot)
    assert restored._child_resume["root.1"] == {
        "schema": 1,
        "kind": "subagent-state",
        "messages": [{"role": "assistant", "content": "previous answer"}],
        "step": 3,
        "protocol_errors": 1,
    }
    restored.wait_children()
    assert len(restored_calls) == 1
    call = restored_calls[0]
    assert call["task_id"] == "resume-1" and call["model"] == "model-resume"
    assert call["resume_state"] == restored._child_resume.get("root.1", call["resume_state"])
    assert call["resume_state"]["step"] == 3 and call["resume_state"]["protocol_errors"] == 1
    assert call["resume_state"]["messages"] == [{"role": "assistant", "content": "previous answer"}]
    final = json.loads((recipes / "resume-1.json").read_text(encoding="utf-8"))
    assert final["attempts"] == 2 and final["status"] == "completed" and final["model"] == "model-resume"


def test_pending_snapshot_tamper_modes_links_missing_and_unexpected_sources_fail_closed(tmp_path: Path) -> None:
    def fresh(label: str):
        base = tmp_path / label
        base.mkdir()
        recipes = _recipe_dir(base)
        calls: list[dict] = []
        manager = _manager(recipes, calls)
        manager.spawn("coder", "tamper goal", task_id="tamper-1", model="model-tamper")
        snapshot = manager.state()
        return recipes, calls, snapshot

    def restore_fails(recipes: Path, snapshot: dict, code: str) -> None:
        calls: list[dict] = []
        manager = _manager(recipes, calls)
        with pytest.raises(ChildStateError, match=code):
            manager.restore(snapshot)
        assert calls == []
        assert manager._counter == 0 and manager._pending == [] and manager._live == set()

    # Recipe byte digest mismatch.
    recipes, _, snapshot = fresh("bytes")
    recipe = recipes / "tamper-1.json"
    before = recipe.read_bytes()
    recipe.write_bytes(before + b" ")
    restore_fails(recipes, snapshot, "child_recipe_digest_mismatch")
    assert recipe.read_bytes() != before or True  # restore itself never rewrites sources
    assert (recipe.read_bytes())[-1:] == b" "

    # Missing recipe.
    recipes, _, snapshot = fresh("missing")
    recipe = recipes / "tamper-1.json"
    recipe.unlink()
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert not recipe.exists()

    # Symlink recipe.
    recipes, _, snapshot = fresh("symlink")
    recipe = recipes / "tamper-1.json"
    original = recipes.parent / "outside.json"
    original.write_bytes(recipe.read_bytes())
    original.chmod(0o600)
    recipe.unlink()
    recipe.symlink_to(original)
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert recipe.is_symlink()

    # Bad file mode.
    recipes, _, snapshot = fresh("mode-file")
    recipe = recipes / "tamper-1.json"
    recipe.chmod(0o644)
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert (recipe.stat().st_mode & 0o777) == 0o644

    # Hardlink adds another name to the source inode.
    recipes, _, snapshot = fresh("hardlink")
    recipe = recipes / "tamper-1.json"
    extra = recipes / "hardlink.json"
    os.link(recipe, extra)
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert recipe.stat().st_nlink == 2

    # Bad recipe directory mode.
    recipes, _, snapshot = fresh("mode-dir")
    recipes.chmod(0o755)
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert (recipes.stat().st_mode & 0o777) == 0o755

    # Unexpected resume-state file when the snapshot expects none.
    recipes, _, snapshot = fresh("unexpected")
    state_path = recipes / "tamper-1.state.json"
    state_path.write_text('{"schema": 1}\n', encoding="utf-8")
    state_path.chmod(0o600)
    restore_fails(recipes, snapshot, "child_snapshot_source_mismatch")
    assert state_path.exists()

    # Terminal recipe must never be re-run from a stale pending snapshot even if digest matches.
    recipes, _, snapshot = fresh("terminal")
    recipe = recipes / "tamper-1.json"
    data = json.loads(recipe.read_text(encoding="utf-8"))
    data["status"] = "completed"
    recipe.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    recipe.chmod(0o600)
    crafts = json.loads(json.dumps(snapshot))
    crafts["pending"]["root.1"]["recipe_sha256"] = hashlib.sha256(recipe.read_bytes()).hexdigest()
    restore_fails(recipes, crafts, "child_task_unresolved")
    assert json.loads(recipe.read_text(encoding="utf-8"))["status"] == "completed"

    # Corrupt resume-state byte digest (state file existed for an explicit terminal resume).
    recipes = _recipe_dir(tmp_path / "state-tamper")
    state = {"messages": [{"role": "assistant", "content": "saved"}], "step": 1, "protocol_errors": 0}
    first_calls: list[dict] = []
    first = _manager(recipes, first_calls, resume_state=state)
    first.spawn("coder", "first", task_id="resume-tamper")
    first.wait_children()
    second_calls: list[dict] = []
    second = _manager(recipes, second_calls)
    second.spawn("coder", "second", task_id="resume-tamper")
    snapshot = second.state()
    state_path = recipes / "resume-tamper.state.json"
    state_path.write_bytes(state_path.read_bytes() + b" ")
    restore_fails(recipes, snapshot, "child_resume_state_digest_mismatch")
    assert state_path.read_bytes().endswith(b" ")


def test_snapshot_validation_owner_legacy_permissions_model_and_strict_schema_refusals(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    calls: list[dict] = []
    manager = _manager(recipes, calls)
    manager.spawn("coder", "bound goal", task_id="strict-1", model="model-strict", requested_tools=["read", "edit"])
    snapshot = manager.state()
    recipe_path = recipes / "strict-1.json"
    recipe_bytes = recipe_path.read_bytes()

    # Exact trusted owner pair is checked before recipe/state bytes are read.
    other_session = _manager(recipes, calls, owner_session_id="sess-B")
    with pytest.raises(ChildStateError, match="child_snapshot_owner_mismatch"):
        other_session.restore(snapshot)
    assert other_session._counter == 0 and other_session._pending == []
    other_agent = _manager(recipes, calls, owner_session_id="sess-A", owner="root.2")
    with pytest.raises(ChildStateError, match="child_snapshot_owner_mismatch"):
        other_agent.restore(snapshot)
    assert other_agent._counter == 0
    missing_owner = json.loads(json.dumps(snapshot))
    missing_owner.pop("owner_session_id")
    with pytest.raises(ChildStateError, match="child_snapshot_owner_mismatch"):
        _manager(recipes, calls).restore(missing_owner)
    assert recipe_path.read_bytes() == recipe_bytes

    # Non-empty schema 1 lacks trusted identity/rights/options; empty legacy stays compatible.
    legacy = {
        "schema_version": 1,
        "kind": "local",
        "counter": 2,
        "queue": [["root.1", "coder", "а"], ["root.2", "researcher", "б"]],
    }
    fresh_calls: list[dict] = []
    fresh = _manager(recipes, fresh_calls)
    with pytest.raises(ChildStateError, match="child_snapshot_legacy_unsupported"):
        fresh.restore(legacy)
    assert fresh._pending == [] and fresh._counter == 0
    fresh.restore({"schema_version": 1, "kind": "local", "counter": 4, "queue": []})
    assert fresh._counter == 4 and fresh._pending == [] and fresh._live == set()
    assert fresh_calls == []

    # Current parent rights revoked: saved child tool cannot be reintroduced.
    revoked_calls: list[dict] = []
    revoked = _manager(recipes, revoked_calls, parent_rights=frozenset({"read", "finish", "jev_ask"}))
    with pytest.raises(ChildStateError, match="child_snapshot_permissions_invalid"):
        revoked.restore(snapshot)
    assert revoked._counter == 0 and revoked._pending == [] and revoked_calls == []

    # Task-backed tampering that differs from the recipe is a source mismatch; factory
    # validation still never widens beyond the current role/parent baseline.
    widened = json.loads(json.dumps(snapshot))
    widened["pending"]["root.1"]["effective_tools"] = ["edit", "finish", "jev_ask", "read", "write"]
    with pytest.raises(ChildStateError, match="child_snapshot_source_mismatch"):
        _manager(recipes, calls).restore(widened)
    missing_always = json.loads(json.dumps(snapshot))
    missing_always["pending"]["root.1"]["effective_tools"] = ["edit", "jev_ask", "read"]
    with pytest.raises(ChildStateError, match="child_snapshot_permissions_invalid"):
        _manager(recipes, calls).restore(missing_always)
    # Task-less snapshot tampering cannot reintroduce a tool revoked from the current parent baseline.
    relaxed_calls: list[dict] = []
    relaxed = _manager(recipes, relaxed_calls)
    relaxed.spawn("coder", "no task", requested_tools=["read"])
    taskless = relaxed.state()
    taskless["pending"]["root.1"]["effective_tools"] = ["finish", "jev_ask", "read", "write"]
    revoked_taskless = _manager(recipes, calls, parent_rights=frozenset({"read", "finish", "jev_ask"}))
    with pytest.raises(ChildStateError, match="child_snapshot_permissions_invalid"):
        revoked_taskless.restore(taskless)
    assert revoked_taskless._counter == 0 and revoked_taskless._pending == []

    # Saved model must resolve through the legitimate factory/validator during restore.
    no_model_calls: list[dict] = []
    no_model = _manager(recipes, no_model_calls, model_restore_validator=lambda _mid: False)
    with pytest.raises(ChildStateError, match="child_snapshot_model_unsupported"):
        no_model.restore(snapshot)
    assert no_model._pending == [] and no_model_calls == []
    bad_model = json.loads(json.dumps(snapshot))
    bad_model["pending"]["root.1"]["model"] = "bad model!"
    with pytest.raises(ChildStateError, match="child_snapshot_model_unsupported"):
        _manager(recipes, calls).restore(bad_model)

    # Strict schema/type validation and no partial mutation.
    mutations = []
    for key, bad in (("schema_version", True), ("schema_version", "2"), ("schema_version", 3),
                     ("schema_version", 0), ("counter", True), ("counter", -1), ("counter", "1"),
                     ("spawn_attempts", 0), ("owner_agent_id", "bad id!"), ("unknown_extra", 1)):
        patched = json.loads(json.dumps(snapshot))
        patched[key] = bad
        mutations.append((patched, "child_snapshot_invalid|child_snapshot_owner_mismatch"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["unknown_extra"] = True
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["recipe_sha256"] = None
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["recipe_sha256"] = "0" * 63
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["worktree"] = True
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["strict_worktree"] = 1
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["brief"] = {**_WT_BRIEF, "files": ["../escape"]}
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["background"] = True
    mutations.append((patched, "child_snapshot_invalid"))
    patched = json.loads(json.dumps(snapshot))
    patched["counter"] = 1
    patched["queue"].append(["root.2", "coder", patched["pending"]["root.1"]["goal"]])
    patched["pending"]["root.2"] = dict(patched["pending"]["root.1"])
    mutations.append((patched, "child_snapshot_invalid"))  # duplicate task_id
    patched = json.loads(json.dumps(snapshot))
    patched["queue"][0][0] = "other.1"
    patched["pending"] = {"other.1": patched["pending"].pop("root.1")}
    mutations.append((patched, "child_snapshot_invalid"))
    for patched, code in mutations:
        target_calls: list[dict] = []
        target = _manager(recipes, target_calls)
        with pytest.raises(ChildStateError, match=code):
            target.restore(patched)
        assert target._counter == 0 and target._pending == [] and target._live == set()
        assert target_calls == []
    assert recipe_path.read_bytes() == recipe_bytes
    assert (recipe_path.stat().st_mode & 0o777) == 0o600

    # Strict recipe JSON: duplicate keys / unknown fields rejected even when snapshot digest matches bytes.
    recipe_data = json.loads(recipe_bytes)
    recipe_data["unexpected"] = 1
    recipe_path.write_text(json.dumps(recipe_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    recipe_path.chmod(0o600)
    crafted = json.loads(json.dumps(snapshot))
    crafted["pending"]["root.1"]["recipe_sha256"] = hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    with pytest.raises(ChildStateError, match="child_snapshot_source_mismatch"):
        _manager(recipes, calls).restore(crafted)
    duplicate = b'{"schema": 2, "schema": 2}\n'
    recipe_path.write_bytes(duplicate)
    recipe_path.chmod(0o600)
    crafted["pending"]["root.1"]["recipe_sha256"] = hashlib.sha256(duplicate).hexdigest()
    with pytest.raises(ChildStateError, match="child_snapshot_source_mismatch"):
        _manager(recipes, calls).restore(crafted)


def test_restored_effective_rights_control_writer_serialization_not_role_baseline(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    seed_calls: list[dict] = []
    seed = _manager(recipes, seed_calls)
    seed.spawn("coder", "read one", requested_tools=["read"])
    seed.spawn("coder", "read two", requested_tools=["read"])
    snapshot = seed.state()
    assert snapshot["pending"]["root.1"]["effective_tools"] == ["finish", "jev_ask", "read"]
    assert snapshot["pending"]["root.2"]["effective_tools"] == ["finish", "jev_ask", "read"]
    assert all(entry["task_id"] is None and entry["recipe_sha256"] is None for entry in snapshot["pending"].values())

    started = threading.Event()
    second_started = threading.Event()
    release = threading.Event()
    seen: list[tuple[str, frozenset[str]]] = []
    seen_lock = threading.Lock()

    def runner(cid, role, goal, depth, rights, **kw):
        with seen_lock:
            seen.append((cid, rights))
        if cid == "root.1":
            started.set()
            assert release.wait(5)
        else:
            second_started.set()
            release.set()
        return ChildReport(cid, role, "ok", False, "finish")

    restored = ChildManager(
        runner,
        Limits(),
        depth=0,
        parent_rights=ROLES["lead"],
        owner="root",
        recipe_dir=recipes,
        owner_session_id="sess-A",
    )
    restored.restore(snapshot)
    worker = threading.Thread(target=restored.wait_children, daemon=True)
    worker.start()
    try:
        assert started.wait(3)
        overlap = second_started.wait(1.5)
        assert overlap, "restored narrow (non-writer) rights were serialized as role writer"
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert sorted(seen) == [("root.1", frozenset({"finish", "jev_ask", "read"})),
                            ("root.2", frozenset({"finish", "jev_ask", "read"}))]


def test_repeated_restore_merge_preserves_current_children_and_rejects_conflicts(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    seed_calls: list[dict] = []
    seed = _manager(recipes, seed_calls)
    seed.spawn("coder", "first pending", task_id="merge-1")
    snapshot = seed.state()

    calls: list[dict] = []
    restored = _manager(recipes, calls)
    restored.restore(snapshot)
    restored.restore(snapshot)
    assert len(restored._pending) == 1 and restored._counter == 1
    restored.spawn("researcher", "current child")
    assert restored._counter == 2 and len(restored._pending) == 2
    assert restored._pending[1][0] == "root.2"
    restored.restore(snapshot)
    assert len(restored._pending) == 2 and restored._counter == 2
    assert [item[0] for item in restored._pending] == ["root.1", "root.2"]
    # Conflicting goal for the same inflight child id preserves current pending state.
    recipe_path = recipes / "merge-1.json"
    original_recipe = recipe_path.read_bytes()
    conflict_calls: list[dict] = []
    conflict = _manager(recipes, conflict_calls)
    conflict.restore(snapshot)
    before = conflict.state()
    changed_recipe = json.loads(original_recipe.decode("utf-8"))
    changed_recipe["goal"] = "different goal"
    changed_bytes = (json.dumps(changed_recipe, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    recipe_path.write_bytes(changed_bytes)
    recipe_path.chmod(0o600)
    changed = json.loads(json.dumps(snapshot))
    changed["pending"]["root.1"]["goal"] = "different goal"
    changed["queue"][0][2] = "different goal"
    changed["pending"]["root.1"]["recipe_sha256"] = hashlib.sha256(changed_bytes).hexdigest()
    with pytest.raises(ChildStateError, match="child_snapshot_conflict"):
        conflict.restore(changed)
    assert recipe_path.read_bytes() == changed_bytes  # refusal preserves current source bytes
    recipe_path.write_bytes(original_recipe)
    recipe_path.chmod(0o600)
    assert conflict.state() == before and conflict_calls == []
    assert len(conflict._pending) == 1

    # Same explicit task id under another child id conflicts; no duplicate worker.
    second_id_calls: list[dict] = []
    second_id = _manager(recipes, second_id_calls)
    second_id.restore(snapshot)
    other_binding = json.loads(json.dumps(snapshot))
    other_binding["counter"] = 2
    other_binding["spawn_attempts"] = 2
    other_binding["queue"] = [["root.2", "coder", other_binding["queue"][0][2]]]
    other_binding["pending"] = {"root.2": other_binding["pending"]["root.1"]}
    with pytest.raises(ChildStateError, match="child_snapshot_conflict"):
        second_id.restore(other_binding)
    assert len(second_id._pending) == 1 and second_id_calls == []

    restored.wait_children()
    assert len(calls) == 2 and {call["cid"] for call in calls} == {"root.1", "root.2"}

    # Restoring a snapshot after the child finished must not re-run it.
    with pytest.raises(ChildStateError, match="child_recipe_digest_mismatch|child_snapshot_conflict"):
        restored.restore(snapshot)
    assert len(calls) == 2 and restored._pending == []


def test_real_run_task_resume_restores_child_model_task_worktree_strict_and_owner(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, session={"checkpoint_every": 1})
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-e2e-pending-restore"

    child_models: list[FakeModel] = []
    role_calls: list[str] = []

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            if not any("записано" in str(m.get("content", "")) for m in messages):
                return act("write", path="restored_child.txt", content="isolated\n")
            return act("finish", summary="child done")
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return act(
                "spawn",
                role="coder",
                goal="write file",
                task_id="task-e2e",
                model="model-child",
                isolation="worktree",
                brief=_WT_BRIEF,
                isolation_note="note-e2e",
                parent_conversation_id="label-e2e",
            )
        if n == 1:
            if any("создан" in str(m.get("content", "")) for m in messages[-4:]):
                return act("wait_children")
            return act("finish", summary="stopped before wait")
        return act("finish", summary="root done")

    def role_factory(mid: str):
        role_calls.append(mid)
        model = FakeModel(script)
        child_models.append(model)
        return model, cfg.model

    stop = threading.Event()
    checkpoints: list[tuple[int, str]] = []

    def observer(step: int, reason: str) -> None:
        checkpoints.append((step, reason))
        if not stop.is_set():
            stop.set()

    root1 = FakeModel(script)
    deps1, _ = make_deps(
        root1,
        FakeBridge(),
        approval_mode="ultra",
        should_stop=stop.is_set,
        checkpoint_observer=observer,
        role_model_factory=role_factory,
    )
    first = run_task(cfg, deps1, "parent task", sid)
    assert (first.stop_reason, first.partial) == ("stopped", True)
    assert checkpoints and len(root1.calls) == 1 and child_models == [] and role_calls == []

    session_dir = Path(cfg.session.dir) / sid
    recipes = session_dir / "subagents"
    recipe_path = recipes / "task-e2e.json"
    checkpoint = json.loads((session_dir / "checkpoint.json").read_text(encoding="utf-8"))
    snapshot = checkpoint["children"]
    assert snapshot["schema_version"] == 2 and snapshot["kind"] == "local"
    assert snapshot["owner_session_id"] == sid and snapshot["owner_agent_id"] == "root"
    entry = snapshot["pending"]["root.1"]
    assert entry["task_id"] == "task-e2e" and entry["attempt"] == 1
    assert entry["model"] == "model-child"
    assert entry["worktree"] is True and entry["isolation"] == "worktree"
    assert entry["strict_worktree"] is True
    assert entry["isolation_note"] == "note-e2e"
    assert entry["brief"] == _WT_BRIEF
    assert entry["parent_conversation_id"] == "label-e2e"
    assert entry["recipe_sha256"] == hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    assert entry["resume_state_sha256"] is None
    assert (recipes.stat().st_mode & 0o777) == 0o700
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert not (recipes / "task-e2e.state.json").exists()
    assert json.loads(recipe_path.read_text(encoding="utf-8"))["status"] == "spawned"

    root2 = FakeModel(script)
    deps2, _ = make_deps(
        root2,
        FakeBridge(),
        approval_mode="ultra",
        role_model_factory=role_factory,
    )
    second = resume_task(cfg, deps2, sid)
    assert second.stop_reason == "finish" and second.summary == "root done"
    assert len(root2.calls) == 2
    assert all("ролью coder" not in call[0]["content"] for call in root1.calls + root2.calls)
    assert role_calls == ["model-child"] and len(child_models) == 1
    assert len(child_models[0].calls) >= 2
    assert "ролью coder" in child_models[0].calls[0][0]["content"]
    assert any("write isolated file" in str(m.get("content", "")) for c in child_models[0].calls for m in c)
    assert not (ws / "restored_child.txt").exists(), "restored strict child wrote into shared workspace"
    steps = [
        json.loads(line)
        for line in (session_dir / "session.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert any(
        row.get("agent") == "root.1" and row.get("tool") == "write" and row.get("ok") is True
        for row in steps
    )
    assert not any(
        row.get("kind") in {"child_worktree_failed", "child_isolation_failed", "child_isolation_degraded"}
        for row in steps
    )
    final = json.loads(recipe_path.read_text(encoding="utf-8"))
    assert final["task_id"] == "task-e2e" and final["model"] == "model-child"
    assert final["worktree"] is True and final["isolation"] == "worktree"
    assert final["strict_worktree"] is True and final["isolation_note"] == "note-e2e"
    assert final["parent_conversation_id"] == "label-e2e"
    assert final["attempts"] == 1 and final["status"] == "completed"
    assert final["effective_tools"] == entry["effective_tools"]
    assert "objective: write isolated file" in final["goal"]
    assert (recipes / "task-e2e.state.json").is_file()
    assert (recipes / "task-e2e.state.json").stat().st_mode & 0o777 == 0o600


def test_real_resume_refuses_saved_model_without_legitimate_factory_before_model_call(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, session={"checkpoint_every": 1})
    ws = Path(cfg.workspace.root)
    _git_workspace(ws)
    sid = "s-e2e-model-refusal"

    def script(messages):
        if "ролью coder" in messages[0]["content"]:
            return act("finish", summary="child should not run")
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return act("spawn", role="coder", goal="write file", task_id="task-model", model="model-child")
        if n == 1 and any("создан" in str(m.get("content", "")) for m in messages[-4:]):
            return act("wait_children")
        return act("finish", summary="root done")

    def role_factory(_mid: str):
        return FakeModel(script), cfg.model

    stop = threading.Event()

    def observer(_step: int, _reason: str) -> None:
        stop.set()

    root1 = FakeModel(script)
    deps1, _ = make_deps(
        root1,
        FakeBridge(),
        approval_mode="ultra",
        should_stop=stop.is_set,
        checkpoint_observer=observer,
        role_model_factory=role_factory,
    )
    first = run_task(cfg, deps1, "parent task", sid)
    assert first.stop_reason == "stopped"
    session_dir = Path(cfg.session.dir) / sid
    recipe_path = session_dir / "subagents" / "task-model.json"
    recipe_before = recipe_path.read_bytes()
    cp_before = (session_dir / "checkpoint.json").read_bytes()

    root2 = FakeModel(script)
    deps2, _ = make_deps(root2, FakeBridge(), approval_mode="ultra")  # deliberately no role_model_factory
    with pytest.raises(SessionError, match="child_snapshot_model_unsupported"):
        resume_task(cfg, deps2, sid)
    assert root2.calls == []
    assert recipe_path.read_bytes() == recipe_before
    assert (recipe_path.stat().st_mode & 0o777) == 0o600
    assert (session_dir / "checkpoint.json").read_bytes() == cp_before
    assert not (ws / "restored_child.txt").exists()


def test_session_checkpoint_legacy_and_corrupt_children_refuse_before_model(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    sid = "s-corrupt-children"
    recipe_payload = {
        "step": 0,
        "protocol_errors": 0,
        "messages": [{"role": "user", "content": "Задача: t"}],
        "goal": "t",
        "role": "lead",
        "tokens_total": 0,
    }

    session = Session(Path(cfg.session.dir), sid).create()
    legacy = {
        "schema_version": 1,
        "kind": "local",
        "counter": 1,
        "queue": [["root.1", "coder", "legacy goal"]],
    }
    session.write_checkpoint({**recipe_payload, "children": legacy})
    checkpoint_bytes = session.checkpoint_path.read_bytes()
    model = FakeModel([act("finish", summary="must not run")])
    deps, _ = make_deps(model, FakeBridge())
    with pytest.raises(SessionError, match="child_snapshot_legacy_unsupported"):
        resume_task(cfg, deps, sid)
    assert model.calls == []
    assert session.checkpoint_path.read_bytes() == checkpoint_bytes

    # Empty legacy children stays compatible with ordinary resume.
    sid2 = "s-legacy-empty-children"
    session2 = Session(Path(cfg.session.dir), sid2).create()
    session2.write_checkpoint({**recipe_payload, "children": {
        "schema_version": 1, "kind": "local", "counter": 3, "queue": [],
    }})
    model2 = FakeModel([act("finish", summary="resumed")])
    deps2, _ = make_deps(model2, FakeBridge())
    report2 = resume_task(cfg, deps2, sid2)
    assert report2.stop_reason == "finish" and report2.summary == "resumed"
    assert len(model2.calls) == 1

    # Unknown/corrupt schema 2 children state maps to typed SessionError before any model call.
    sid3 = "s-bad-children"
    session3 = Session(Path(cfg.session.dir), sid3).create()
    bad_children = {
        "schema_version": 2,
        "kind": "local",
        "owner_session_id": sid3,
        "owner_agent_id": "root",
        "counter": 0,
        "spawn_attempts": 0,
        "queue": [],
        "pending": {},
        "child_limits": {},
        "unknown": True,
    }
    session3.write_checkpoint({**recipe_payload, "children": bad_children})
    model3 = FakeModel([act("finish", summary="must not run")])
    deps3, _ = make_deps(model3, FakeBridge())
    with pytest.raises(SessionError, match="child_snapshot_invalid"):
        resume_task(cfg, deps3, sid3)
    assert model3.calls == []


def test_direct_snapshot_bool_types_are_rejected_not_coerced(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    calls: list[dict] = []
    manager = _manager(recipes, calls)
    manager.spawn("researcher", "bool check")
    snapshot = manager.state()
    for key, bad in (("counter", True), ("spawn_attempts", True), ("schema_version", True)):
        patched = json.loads(json.dumps(snapshot))
        patched[key] = bad
        target_calls: list[dict] = []
        target = _manager(recipes, target_calls)
        with pytest.raises(ChildStateError, match="child_snapshot_invalid"):
            target.restore(patched)
        assert target_calls == [] and target._counter == 0 and target._pending == []
    patched = json.loads(json.dumps(snapshot))
    patched["pending"]["root.1"]["attempt"] = True
    target = _manager(recipes, calls)
    with pytest.raises(ChildStateError, match="child_snapshot_invalid"):
        target.restore(patched)
    assert target._counter == 0 and target._pending == []
    assert all(type(entry["attempt"]) is not bool for entry in snapshot["pending"].values())


def test_empty_schema2_snapshot_roundtrip_and_no_task_file_source_binding(tmp_path: Path) -> None:
    recipes = _recipe_dir(tmp_path)
    calls: list[dict] = []
    manager = _manager(recipes, calls)
    empty = manager.state()
    assert empty["schema_version"] == 2 and empty["pending"] == {} and empty["queue"] == []
    other_calls: list[dict] = []
    other = _manager(recipes, other_calls)
    other.restore(empty)
    assert other.state() == empty
    other.restore({"schema_version": 1, "kind": "local", "counter": 7, "queue": []})
    assert other._counter == 7 and other.state()["pending"] == {}
    other.restore(empty)
    assert other._counter == 7  # monotonic: restoring an older empty snapshot cannot rewind the counter

    # A task-less pending child binds no recipe or state files and remains unaffected by on-disk recipes.
    spawn_calls: list[dict] = []
    direct = _manager(recipes, spawn_calls)
    direct.spawn("researcher", "no task binding")
    state = direct.state()
    entry = state["pending"]["root.1"]
    assert entry["task_id"] is None and entry["attempt"] is None
    assert entry["recipe_sha256"] is None and entry["resume_state_sha256"] is None
    (recipes / "unrelated.json").write_text("not used\n", encoding="utf-8")
    restored_calls: list[dict] = []
    restored = _manager(recipes, restored_calls)
    restored.restore(state)
    restored.wait_children()
    assert len(restored_calls) == 1 and restored_calls[0]["task_id"] is None
    assert (recipes / "unrelated.json").read_text(encoding="utf-8") == "not used\n"
