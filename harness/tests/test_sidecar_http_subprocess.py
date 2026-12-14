"""Test the production sidecar CLI over JSONL and OpenAI-compatible HTTP."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from typing import Any

import pytest

from sqwidix.cycle_protocol import validate_event

ROOT = Path(__file__).resolve().parents[2]
MODEL = "sidecar-http-fixture"
FILENAME = "message.txt"
BEFORE = "original\n"
AFTER = "approved edit\n"


@contextmanager
def _mock_provider(actions=None, *, final_observation: str | None = None) -> Iterator[tuple[str, list[str]]]:
    script = iter(actions if actions is not None else [
        ("finish", {"summary": "Plan: change only message.txt"}),
        ("finish", {"summary": "Revised plan: change only the first line of message.txt"}),
        ("ask_user", {"text": "Use the approved wording?"}),
        ("write", {"path": FILENAME, "content": AFTER}),
        ("finish", {"summary": "Updated message.txt"}),
    ])
    calls: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            pass

        def _reply(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                self._reply(200, {"data": [{"id": MODEL}]})
            else:
                self._reply(404, {})

        def do_POST(self) -> None:
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path != "/v1/chat/completions" or request.get("model") != MODEL:
                self._reply(400, {})
                return
            item = next(script, None)
            if item is None:
                calls.append("unexpected")
                self._reply(400, {})
                return
            action, params = item
            if not request.get("messages"):
                self._reply(400, {})
                return
            if final_observation is not None and action == "finish" and not any(
                final_observation in str(message.get("content", "")) for message in request["messages"]
            ):
                calls.append("missing_observation")
                self._reply(400, {})
                return
            calls.append(action)
            self._reply(200, {
                "choices": [{"message": {"content": json.dumps({"action": action, "params": params})}}],
                "usage": {"prompt_tokens": 19, "completion_tokens": 7},
            })

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


class _Sidecar:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.frames: Queue[dict[str, Any] | None] = Queue()
        self.events: list[dict[str, Any]] = []
        self.replies: dict[str, dict[str, Any]] = {}
        self.serial = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        try:
            for line in self.process.stdout:
                try:
                    self.frames.put(json.loads(line))
                except ValueError:
                    self.frames.put({"malformed": True})
        finally:
            self.frames.put(None)

    def _until(self, done: Callable[[], bool], label: str) -> None:
        deadline = time.monotonic() + 12
        while not done():
            try:
                frame = self.frames.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                pytest.fail(f"Timed out waiting for {label}; events: {[e['event'] for e in self.events]}")
            assert frame is not None, f"Sidecar closed while waiting for {label}"
            if "event" in frame:
                validate_event(frame)
                self.events.append(frame)
                if frame["event"] == "error" and frame.get("fatal"):
                    pytest.fail(f"Fatal sidecar event while waiting for {label}: {frame.get('code')}")
            else:
                assert "id" in frame and isinstance(frame.get("ok"), bool), "Invalid sidecar stdout frame"
                self.replies[frame["id"]] = frame

    def event(self, name: str, *, after: int = 0) -> dict[str, Any]:
        def matching() -> Iterator[dict[str, Any]]:
            return (e for e in self.events if e["event"] == name and e.get("seq", 0) > after)

        if name == "ready":
            self._until(lambda: bool(self.events), name)
            assert self.events[0]["event"] == "ready"
            return self.events[0]
        self._until(lambda: next(matching(), None) is not None, name)
        return next(matching())

    def command(self, cmd: str, **params: Any) -> dict[str, Any]:
        self.serial += 1
        ident = f"test-{self.serial}"
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"v": 1, "id": ident, "cmd": cmd, **params}) + "\n")
        self.process.stdin.flush()
        self._until(lambda: ident in self.replies, cmd)
        reply = self.replies.pop(ident)
        assert reply["ok"], f"{cmd}: {reply.get('error', {}).get('code')}"
        return reply["result"]


@contextmanager
def _launch(config: Path, cwd: Path, home: Path) -> Iterator[_Sidecar]:
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "LANG") if key in os.environ}
    env.update(
        HOME=str(home), USERPROFILE=str(home),
        XDG_CONFIG_HOME=str(home / "config"), XDG_DATA_HOME=str(home / "data"), XDG_STATE_HOME=str(home / "state"),
        PYTHONPATH=os.pathsep.join(str(p) for p in (ROOT / "harness" / "src", ROOT / "harness-remote" / "src", ROOT)),
        PYTHONDONTWRITEBYTECODE="1",
    )
    with subprocess.Popen(
        [sys.executable, "-m", "sqwidix.cli", "sidecar", "--json", "--config", str(config)],
        cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8", bufsize=1,
    ) as proc:
        connection = _Sidecar(proc)
        try:
            yield connection
        finally:
            if proc.poll() is None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.close()  # EOF asks the real process to drain rather than orphaning it.
                    proc.wait(timeout=5)
                except (subprocess.TimeoutExpired, BrokenPipeError):
                    proc.kill()
                    proc.wait(timeout=5)
            connection.reader.join(timeout=2)


def test_real_sidecar_plan_revision_question_permission_and_edit(tmp_path: Path) -> None:
    workspace, home, state = (tmp_path / name for name in ("project", "home", "sessions"))
    workspace.mkdir()
    home.mkdir()
    target = workspace / FILENAME
    target.write_text(BEFORE, encoding="utf-8")
    cfg = tmp_path / "sidecar.toml"
    cycle = "http-integration"

    with _mock_provider() as (url, calls):
        cfg.write_text(
            f'[model]\nbase_url = "{url}"\nmodel = "{MODEL}"\ntimeout = 3\n'
            f'[workspace]\nroot = {json.dumps(str(workspace))}\n'
            f'[session]\ndir = {json.dumps(str(state))}\ncheckpoint_every = 1\n'
            '[cycle]\nprofile = "advanced"\n',
            encoding="utf-8",
        )
        with _launch(cfg, workspace, home) as sidecar:
            sidecar.event("ready")
            started = sidecar.command(
                "start", cycle=cycle, session="http-session", resume=False, workspace=str(workspace),
                goal="Update just message.txt using the owner's wording", role="lead", permission="ask",
                deadline={"kind": "minutes", "minutes": 1}, network="denied", plan_before_edit=True,
                limits={"steps": 10, "seconds": 120},
            )
            assert started["cycle"] == cycle

            first = sidecar.event("plan.ready")
            assert sidecar.command("status")["state"] == "waiting_plan"
            assert target.read_text(encoding="utf-8") == BEFORE
            sidecar.command("plan.approve", plan_id=first["plan_id"], decision="revise", note="Edit only the first line")
            revised = sidecar.event("plan.ready", after=first["seq"])
            assert revised["plan_id"] != first["plan_id"]
            assert revised["summary"].startswith("Revised plan:")
            assert target.read_text(encoding="utf-8") == BEFORE
            sidecar.command("plan.approve", plan_id=revised["plan_id"], decision="approve")
            approved = sidecar.event("plan.approved", after=revised["seq"])
            assert approved["plan_id"] == revised["plan_id"] and approved["decision"] == "approve"

            question = sidecar.event("question", after=approved["seq"])
            assert sidecar.command("status")["state"] == "waiting_user"
            assert target.read_text(encoding="utf-8") == BEFORE
            sidecar.command("answer", question_id=question["question_id"], text="Yes, use the approved wording.")
            answer = sidecar.event("question.answered", after=question["seq"])
            assert answer["question_id"] == question["question_id"]
            permission = sidecar.event("permission.request", after=answer["seq"])
            assert target.read_text(encoding="utf-8") == BEFORE
            sidecar.command("permission", permission_id=permission["permission_id"], decision="allow_once")

            finished = sidecar.event("finished", after=permission["seq"])
            assert finished["stop_reason"] == "finish" and finished["partial"] is False
            assert target.read_text(encoding="utf-8") == AFTER
            sidecar.command("shutdown")
            assert sidecar.process.wait(timeout=8) == 0
            assert calls == ["finish", "finish", "ask_user", "write", "finish"]

    events = [event for event in sidecar.events if event.get("cycle") == cycle]
    seqs = [event["seq"] for event in events]
    assert seqs and seqs == sorted(set(seqs))
    usage = [event for event in events if event["event"] == "usage"]
    assert [(event["tokens_in"], event["tokens_out"]) for event in usage] == [(19, 7)] * len(calls)
    checkpoint_files = list(state.glob("*/checkpoint.json"))
    assert any(json.loads(p.read_text(encoding="utf-8")).get("clean_close") for p in checkpoint_files)
    artifact = workspace / ".harness" / "cycles" / cycle
    assert (artifact / "events.jsonl").is_file()
    assert (artifact / "manifest.json").is_file()
    writes = [json.loads(line) for line in (artifact / "writes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [entry["phase"] for entry in writes] == ["before", "after"]
    assert all(entry["rel_path"] == FILENAME and entry["write_seq"] == 1 for entry in writes)
