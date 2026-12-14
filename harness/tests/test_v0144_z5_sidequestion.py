"""Verify a real sidecar RPC stays off the main steer queue."""
import io
import json
import threading
from pathlib import Path

from conftest import FakeModel, act
from sqwidix.config import parse
from sqwidix.loop import Deps
from sqwidix.sidecar import SidecarServer


def test_side_question_during_cycle_never_steers(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    started, release = threading.Event(), threading.Event()
    class Model(FakeModel):
        def complete(self, messages):
            if "What is the plan?" in str(messages[-1]):
                return "A separate answer."
            if not self.calls:
                reply = super().complete(messages)
                started.set()
                release.wait(10)
                return reply
            return super().complete(messages)
    model = Model([act("search_files", pattern="*.py"), act("finish", summary="done")])
    cfg = parse({"workspace": {"root": str(workspace)}, "session": {"dir": str(tmp_path / "sessions")}})
    output = io.StringIO()
    srv = SidecarServer(cfg, stdin=io.StringIO(), stdout=output, stderr=io.StringIO(),
                        deps_factory=lambda *_: Deps(model=model, approval_mode="ultra"))
    def send(**values):
        srv.handle_command(json.dumps({"v": 1, **values}))
    send(id="start", cmd="start", cycle="cy-test", session="ses-test", resume=False,
         workspace=str(workspace), goal="Find files", role="coder", permission="full",
         network="denied", deadline={"kind": "minutes", "minutes": 5})
    try:
        assert started.wait(8)
        send(id="side", cmd="btw", text="What is the plan?")
        assert srv._btw_worker is not None
        srv._btw_worker.join(5)
        reply = next(f for f in map(json.loads, output.getvalue().splitlines()) if f.get("id") == "side")
        assert reply["ok"] and reply["result"]["ephemeral"]
        assert reply["result"]["answer"] == "A separate answer."
    finally:
        release.set()
        if srv._worker is not None:
            srv._worker.join(8)
    assert all("What is the plan?" not in str(messages) for messages in model.calls)
