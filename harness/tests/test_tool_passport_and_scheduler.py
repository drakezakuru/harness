"""Tests for ToolPassport, BatchBarrierScheduler & ReadTracker (`SID-11`)."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from sqwidix.code_search import ReadTracker
from sqwidix.stop import CancelToken
from sqwidix.tool_passport import BatchBarrierScheduler, get_passport


def test_passport_host_metadata_hidden_and_fail_closed_default() -> None:
    p_read = get_passport("read")
    assert p_read.read_only is True and p_read.concurrent_safe is True
    assert p_read.public_schema_fields() == ("name",)

    p_write = get_passport("write")
    assert p_write.read_only is False and p_write.destructive is True and p_write.concurrent_safe is False

    p_unknown = get_passport("unknown_custom_tool")
    assert p_unknown.read_only is False and p_unknown.destructive is True and p_unknown.concurrent_safe is False


def test_parallel_readonly_and_serial_destructive_barrier_plus_budget_offload(tmp_path: Path) -> None:
    events: list[str] = []
    active_readers = 0
    max_concurrent_readers = 0
    saw_active_reader_on_write = False
    lock = threading.Lock()

    def executor(action_type: str, params: dict) -> str:
        nonlocal active_readers, max_concurrent_readers, saw_active_reader_on_write
        if action_type == "read":
            with lock:
                active_readers += 1
                max_concurrent_readers = max(max_concurrent_readers, active_readers)
                events.append(f"read-start:{params['id']}")
            time.sleep(0.03)
            with lock:
                active_readers -= 1
                events.append(f"read-end:{params['id']}")
            return params.get("payload", "ok")
        with lock:
            if active_readers > 0:
                saw_active_reader_on_write = True
            events.append(f"write:{params['id']}")
        return "written"

    sched = BatchBarrierScheduler(executor, session_artifacts_dir=tmp_path / "artifacts")
    outs = sched.run_batch([
        ("read", {"id": 1, "payload": "sk-12345678901234567890 " + ("X" * 40_000)}),
        ("read", {"id": 2, "payload": "small"}),
        ("write", {"id": 3}),
        ("read", {"id": 4, "payload": "after-write"}),
    ])
    assert max_concurrent_readers >= 2
    assert saw_active_reader_on_write is False
    # Barrier guarantees read-1 and read-2 finish BEFORE write-3 starts
    write_idx = events.index("write:3")
    assert events.index("read-end:1") < write_idx and events.index("read-end:2") < write_idx
    assert write_idx < events.index("read-start:4")

    # Over-budget output offloaded to redacted 0600 artifact inside <untrusted_content>
    assert "artifact_id:" in outs[0] and "<untrusted_content" in outs[0]
    assert "sk-1234" not in outs[0]
    art = list((tmp_path / "artifacts").glob("tool-*.txt"))
    assert len(art) == 1 and (art[0].stat().st_mode & 0o777) == 0o600
    assert "sk-1234" not in art[0].read_text(encoding="utf-8")

    # CancelToken aborts pending items before launch
    tok = CancelToken()
    tok.request("interrupt")
    canceled_outs = BatchBarrierScheduler(executor, cancel=tok).run_batch([("read", {"id": 9})])
    assert canceled_outs == ["aborted: cancelled before launch"]


def test_read_tracker_invalidated_on_write_and_compact() -> None:
    rt = ReadTracker()
    digest = rt.record("src/a.py", b"hello\r\n", agent_id="agent-1", context_epoch=1, full_read=True)
    assert rt.get_base_sha256("src/a.py", agent_id="agent-1", context_epoch=1) == (digest, True)
    assert rt.get_base_sha256("src/a.py", agent_id="agent-2", context_epoch=1) is None  # agent isolation
    rt.invalidate("src/a.py", agent_id="agent-1", context_epoch=1)
    assert rt.get_base_sha256("src/a.py", agent_id="agent-1", context_epoch=1) is None

    rt.record("src/b.py", b"world\n", agent_id="agent-1", context_epoch=1, full_read=True)
    rt.invalidate_agent("agent-1")  # compaction/context_epoch invalidates old reads for that agent
    assert rt.get_base_sha256("src/b.py", agent_id="agent-1", context_epoch=1) is None
