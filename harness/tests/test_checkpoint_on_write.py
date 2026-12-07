from __future__ import annotations

import json
from pathlib import Path

from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.limits import Limits
from sqwidix.loop import Deps, run_task
from sqwidix.model import ModelReply
from sqwidix.write_journal import WriteHook, WriteJournal


def test_checkpoint_written_before_and_after_each_write_and_unpaired_warns(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sdir = tmp_path / "sess"
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )

    replies = [
        ModelReply(text='{"action": "write", "params": {"path": "out.txt", "content": "v1\\n"}}', input_tokens=5, output_tokens=5),
        ModelReply(text='{"action": "finish", "params": {"summary": "written", "limitations": ""}}', input_tokens=5, output_tokens=5),
    ]

    class _SeqModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return replies.pop(0)

    rep = run_task(cfg, Deps(model=_SeqModel(), approval_mode="ultra", unsafe_auto=True), "write out.txt", "s-write")
    assert rep.stop_reason == "finish"
    assert (ws / "out.txt").read_text(encoding="utf-8") == "v1\n"

    journal = WriteJournal(sdir / "s-write")
    assert len(journal._records) == 2
    assert [r.phase for r in journal._records] == ["before", "after"]
    assert journal._records[0].write_seq == journal._records[1].write_seq == 1
    assert journal.unpaired_writes() == []

    cp = json.loads((sdir / "s-write" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["write_seq"] == 1
    assert cp["last_checkpoint_reason"] == "write"

    # Simulate crash mid-write (unpaired 'before') -> WriteJournal reports resume warning
    events: list[tuple[str, int]] = []
    j2 = WriteJournal(sdir / "s-crash")
    j2.record_before("mid.txt", before_sha256=None, step=3)
    assert len(j2.unpaired_writes()) == 1
    assert "mid.txt" in j2.resume_warnings()[0]

    hook = WriteHook(j2, ws, checkpoint_cb=lambda reason, seq: events.append((reason, seq)))
    seq_done = hook.execute_write("mid2.txt", b"safe\n", step=4)
    assert seq_done == 2
    assert events == [("before_write", 2), ("after_write", 2)]
