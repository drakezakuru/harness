"""S134-07/S134-25: ACP-сервер на stdio поверх движка; секреты клиента — только в памяти."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from queue import Empty, Queue

import pytest

from conftest import FakeModel, act, make_config, make_deps
from sqwidix.acp import AcpServer
from sqwidix.acp_secrets import ClientSecretStore
from sqwidix.loop import Deps

FAKE_ACP_SECRET = "-".join(["acp", "fixture", "7Q2mZ9", "not", "a", "real", "credential"])


class AcpClient:
    """Pseudo-terminal: два pipe-канала, сервер в потоке, клиент читает JSONL."""

    def __init__(self, cfg, deps: Deps, *, secrets: ClientSecretStore | None = None,
                 permission_timeout_s: float = 5.0) -> None:
        self.in_r, self.in_w = os.pipe()
        self.out_r, self.out_w = os.pipe()
        self.stdin = os.fdopen(self.in_r, "r", encoding="utf-8")
        self.stdout = os.fdopen(self.out_w, "w", encoding="utf-8")
        self.secrets = secrets if secrets is not None else ClientSecretStore()
        self.server = AcpServer(cfg, deps=deps, stdin=self.stdin, stdout=self.stdout, secrets=self.secrets,
                                permission_timeout_s=permission_timeout_s)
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
            **deps_kw) -> tuple[AcpClient, object]:
    cfg = make_config(tmp_path)
    deps, _ = make_deps(model, **deps_kw)
    return AcpClient(cfg, deps, secrets=secrets), cfg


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


def test_prompt_streams_agent_message_and_tool_calls(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    (tmp_path / "work" / "a.txt").write_text("данные", encoding="utf-8")
    client, cfg = _client(tmp_path, FakeModel([act("read", path="a.txt"), act("finish", summary="готово")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "прочитай a.txt")

        first = client.wait_method("session/update")
        assert first["params"]["sessionId"] == session_id
        # Collect the tool_call + tool_call_update pair.
        updates = [first]
        while not any(item["params"]["update"]["sessionUpdate"] == "tool_call_update" for item in updates):
            updates.append(client.wait_method("session/update"))
        assert any(item["params"]["update"]["sessionUpdate"] == "tool_call" for item in updates)
        tool_update = next(item["params"]["update"] for item in updates
                           if item["params"]["update"]["sessionUpdate"] == "tool_call_update")
        assert tool_update["status"] == "completed"

        response = client.wait_response(request_id)
        assert response["result"]["stopReason"] == "end_turn"
        chunks = [item["params"]["update"]["content"]["text"] for item in client.received
                  if item.get("method") == "session/update"
                  and item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"]
        assert "готово" in "".join(chunks)
        assert (Path(cfg.session.dir) / "acp" / f"{session_id}.json").is_file()
    finally:
        client.close()


def test_request_permission_allow_once_and_reject(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    client, cfg = _client(tmp_path, FakeModel([act("write", path="note.txt", content="x"),
                                               act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши note.txt")
        permission = client.wait_method("session/requestPermission")
        params = permission["params"]
        assert params["sessionId"] == session_id
        assert {option["optionId"] for option in params["options"]} >= {"allow_once", "reject_once"}
        assert "записи" in params["reason"] or "write" in params["toolCall"]["title"]
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "allow_once"}})
        assert client.wait_response(request_id)["result"]["stopReason"] == "end_turn"
        assert (Path(cfg.workspace.root) / "note.txt").read_text(encoding="utf-8") == "x"
    finally:
        client.close()

    (tmp_path / "work2").mkdir()
    client, cfg2 = _client(tmp_path, FakeModel([act("write", path="secret.txt", content="x"),
                                                act("finish", summary="ok")]))
    try:
        _initialize(client)
        session_id = _new_session(client, tmp_path)
        request_id = _prompt(client, session_id, "запиши secret.txt")
        permission = client.wait_method("session/requestPermission")
        client.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "reject_once"}})
        client.wait_response(request_id)
        assert not (Path(cfg2.workspace.root) / "secret.txt").exists()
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
