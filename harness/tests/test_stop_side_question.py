"""P016: the side question belongs to the active cycle's shutdown boundary."""

import io
import json
import threading

from conftest import act, make_config, make_deps
from sqwidix.model import ModelReply
from sqwidix.sidecar import SidecarServer


def test_stop_waits_for_side_question_before_terminal(tmp_path):
    cfg = make_config(tmp_path)
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / "input.txt").write_text("fixture")
    main_entered, main_release = threading.Event(), threading.Event()
    btw_entered, btw_release = threading.Event(), threading.Event()
    main_calls = []

    class Model:
        def check(self):
            return True

        def complete(self, messages):
            if any("[/btw side-question" in str(message.get("content", "")) for message in messages):
                btw_entered.set()
                assert btw_release.wait(5)
                return ModelReply("side question finished")
            main_calls.append(1)
            if len(main_calls) == 2:
                main_entered.set()
                assert main_release.wait(5)
            return ModelReply(act("read", path="input.txt"))

    out = io.StringIO()
    model = Model()
    server = SidecarServer(cfg, stdin=io.StringIO(), stdout=out, stderr=io.StringIO(),
                           deps_factory=lambda *_: make_deps(model)[0])

    def command(name, ident, **params):
        server.handle_command(json.dumps({"v": 1, "id": ident, "cmd": name, **params}))

    command("start", "start", cycle="c-btw-stop", session="s-btw-stop", resume=False,
            workspace=str(workspace), goal="fixture", role="lead", permission="read_only", network="denied",
            deadline={"kind": "minutes", "minutes": 1})
    try:
        assert main_entered.wait(3)
        command("btw", "side", text="Progress?")
        assert btw_entered.wait(3)
        command("stop", "stop-first", mode="graceful", target="cycle")
        command("stop", "stop-repeat", mode="graceful", target="cycle")
        main_release.set()
        assert server._worker is not None
        server._worker.join(0.15)
        assert server._worker.is_alive(), "cycle terminal preceded side-question worker exit"
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        assert not [row for row in rows if row.get("event") == "stopped"]
    finally:
        main_release.set()
        btw_release.set()
        if server._worker is not None:
            server._worker.join(5)
        if server._btw_worker is not None:
            server._btw_worker.join(5)
    assert not server._worker.is_alive() and not server._btw_worker.is_alive()
    rows = [json.loads(line) for line in out.getvalue().splitlines()]
    terminal = [i for i, row in enumerate(rows) if row.get("event") == "stopped"]
    side_reply = [i for i, row in enumerate(rows) if row.get("id") == "side"]
    assert len(terminal) == len(side_reply) == 1 and side_reply[0] < terminal[0]
    assert len(main_calls) == 2
