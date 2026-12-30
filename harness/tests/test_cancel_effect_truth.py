"""Independent regressions for truthful cancel/abort effect semantics (r29).

Covers honest effect reporting (`none` only before a side effect, `applied`/
`unknown` after a real write) and `stop.deferred` when an interrupt arrives
while a synchronous tool boundary cannot be interrupted. All models/tools are
local fakes; every artifact stays under `tmp_path` and no provider is used.
"""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.cycle_protocol import validate_event
from sqwidix.limits import Limits
from sqwidix.loop import Deps, run_task
from sqwidix.model import ModelReply
from sqwidix.port import ToolError, ToolPort
from sqwidix.sidecar import SidecarServer
from sqwidix.stop import CancelToken

_WRITE_ACTION = '{"action": "write", "params": {"path": "out.txt", "content": "side effect\\n"}}'


class _ReplyModel:
    """Local deterministic model returning one action text; optional hook on complete."""

    def __init__(self, text: str, on_complete: Callable[[list[dict[str, str]]], None] | None = None) -> None:
        self._text = text
        self._on_complete = on_complete
        self.calls = 0

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        if self._on_complete is not None:
            self._on_complete(messages)
        return ModelReply(text=self._text, input_tokens=5, output_tokens=5, usage_known=True)


class _FakeToolPort(ToolPort):
    """Local fake tool port whose `write` writes a tmp_path file and allows hooks."""

    def __init__(
        self,
        workspace: Path,
        *,
        before_write: Callable[[Path, str], None] | None = None,
        after_write: Callable[[Path, str], None] | None = None,
        fail_after_write: str | None = None,
    ) -> None:
        self.workspace = workspace
        self.before_write = before_write
        self.after_write = after_write
        self.fail_after_write = fail_after_write
        self.writes: list[tuple[str, str]] = []

    def _unused(self, *_args: Any, **_kwargs: Any) -> str:
        raise ToolError("unused action in cancel effect test")

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        return self._unused(path)

    def write(self, path: str, content: str) -> str:
        target = self.workspace / path
        if self.before_write is not None:
            self.before_write(target, content)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self.writes.append((path, content))
        if self.after_write is not None:
            self.after_write(target, content)
        if self.fail_after_write is not None:
            raise ToolError(self.fail_after_write)
        return f"wrote {path}"

    def search_files(self, pattern: str, path: str = ".") -> str:
        return self._unused(pattern, path)

    def browser_open(self, url: str) -> str:
        return self._unused(url)

    def browser_click(self, selector: str, label: str = "") -> str:
        return self._unused(selector, label)

    def browser_type(self, selector: str, text: str) -> str:
        return self._unused(selector, text)

    def browser_screenshot(self) -> str:
        return self._unused()

    def web_search(self, query: str, limit: int = 5) -> str:
        return self._unused(query, limit)

    def web_fetch(self, url: str) -> str:
        return self._unused(url)

    def spawn(self, role: str, goal: str, **kwargs: Any) -> str:
        return self._unused(role, goal, **kwargs)

    def wait_children(self, child_id: str | None = None) -> str:
        return self._unused(child_id)


def _config(tmp_path: Path, name: str) -> Config:
    ws = tmp_path / f"ws-{name}"
    ws.mkdir(parents=True, exist_ok=True)
    return Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(tmp_path / f"sess-{name}")),
        limits=Limits(steps=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )


def _frames(out: io.StringIO) -> list[dict[str, Any]]:
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    for frame in frames:
        if "event" in frame:
            validate_event(frame)
    return frames


def _start_cycle(server: SidecarServer, *, ws: Path, cycle: str, session: str, permission: str) -> None:
    server.handle_command(json.dumps({
        "v": 1,
        "id": f"cmd-start-{session}",
        "cmd": "start",
        "cycle": cycle,
        "session": session,
        "goal": "cancel effect truth fixture",
        "role": "lead",
        "permission": permission,
        "workspace": str(ws),
        "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied",
        "usage_tracked": True,
    }))


def _capture_events(
    server: SidecarServer,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    captured: dict[str, list[dict[str, Any]]] = {}
    original = server._emit_event

    def spy(event_name: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
        emitted = original(event_name, payload, **kwargs)
        captured.setdefault(event_name, []).append(dict(payload))
        if on_event is not None:
            on_event(event_name, payload)
        return emitted

    server._emit_event = spy  # type: ignore[method-assign]
    return captured


def test_intentional_interrupt_explicit_none_effect_is_preserved(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "explicit-none")
    ws = Path(cfg.workspace.root)
    cancel = CancelToken()

    def _on_complete(_messages: list[dict[str, str]]) -> None:
        cancel.request("interrupt", reason="interrupt")
        cancel.set_effect("none")

    model = _ReplyModel('{"action": "read", "params": {"path": "."}}', on_complete=_on_complete)
    rep = run_task(
        cfg,
        Deps(model=model, approval_mode="careful", cancel=cancel),
        "interrupt test",
        "s-explicit-none",
    )

    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "none"
    assert list(ws.iterdir()) == []


def test_real_side_effect_then_interrupt_reports_honest_effect(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "side-effect")
    ws = Path(cfg.workspace.root)
    cancel = CancelToken()

    def _after_write(_target: Path, _content: str) -> None:
        cancel.request("interrupt", reason="interrupt")

    port = _FakeToolPort(ws, after_write=_after_write)
    model = _ReplyModel(_WRITE_ACTION)
    rep = run_task(
        cfg,
        Deps(
            model=model,
            approval_mode="ultra",
            cancel=cancel,
            port_factory=lambda _children: port,
        ),
        "side effect then interrupt",
        "s-side-effect",
    )

    target = ws / "out.txt"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "side effect\n"
    assert port.writes == [("out.txt", "side effect\n")]
    assert model.calls == 1
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.abort_effect in {"applied", "unknown"}
    assert rep.abort_effect != "none"
    if rep.abort_effect == "applied":
        assert target.is_file()
    if rep.aborted:
        assert rep.aborted_step in (None, 1)
    else:
        assert rep.aborted_step is None


def test_interrupted_tool_with_uncertain_outcome_is_not_reported_as_none(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "uncertain")
    ws = Path(cfg.workspace.root)
    cancel = CancelToken()

    def _after_write(_target: Path, _content: str) -> None:
        cancel.request("interrupt", reason="interrupt")

    port = _FakeToolPort(ws, after_write=_after_write, fail_after_write="simulated partial write failure")
    model = _ReplyModel(_WRITE_ACTION)
    rep = run_task(
        cfg,
        Deps(
            model=model,
            approval_mode="ultra",
            cancel=cancel,
            port_factory=lambda _children: port,
        ),
        "uncertain side effect",
        "s-uncertain",
    )

    target = ws / "out.txt"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "side effect\n"
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.abort_effect in {"applied", "unknown"}
    assert rep.abort_effect != "none"
    if rep.aborted:
        assert rep.aborted_step in (None, 1)
    else:
        assert rep.aborted_step is None


def test_sidecar_interrupt_during_uninterruptible_tool_defers_stop(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "deferred")
    ws = Path(cfg.workspace.root)
    entered = threading.Event()
    release = threading.Event()

    def _block_before_write(_target: Path, _content: str) -> None:
        entered.set()
        release.wait(timeout=10)

    port = _FakeToolPort(ws, before_write=_block_before_write)
    out = io.StringIO()
    err = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            port_factory=lambda _children: port,
        ),
    )
    events = _capture_events(server)
    _start_cycle(server, ws=ws, cycle="c-effect-deferred", session="s-effect-deferred", permission="full")
    token = server.cancel
    assert token is not None

    try:
        assert entered.wait(timeout=10)
        assert server._worker is not None and server._worker.is_alive()
        server.handle_command(json.dumps({
            "v": 1,
            "id": "cmd-stop-deferred",
            "cmd": "stop",
            "mode": "interrupt",
            "reason": "interrupt",
        }))

        deferred = events.get("stop.deferred", [])
        assert len(deferred) == 1
        deferred_event = deferred[0]
        assert deferred_event["mode"] == "interrupt"
        assert deferred_event["request_id"] == "cmd-stop-deferred"
        assert deferred_event["effect"] == "unknown"
        assert isinstance(deferred_event.get("tool"), str) and deferred_event["tool"]
        assert token.is_deferred is True
        assert token.deferred_reason
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()

    frames = _frames(out)
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["partial"] is True
    assert stop_event["effect"] in {"applied", "unknown"}
    assert stop_event["effect"] != "none"
    assert (ws / "out.txt").is_file()
    assert (ws / "out.txt").read_text(encoding="utf-8") == "side effect\n"
    if stop_event.get("aborted"):
        assert stop_event.get("aborted_step") in (None, 1)
    for frame in frames:
        if frame.get("event") == "step.aborted":
            assert frame.get("effect") in {"applied", "unknown"}
            assert frame.get("action")
            assert frame.get("reason")
    assert server.state == "stopped"


def test_sidecar_interrupt_at_interruptible_safe_point_stops_with_truthful_none(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "safe-point")
    ws = Path(cfg.workspace.root)
    permission_asked = threading.Event()
    port = _FakeToolPort(ws)
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="careful",
            port_factory=lambda _children: port,
        ),
    )
    events = _capture_events(
        server,
        on_event=lambda name, _payload: permission_asked.set() if name == "permission.request" else None,
    )
    _start_cycle(server, ws=ws, cycle="c-effect-safe", session="s-effect-safe", permission="ask")
    token = server.cancel
    assert token is not None
    assert permission_asked.wait(timeout=10)

    server.handle_command(json.dumps({
        "v": 1,
        "id": "cmd-stop-safe",
        "cmd": "stop",
        "mode": "interrupt",
        "reason": "interrupt",
    }))
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    stopping = events.get("stopping", [])
    assert any(
        item.get("request_id") == "cmd-stop-safe" and item.get("mode") == "interrupt"
        for item in stopping
    )
    assert events.get("stop.deferred", []) == []
    assert token.is_deferred is False

    frames = _frames(out)
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["reason"] == "interrupt"
    assert stop_event["partial"] is True
    assert stop_event["aborted"] is True
    assert stop_event["effect"] == "none"
    assert not (ws / "out.txt").exists()
    assert server.state == "stopped"


def test_sidecar_graceful_stop_semantics_unchanged(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "graceful")
    ws = Path(cfg.workspace.root)
    permission_asked = threading.Event()
    port = _FakeToolPort(ws)
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="careful",
            port_factory=lambda _children: port,
        ),
    )
    events = _capture_events(
        server,
        on_event=lambda name, _payload: permission_asked.set() if name == "permission.request" else None,
    )
    _start_cycle(server, ws=ws, cycle="c-effect-graceful", session="s-effect-graceful", permission="ask")
    token = server.cancel
    assert token is not None
    assert permission_asked.wait(timeout=10)

    server.handle_command(json.dumps({
        "v": 1,
        "id": "cmd-stop-graceful",
        "cmd": "stop",
        "mode": "graceful",
        "reason": "user",
    }))
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    stopping = events.get("stopping", [])
    assert any(
        item.get("request_id") == "cmd-stop-graceful" and item.get("mode") == "graceful"
        for item in stopping
    )
    assert events.get("stop.deferred", []) == []
    assert token.is_deferred is False
    assert token.is_interrupt is False

    frames = _frames(out)
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["reason"] == "user"
    assert stop_event["partial"] is True
    assert stop_event["aborted"] is False
    assert stop_event["effect"] == "none"
    assert not (ws / "out.txt").exists()
    assert server.state == "stopped"
