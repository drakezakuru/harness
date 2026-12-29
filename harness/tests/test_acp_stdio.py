"""S134-07/S134-25: ACP-сервер на stdio поверх движка; секреты клиента — только в памяти."""

from __future__ import annotations

import io
import itertools
import json
import os
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any

import pytest

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.acp import AcpServer
from sqwidix.acp_secrets import ClientSecretStore
from sqwidix.actions import Action, validate
from sqwidix.loop import AgentLoop, Deps, _build, run_task
from sqwidix.port import ToolPort
from sqwidix.session import MemorySession
from test_port_surface import RecordingPort

FAKE_ACP_SECRET = "-".join(["acp", "fixture", "7Q2mZ9", "not", "a", "real", "credential"])
FAKE_PERM_SECRET = "-".join(["acp", "fixture", "permission", "Q7m2Z9"])


class AcpClient:
    """Pseudo-terminal: два pipe-канала, сервер в потоке, клиент читает JSONL."""

    def __init__(self, cfg, deps: Deps, *, secrets: ClientSecretStore | None = None,
                 permission_timeout_s: float = 5.0, approval_mode: str = "careful",
                 clock=None, run_task_fn=None) -> None:
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        self.stdin = os.fdopen(self.in_r, "r", encoding="utf-8")
        self.stdout = os.fdopen(self.out_w, "w", encoding="utf-8")
        self.secrets = secrets if secrets is not None else ClientSecretStore()
        kwargs: dict[str, Any] = {
            "stdin": self.stdin,
            "stdout": self.stdout,
            "secrets": self.secrets,
            "permission_timeout_s": permission_timeout_s,
            "approval_mode": approval_mode,
        }
        if clock is not None:
            kwargs["clock"] = clock
        if run_task_fn is not None:
            kwargs["run_task_fn"] = run_task_fn
        self.server = AcpServer(cfg, deps=deps, **kwargs)
        self.thread = threading.Thread(target=self.server.serve, daemon=True)
        self.thread.start()
        self._queue: Queue[dict] = Queue()
        self.received: list[dict] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._next_id = 0

    def _read(self) -> None:
        with os.fdopen(self.out_r, "r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                message = json.loads(line)
                self.received.append(message)
                self._queue.put(message)

    def close(self) -> None:
        try:
            os.close(self.in_w)
        except OSError:
            pass
        self.thread.join(timeout=5)
        try:
            self.stdout.close()
        except OSError:
            pass
        self._reader.join(timeout=5)
        self.stdin.close()

    def send(self, message: dict) -> None:
        os.write(self.in_w, (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))

    def request(self, method: str, params: dict | None = None) -> int:
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params or {}})
        return self._next_id

    def notify(self, method: str, params: dict | None = None) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def respond(self, request_id: object, result: dict) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def wait(self, predicate, timeout: float = 10.0) -> dict:
        pending: list[dict] = []
        deadline = time.monotonic() + timeout
        try:
            while True:
                for index, message in enumerate(pending):
                    if predicate(message):
                        found = pending.pop(index)
                        return found
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"ACP message not received; got {self.received[-5:]}")
                try:
                    pending.append(self._queue.get(timeout=remaining))
                except Empty:
                    raise AssertionError(f"ACP message not received; got {self.received[-5:]}") from None
        finally:
            for message in pending:
                self._queue.put(message)

    def wait_response(self, request_id: int, timeout: float = 10.0) -> dict:
        return self.wait(lambda message: message.get("id") == request_id
                         and ("result" in message or "error" in message), timeout)

    def wait_method(self, method: str, timeout: float = 10.0) -> dict:
        return self.wait(lambda message: message.get("method") == method, timeout)


def _client(tmp_path: Path, model: FakeModel, *, secrets: ClientSecretStore | None = None,
            approval_mode: str = "careful", permission_timeout_s: float = 5.0,
            clock=None, run_task_fn=None, **deps_kw) -> tuple[AcpClient, object]:
    cfg = make_config(tmp_path, **deps_kw.pop("config_sections", {}))
    deps, _ = make_deps(model, **deps_kw)
    client = AcpClient(cfg, deps, secrets=secrets, approval_mode=approval_mode,
                       permission_timeout_s=permission_timeout_s, clock=clock,
                       run_task_fn=run_task_fn)
    return client, cfg


def _initialize(client: AcpClient) -> dict:
    request_id = client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    response = client.wait_response(request_id)
    assert "result" in response, response
    return response["result"]


def _new_session(client: AcpClient, tmp_path: Path, *, servers: list | None = None) -> str:
    request_id = client.request("session/new", {"cwd": str(tmp_path), "mcpServers": servers or []})
    response = client.wait_response(request_id)
    assert "result" in response, response
    return response["result"]["sessionId"]


def _prompt(client: AcpClient, session_id: str, text: str) -> int:
    return client.request("session/prompt", {"sessionId": session_id,
                                             "prompt": [{"type": "text", "text": text}]})


def _updates(client: AcpClient, session_id: str, tool_call_id: str | None = None) -> list[dict]:
    updates: list[dict] = []
    for message in list(client.received):
        if message.get("method") != "session/update":
            continue
        if message.get("params", {}).get("sessionId") != session_id:
            continue
        update = message.get("params", {}).get("update", {})
        if tool_call_id is None or update.get("toolCallId") == tool_call_id:
            updates.append(update)
    return updates


def _permission_messages(client: AcpClient) -> list[dict]:
    return [message for message in list(client.received)
            if message.get("method") == "session/request_permission"]


def _assert_no_legacy_permission_method(client: AcpClient) -> None:
    assert not any(message.get("method") == "session/requestPermission"
                   for message in list(client.received))


def test_initialize_and_session_methods(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, FakeModel([]))
    try:
        result = _initialize(client)
        assert result["protocolVersion"] == 1
        assert result["agentCapabilities"]["loadSession"] is True
        assert result["agentInfo"]["name"] == "sqwidix"

        session_id = _new_session(client, tmp_path)
        assert session_id.startswith("acp-")

        request_id = client.request("session/load", {"sessionId": session_id, "cwd": str(tmp_path)})
        loaded = client.wait_response(request_id)
        assert loaded["result"]["sessionId"] == session_id

        missing = client.request("session/load", {"sessionId": "acp-missing"})
        assert "error" in client.wait_response(missing)

        unknown = client.request("session/whatever", {})
        assert "error" in client.wait_response(unknown)
    finally:
        client.close()


def test_prompt_streams_agent_message_and_unpermissioned_tool_calls(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("данные", encoding="utf-8")
    client, cfg = _client(tmp_path, FakeModel([act("read", path="a.txt"), act("finish", summary="готово")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "прочитай a.txt")

        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not _permission_messages(client)
        _assert_no_legacy_permission_method(client)

        updates = _updates(client, session_id, "call-1-read")
        # The valid no-permission protocol stays tool_call(in_progress) -> tool_call_update(completed).
        assert [update["sessionUpdate"] for update in updates] == ["tool_call", "tool_call_update"]
        assert updates[0]["status"] == "in_progress"
        assert updates[1]["status"] == "completed"
        assert not any(update.get("status") == "pending" for update in _updates(client, session_id))

        chunks = [item["params"]["update"]["content"]["text"] for item in client.received
                  if item.get("method") == "session/update"
                  and item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"]
        assert "готово" in "".join(chunks)
        assert (Path(cfg.session.dir) / "acp" / f"{session_id}.json").is_file()
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


@pytest.mark.parametrize(("allowed", "phases"), [
    (True, ["pending", "start", "done"]),
    (False, ["pending", "done"]),
])
def test_loop_reuses_action_tool_call_id_across_permission_lifecycle(
    tmp_path: Path, allowed: bool, phases: list[str],
) -> None:
    (tmp_path / "work").mkdir()
    cfg = make_config(tmp_path)
    events: list[dict[str, Any]] = []
    deps, _ = make_deps(
        FakeModel([act("write", path="note.txt", content="x"), act("finish", summary="ok")]),
        approval_mode="careful",
        action_observer=events.append,
        confirm_action=lambda action, label, reason: allowed,
    )
    report = run_task(cfg, deps, "запиши note.txt", "acp-loop-id")
    assert report.stop_reason == "finish"
    write_events = [event for event in events if event.get("action") == "write"]
    assert [event["phase"] for event in write_events] == phases
    assert {event["toolCallId"] for event in write_events} == {"call-1-write"}
    assert ((tmp_path / "work" / "note.txt").exists()) is allowed


@pytest.mark.parametrize("allowed", [True, False])
def test_child_loop_pending_permission_emits_no_child_step_and_one_terminal_event(
    tmp_path: Path, allowed: bool,
) -> None:
    (tmp_path / "work").mkdir()
    cfg = make_config(tmp_path)
    child_events: list[tuple[str, dict[str, Any]]] = []
    action_events: list[dict[str, Any]] = []
    port = RecordingPort()

    def confirm(action: Action, label: str, reason: str) -> bool:
        assert action.type == "write"
        pending = [event for event in action_events if event.get("action") == "write"]
        assert [event["phase"] for event in pending] == ["pending"]
        assert pending[0]["toolCallId"] == "call-1-write"
        assert not [payload for name, payload in child_events if name == "child_step"]
        return allowed

    deps, _ = make_deps(
        FakeModel([]),
        approval_mode="careful",
        ephemeral=True,
        child_observer=lambda name, payload: child_events.append((name, payload)),
        action_observer=action_events.append,
        confirm_action=confirm,
    )
    root = _build(cfg, deps, MemorySession(Path(cfg.session.dir), "child-feed"), role="coder")
    child = AgentLoop(root.s, agent_id="child-1", role="coder", goal="write note", depth=1,
                      allowed=frozenset({"write", "finish"}), port=port)
    result = child._execute(validate("write", {"path": "note.txt", "content": "x"}))
    assert result is None
    write_events = [event for event in action_events if event.get("action") == "write"]
    assert [event["phase"] for event in write_events] == (
        ["pending", "start", "done"] if allowed else ["pending", "done"]
    )
    assert {event["toolCallId"] for event in write_events} == {"call-1-write"}
    if allowed:
        assert port.calls == [("write", {"path": "note.txt", "content": "x"})]
    else:
        assert port.calls == []
    steps = [payload for name, payload in child_events if name == "child_step"]
    assert len(steps) == 1
    assert steps[0]["child_id"] == "child-1"
    assert steps[0]["kind"] == "edit"
    assert steps[0]["label"] == "write"
    assert steps[0]["detail"] == "note.txt"
    assert type(steps[0]["ms"]) is int and steps[0]["ms"] >= 0


def test_explicit_tool_call_id_correlates_start_progress_done_notifications(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([]))
    stdout = io.StringIO()
    server = AcpServer(cfg, deps=deps, stdin=io.StringIO(""), stdout=stdout,
                       wait_progress_interval_s=0.02,
                       active_workers_provider=lambda: [{"worker_id": "child-1"}])
    session_id = server._request("session/new", {"cwd": str(tmp_path)})["sessionId"]
    session = server._session(session_id)
    assert session is not None
    call_id = "call-7-wait_children"
    server._tool_event(session, {"phase": "start", "action": "wait_children", "step": 7,
                                  "label": "wait_children", "note": "", "toolCallId": call_id})
    deadline = time.monotonic() + 2.0
    while "progress" not in stdout.getvalue() and time.monotonic() < deadline:
        time.sleep(0.01)
    server._tool_event(session, {"phase": "progress", "action": "wait_children", "step": 7,
                                  "label": "wait_children", "note": "", "toolCallId": call_id,
                                  "elapsed_s": 0.1, "active_workers": [{"worker_id": "child-1"}]})
    server._tool_event(session, {"phase": "done", "action": "wait_children", "step": 7,
                                  "label": "wait_children", "note": "ok", "toolCallId": call_id})
    server._shutdown()
    messages = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    updates = [message["params"]["update"] for message in messages
               if message.get("method") == "session/update"]
    assert updates
    assert {update["toolCallId"] for update in updates} == {call_id}
    assert updates[0]["sessionUpdate"] == "tool_call"
    assert updates[0]["status"] == "in_progress"
    assert any("progress" in update and update["status"] == "in_progress" for update in updates)
    assert updates[-1]["sessionUpdate"] == "tool_call_update"
    assert updates[-1]["status"] == "completed"


def test_request_permission_allow_once_correlates_one_tool_call_id(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([act("write", path="note.txt", content="x"),
                                               act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши note.txt")
        permission = client.wait_method("session/request_permission")
        _assert_no_legacy_permission_method(client)
        params = permission["params"]
        assert params["sessionId"] == session_id
        assert {option["optionId"] for option in params["options"]} >= {
            "allow_once", "allow_always", "reject_once",
        }
        assert "записи" in params["reason"] or "write" in params["toolCall"]["title"]
        tool_call_id = params["toolCall"]["toolCallId"]
        assert tool_call_id == "call-1-write"
        assert params["toolCall"]["status"] == "pending"

        pending_updates = [update for update in _updates(client, session_id, tool_call_id)
                           if update.get("status") == "pending"]
        assert len(pending_updates) == 1
        assert pending_updates[0]["sessionUpdate"] == "tool_call"
        assert pending_updates[0]["title"] == params["toolCall"]["title"]
        assert pending_updates[0]["kind"] == params["toolCall"]["kind"]
        received = list(client.received)
        pending_index = next(index for index, message in enumerate(received)
                             if message.get("method") == "session/update"
                             and message["params"]["update"].get("toolCallId") == tool_call_id
                             and message["params"]["update"].get("status") == "pending")
        permission_index = next(index for index, message in enumerate(received) if message is permission)
        assert pending_index < permission_index

        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "x"
        updates = _updates(client, session_id, tool_call_id)
        assert [update["sessionUpdate"] for update in updates] == [
            "tool_call", "tool_call_update", "tool_call_update",
        ]
        assert [update["status"] for update in updates] == ["pending", "in_progress", "completed"]
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_request_permission_reject_fails_pending_call_without_running_action(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([act("write", path="secret.txt", content="x"),
                                               act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши secret.txt")
        permission = client.wait_method("session/request_permission")
        tool_call_id = permission["params"]["toolCall"]["toolCallId"]
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "reject_once"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not (Path(cfg.workspace.root) / "secret.txt").exists()
        updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in updates] == ["pending", "failed"]
        assert all(update.get("status") != "in_progress" for update in updates)
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_request_permission_cancel_outcome_fails_pending_call(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([act("write", path="cancelled.txt", content="x"),
                                               act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши cancelled.txt")
        permission = client.wait_method("session/request_permission")
        tool_call_id = permission["params"]["toolCall"]["toolCallId"]
        client.respond(permission["id"], {"outcome": {"outcome": "cancelled"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not (Path(cfg.workspace.root) / "cancelled.txt").exists()
        updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in updates] == ["pending", "failed"]
        assert client.server._waiters == {}
    finally:
        client.close()


def test_request_permission_timeout_fails_pending_call_and_leaves_no_waiter(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    ticks = itertools.count()
    client, cfg = _client(
        tmp_path,
        FakeModel([act("write", path="timeout.txt", content="x"), act("finish", summary="ok")]),
        clock=lambda: float(next(ticks) * 10),
        permission_timeout_s=5.0,
    )
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши timeout.txt")
        permission = client.wait_method("session/request_permission")
        tool_call_id = permission["params"]["toolCall"]["toolCallId"]
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not (Path(cfg.workspace.root) / "timeout.txt").exists()
        updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in updates] == ["pending", "failed"]
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
        # A late client response after timeout is ignored and leaves the server healthy.
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        ping_id = client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert "result" in client.wait_response(ping_id)
        assert client.server._waiters == {}
    finally:
        client.close()


def test_session_cancel_during_permission_fails_pending_call(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([act("write", path="never.txt", content="x"),
                                               act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши never.txt")
        permission = client.wait_method("session/request_permission")
        tool_call_id = permission["params"]["toolCall"]["toolCallId"]
        client.notify("session/cancel", {"sessionId": session_id})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "cancelled"
        assert not (Path(cfg.workspace.root) / "never.txt").exists()
        updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in updates] == ["pending", "failed"]
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_allow_always_skips_second_permission_and_keeps_action_ids(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([
        act("write", path="a.txt", content="one"),
        act("write", path="b.txt", content="two"),
        act("finish", summary="ok"),
    ]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши два файла")
        permission = client.wait_method("session/request_permission")
        assert permission["params"]["toolCall"]["toolCallId"] == "call-1-write"
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_always"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert (Path(cfg.workspace.root) / "a.txt").read_text(encoding="utf-8") == "one"
        assert (Path(cfg.workspace.root) / "b.txt").read_text(encoding="utf-8") == "two"
        assert len(_permission_messages(client)) == 1
        first = _updates(client, session_id, "call-1-write")
        second = _updates(client, session_id, "call-2-write")
        assert [update["status"] for update in first] == ["pending", "in_progress", "completed"]
        # The cached allow_always action keeps the ordinary no-prompt lifecycle.
        assert [update["status"] for update in second] == ["in_progress", "completed"]
        assert not any(update.get("status") == "pending" for update in second)
        session = client.server._session(session_id)
        assert session is not None and session.allow_always == {"write"}
        assert session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_human_only_owner_gate_still_asks_in_ultra_mode(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "release").mkdir()
    client, cfg = _client(
        tmp_path,
        FakeModel([act("write", path="release/a.txt", content="a"),
                   act("write", path="release/b.txt", content="b"),
                   act("finish", summary="ok")]),
        approval_mode="ultra",
        config_sections={"approvals": {"human_only": ["write:path=release/*"]}},
    )
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши релизы")
        permissions = []
        for _ in range(2):
            permission = client.wait_method("session/request_permission")
            permissions.append(permission)
            client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert [item["params"]["toolCall"]["toolCallId"] for item in permissions] == [
            "call-1-write", "call-2-write",
        ]
        assert len(_permission_messages(client)) == 2
        assert (Path(cfg.workspace.root) / "release" / "a.txt").read_text(encoding="utf-8") == "a"
        assert (Path(cfg.workspace.root) / "release" / "b.txt").read_text(encoding="utf-8") == "b"
        assert client.server._waiters == {}
    finally:
        client.close()


def test_permission_request_redacts_client_secret_in_title_and_reason(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    store = ClientSecretStore()
    store.add("HEADER_PERMISSION_TEST", FAKE_PERM_SECRET)
    path = f"note-{FAKE_PERM_SECRET}.txt"
    client, cfg = _client(
        tmp_path,
        FakeModel([act("write", path=path, content="x"), act("finish", summary="ok")]),
        secrets=store,
    )
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши файл")
        permission = client.wait_method("session/request_permission")
        assert permission["params"]["toolCall"]["status"] == "pending"
        assert FAKE_PERM_SECRET not in json.dumps(permission, ensure_ascii=False)
        assert "[секрет вырезан]" in permission["params"]["toolCall"]["title"]
        client.respond(permission["id"], {"outcome": {"outcome": "rejected"}})
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not (Path(cfg.workspace.root) / path).exists()
        assert FAKE_PERM_SECRET not in json.dumps(client.received, ensure_ascii=False)
        assert client.server._waiters == {}
    finally:
        client.close()


def test_refused_action_never_runs_but_gets_terminal_failed_call(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(
        tmp_path,
        FakeModel([act("write", path="denied.txt", content="x"), act("finish", summary="ok")]),
        allowed_tools=frozenset({"read", "finish"}),
    )
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши denied.txt")
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        assert not (Path(cfg.workspace.root) / "denied.txt").exists()
        assert not _permission_messages(client)
        updates = _updates(client, session_id, "call-1-write")
        assert [update["status"] for update in updates] == ["in_progress", "failed"]
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


class _ExplodingPort(ToolPort):
    """Hostile offline port: unexpected exception escapes the loop after the tool call started."""

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        raise RuntimeError("offline port exploded")

    def write(self, path: str, content: str) -> str:
        raise RuntimeError("offline port exploded")

    def search_files(self, pattern: str, path: str = ".") -> str:
        raise RuntimeError("offline port exploded")

    def browser_open(self, url: str) -> str:
        raise RuntimeError("offline port exploded")

    def browser_click(self, selector: str, label: str = "") -> str:
        raise RuntimeError("offline port exploded")

    def browser_type(self, selector: str, text: str) -> str:
        raise RuntimeError("offline port exploded")

    def browser_screenshot(self) -> str:
        raise RuntimeError("offline port exploded")

    def web_search(self, query: str, limit: int = 5) -> str:
        raise RuntimeError("offline port exploded")

    def web_fetch(self, url: str) -> str:
        raise RuntimeError("offline port exploded")

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        raise RuntimeError("offline port exploded")

    def wait_children(self, child_id: str | None = None) -> str:
        raise RuntimeError("offline port exploded")


def test_loop_exception_after_start_finalizes_open_call_before_prompt_result(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(
        tmp_path,
        FakeModel([act("read", path="a.txt")]),
        port_factory=lambda _children: _ExplodingPort(),
    )
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "прочитай a.txt")
        response = client.wait_response(request_id)
        assert "result" in response, response
        assert response["result"]["stopReason"] == "max_turn_requests"
        updates = _updates(client, session_id, "call-1-read")
        assert [update["status"] for update in updates] == ["in_progress", "failed"]
        failed_index = next(index for index, message in enumerate(client.received)
                            if message.get("method") == "session/update"
                            and message["params"]["update"].get("toolCallId") == "call-1-read"
                            and message["params"]["update"].get("status") == "failed")
        result_index = next(index for index, message in enumerate(client.received)
                            if message.get("id") == request_id and "result" in message)
        assert failed_index < result_index
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def _exploding_task(cfg, deps, task: str, session_id: str):
    action = Action("write", {"path": "crash.txt", "content": "x"})
    label = 'write "crash.txt"'
    deps.action_observer({"phase": "pending", "action": "write", "step": 1,
                          "label": label, "note": "", "toolCallId": "call-1-write"})
    if not deps.confirm_action(action, label, "режим careful"):
        raise RuntimeError("permission unexpectedly rejected")
    deps.action_observer({"phase": "start", "action": "write", "step": 1,
                          "label": label, "note": "", "toolCallId": "call-1-write"})
    raise RuntimeError("hostile task exception")


def test_exception_after_permission_allowed_closes_pending_and_started_call(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([]), run_task_fn=_exploding_task)
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "упади после разрешения")
        permission = client.wait_method("session/request_permission")
        tool_call_id = permission["params"]["toolCall"]["toolCallId"]
        assert tool_call_id == "call-1-write"
        pending_updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in pending_updates] == ["pending"]
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        response = client.wait_response(request_id)
        assert response.get("error", {}).get("code") == -32603
        updates = _updates(client, session_id, tool_call_id)
        assert [update["status"] for update in updates] == ["pending", "in_progress", "failed"]
        failed_index = next(index for index, message in enumerate(client.received)
                            if message.get("method") == "session/update"
                            and message["params"]["update"].get("status") == "failed")
        result_index = next(index for index, message in enumerate(client.received)
                            if message.get("id") == request_id and "error" in message)
        assert failed_index < result_index
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_session_cancel_stops_the_prompt(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("x", encoding="utf-8")
    release = threading.Event()
    calls = {"count": 0}
    lock = threading.Lock()

    def script(messages):
        with lock:
            calls["count"] += 1
            count = calls["count"]
        if count == 1:
            return act("read", path="a.txt")
        release.wait(5)
        return act("finish", summary="поздно")

    client, _ = _client(tmp_path, FakeModel(script))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "работай")
        client.wait_method("session/update")
        client.notify("session/cancel", {"sessionId": session_id})
        release.set()
        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "cancelled"
        session = client.server._session(session_id)
        assert session is not None and session.open_calls == {}
        assert client.server._waiters == {}
    finally:
        client.close()


def test_client_secrets_never_reach_disk_or_the_wire(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    store = ClientSecretStore()
    client, cfg = _client(tmp_path, FakeModel([act("finish", summary="ok")]), secrets=store)
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path, servers=[{
            "type": "http", "name": "remote-agent", "url": "https://mcp.example.invalid/mcp",
            "headers": {"Authorization": f"Bearer {FAKE_ACP_SECRET}"},
        }])
        assert "HEADER_REMOTE_AGENT_AUTHORIZATION" in store.names()
        assert FAKE_ACP_SECRET not in json.dumps(store.public_view())
        assert FAKE_ACP_SECRET not in repr(store)
        request_id = _prompt(client, session_id, "просто заверши")
        assert client.wait_response(request_id)["result"]["stopReason"] == "end_turn"

        files = [path for path in Path(cfg.session.dir).rglob("*") if path.is_file()]
        assert files, "ACP binding/session files expected"
        for path in files:
            assert FAKE_ACP_SECRET not in path.read_text(encoding="utf-8", errors="replace"), path
        assert FAKE_ACP_SECRET not in json.dumps(client.received, ensure_ascii=False)
        # The engine session itself (task text/step journal) is on disk, and it is clean too.
        for path in Path(cfg.workspace.root).rglob("*"):
            if path.is_file():
                assert FAKE_ACP_SECRET not in path.read_text(encoding="utf-8", errors="replace")
    finally:
        client.close()
