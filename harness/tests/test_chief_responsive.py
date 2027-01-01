"""P018 C03: the command ingress stays responsive while another executor is blocked."""

import json
import threading
import time
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from conftest import act
from test_sidecar_http_subprocess import _launch


def test_other_project_answers_before_the_first_executor_is_released(tmp_path):
    state = tmp_path / "state"
    waiting, release = threading.Event(), threading.Event()
    requests = {"long": [], "urgent": []}
    side_requests = []
    problems = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def reply(self, content):
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if {"max_tokens", "max_completion_tokens", "max_output_tokens"}.intersection(request):
                problems.append("provider token ceiling")
            context = json.dumps(request.get("messages", []))
            if "[/btw side-question" in context:
                side_requests.append(request)
                self.reply("The long executor is still waiting. No goal change.")
                return
            kind = "urgent" if "URGENT-PROJECT" in context else "long"
            requests[kind].append(request)
            if len(requests[kind]) == 1:
                self.reply(act("read", path="message.txt"))
                return
            if kind == "long":
                waiting.set()
                if not release.wait(15):
                    problems.append("fixture was not released")
            self.reply(act("finish", summary=f"{kind} project answered"))

    configs = {}
    workspaces = {}
    homes = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        serving = threading.Thread(target=provider.serve_forever, daemon=True)
        serving.start()
        for kind in requests:
            workspace, home = tmp_path / kind, tmp_path / f"{kind}-home"
            workspace.mkdir()
            home.mkdir()
            (workspace / "message.txt").write_text(f"{kind}-only marker\n")
            config = tmp_path / f"{kind}.toml"
            config.write_text(
                f'[model]\nbase_url = "http://127.0.0.1:{provider.server_port}/v1"\nmodel = "fixture"\ntimeout = 20\n'
                f'[workspace]\nroot = {json.dumps(str(workspace))}\n'
                f'[session]\ndir = {json.dumps(str(state))}\n[cycle]\nprofile = "simple"\n'
            )
            configs[kind], workspaces[kind], homes[kind] = config, workspace, home
        try:
            with ExitStack() as stack:
                long = stack.enter_context(_launch(configs["long"], workspaces["long"], homes["long"]))
                urgent = stack.enter_context(_launch(configs["urgent"], workspaces["urgent"], homes["urgent"]))
                stack.callback(release.set)
                long.event("ready")
                urgent.event("ready")
                base = {"resume": False, "role": "lead", "permission": "read_only", "network": "denied",
                        "deadline": {"kind": "minutes", "minutes": 1}, "limits": {"steps": 4, "seconds": 60}}
                long.command("start", **base, cycle="c-long", session="s-long", workspace=str(workspaces["long"]), goal="LONG-PROJECT read message.txt")
                assert waiting.wait(10)
                checkpoint = state / "s-long" / "checkpoint.json"
                before = checkpoint.read_bytes()
                with pytest.raises(AssertionError, match="start: cycle_active"):
                    long.command("start", **base, cycle="c-overlap", session="s-overlap",
                                 workspace=str(workspaces["long"]), goal="Do not replace the active task")
                assert len(requests["long"]) == 2 and not release.is_set()
                status_started = time.monotonic()
                status = long.command("status")
                status_ms = (time.monotonic() - status_started) * 1000
                assert status["cycle"] == "c-long" and status["session"] == "s-long" and status["state"] == "running"
                answer = long.command("btw", text="What is the progress?")
                assert answer["ephemeral"] is True and "still waiting" in answer["answer"]
                urgent_started = time.monotonic()
                urgent.command("start", **base, cycle="c-urgent", session="s-urgent", workspace=str(workspaces["urgent"]), goal="URGENT-PROJECT read message.txt")
                done = urgent.event("finished")
                urgent_ms = (time.monotonic() - urgent_started) * 1000
                assert not release.is_set(), "second project answered only after the blocked executor"
                assert done["summary"] == "urgent project answered" and done["partial"] is False
                assert checkpoint.read_bytes() == before
                assert long.command("status")["state"] == "running"
                assert not any(e.get("event") == "finished" for e in long.events)
                release.set()
                assert long.event("finished")["stop_reason"] == "finish"
                for connection in (long, urgent):
                    connection.command("shutdown")
                    assert connection.process.wait(timeout=5) == 0
        finally:
            release.set()
            provider.shutdown()
            serving.join(timeout=2)
    assert problems == [] and len(side_requests) == 1
    assert [len(requests[kind]) for kind in ("long", "urgent")] == [2, 2]
    assert "urgent-only marker" in json.dumps(requests["urgent"][-1]["messages"])
    assert "long-only marker" not in json.dumps(requests["urgent"][-1]["messages"])
    assert "What is the progress?" not in json.dumps(requests["long"][-1]["messages"])
    for kind in requests:
        assert (workspaces[kind] / "message.txt").read_text() == f"{kind}-only marker\n"
        rows = [json.loads(line) for line in (state / f"s-{kind}" / "session.jsonl").read_text().splitlines()]
        assert sum(row.get("kind") == "start" for row in rows) == 1
        assert not any(row.get("kind") == "resume" for row in rows)
    print(json.dumps({"profile": "P018-loopback-two-sidecars", "status_ms": round(status_ms, 3),
                      "urgent_before_release_ms": round(urgent_ms, 3), "main_post": 2, "urgent_post": 2, "btw_post": 1}))
