import asyncio
import threading
import uuid
from types import SimpleNamespace

from sqwidix.server_model import ServerChatReply
from sqwidix.server_runtime import compute_result, run_server_task, tree_manifest

from swarmdeck.runtime.harness import (
    HarnessActuator,
    cleanup_published_result,
    produce_parent_result,
    spawn_capable,
)
from swarmdeck.services import harness_children, harness_results


def test_actuator_child_result_merge_preserves_both_conflicting_versions(tmp_path):
    owner, node, parent, child = (uuid.uuid4() for _ in range(4))
    store = tmp_path / "store"
    run = tmp_path / "run"
    child_work = tmp_path / "child"
    for work, version in ((run / "work", "parent"), (child_work, "child")):
        work.mkdir(parents=True)
        (work / "conflict.txt").write_text(version)
        (work / f"{version}.txt").write_text(version)

    child_out = store / harness_results.remote_path(owner, node, child)
    child_out.parent.mkdir(parents=True)
    result = compute_result((), child_work, child_out)
    prepared = SimpleNamespace(owner_id=owner, node_id=node, run_id=parent, manifest=(),
                               bootstrap=SimpleNamespace(capabilities=["children.spawn"]))
    assert spawn_capable(prepared)
    part = harness_children.ChildPart("root.1", child, owner, node, result.files, result.deleted)

    files, deleted, evidence = produce_parent_result(store_root=store, prepared=prepared, run_dir=run, parts=(part,))

    out = store / harness_results.remote_path(owner, node, parent)
    assert deleted == ()
    assert [entry.path for entry in files] == ["child.txt", "parent.txt"]
    assert tree_manifest(out) == files
    assert [entry["path"] for entry in evidence["conflicts"]] == ["conflict.txt"]
    conflicts = out.parent / "conflicts"
    assert (conflicts / "root" / "conflict.txt").read_text() == "parent"
    assert (conflicts / "root.1" / "conflict.txt").read_text() == "child"
    cleanup_published_result(out)
    assert not out.exists() and not conflicts.exists()
    assert child_out.is_dir()


def test_actuator_model_deadline_cancels_gateway_and_frees_worker(tmp_path):
    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def gateway(prepared, token, auth, messages, n):
            if prepared.slow:
                entered.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return ServerChatReply('{"action":"finish","params":{"summary":"ok"}}', 2, 1)

        actuator = SimpleNamespace(_call_model=gateway)
        work = tmp_path / "work"
        work.mkdir()
        loop = asyncio.get_running_loop()

        async def job(slow, seconds):
            chat = HarnessActuator._chat_bridge(actuator, SimpleNamespace(slow=slow), "synthetic", None,
                                                SimpleNamespace(stop=threading.Event()), loop)
            return await asyncio.to_thread(
                run_server_task, goal="job", role="coder", workdir=work, session_dir=tmp_path / "sessions",
                session_id="slow" if slow else "fast", max_seconds=seconds, chat=chat, bounded_chat=chat,
            )

        slow = await job(True, 0.3)
        assert entered.is_set() and cancelled.is_set()
        assert (slow.stop_reason, slow.model_calls, slow.unknown_usage_calls) == ("seconds_exhausted", 0, 1)
        fast = await job(False, 2)
        assert (fast.stop_reason, fast.model_calls) == ("finish", 1)

    asyncio.run(asyncio.wait_for(run(), timeout=5))
