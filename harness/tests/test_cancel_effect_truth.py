"""Independent regressions for truthful cancel/abort effect semantics (r29).

Pins PROTOCOL.md §6.3 through the real `run_task`/`ToolPort`/journaled
`LocalPort` path and the actual `SidecarServer`:
- explicit `set_effect("none")` stays intentional and is never overwritten by
  inferred promotion;
- a real side effect followed by interrupt reports `applied`, an uncertain
  outcome reports `unknown`, and only a proven pre-publication cancel keeps
  `none` with the target file/locator unchanged;
- an interrupt during an uninterruptible tool boundary emits `stop.deferred`
  (`mode:"interrupt"`, `effect:"unknown"`), marks the token deferred, lets the
  tool finish, and reports terminal `effect:"applied"` with `aborted:false`;
- an actually interrupted step emits canonical `step.aborted` and never a
  completed `step` for the interrupted action; graceful stop semantics remain
  `aborted:false`, `effect:"none"`.
All models/tools are local fakes; every artifact stays under `tmp_path`.
"""

from __future__ import annotations

import io
import json
import os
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

_WRITE_ACTION = '{"action": "write", "params": {"path": "out.txt", "content": "new\\n"}}'
_READ_ACTION = '{"action": "read", "params": {"path": "app.txt"}}'


class _ReplyModel:
    """Local deterministic model returning scripted action texts; optional complete hook."""

    def __init__(
        self,
        text: str | list[str],
        on_complete: Callable[[int, list[dict[str, str]]], None] | None = None,
    ) -> None:
        self._script = list(text) if isinstance(text, list) else [text]
        self._on_complete = on_complete
        self.calls = 0

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        text = self._script[min(self.calls - 1, len(self._script) - 1)]
        if self._on_complete is not None:
            self._on_complete(self.calls, messages)
        return ModelReply(text=text, input_tokens=5, output_tokens=5, usage_known=True)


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
        self.reads: list[str] = []

    def _unused(self, *_args: Any, **_kwargs: Any) -> str:
        raise ToolError("unused action in cancel effect test")

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        self.reads.append(path)
        return "file-content\n"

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


def _jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _session_rows(cfg: Config, session_id: str) -> list[dict[str, Any]]:
    return _jsonl(Path(cfg.session.dir) / session_id / "session.jsonl")


def _write_journal_rows(cfg: Config, session_id: str) -> list[dict[str, Any]]:
    return _jsonl(Path(cfg.session.dir) / session_id / "writes.jsonl")


def _checkpoint(cfg: Config, session_id: str) -> dict[str, Any]:
    return json.loads(
        (Path(cfg.session.dir) / session_id / "checkpoint.json").read_text(encoding="utf-8")
    )


def _aborted_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("kind") == "step_aborted"]


def _assert_step_aborted_row(rows: list[dict[str, Any]], *, action: str, effect: str) -> None:
    aborted_rows = _aborted_rows(rows)
    assert len(aborted_rows) == 1
    row = aborted_rows[0]
    assert row.get("agent") == "root"
    assert row.get("step") == 1
    assert row.get("action") == action
    assert row.get("effect") == effect
    assert row.get("reason") == "interrupt"


def _action_events() -> list[dict[str, Any]]:
    return []


def _aborted_action_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("phase") == "aborted"]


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


def _stop_command(server: SidecarServer, *, cmd_id: str, mode: str, reason: str) -> None:
    server.handle_command(json.dumps({
        "v": 1,
        "id": cmd_id,
        "cmd": "stop",
        "mode": mode,
        "reason": reason,
    }))


def test_cancel_token_effect_promotion_is_monotonic_and_explicit_none_wins() -> None:
    token = CancelToken()
    token.set_effect("applied", promote=True)
    assert token.effect == "applied"
    token.set_effect("none", promote=True)
    assert token.effect == "applied"
    token.set_effect("unknown", promote=True)
    assert token.effect == "unknown"
    token.set_effect("applied", promote=True)
    assert token.effect == "unknown"
    token.set_effect("none", promote=True)
    assert token.effect == "unknown"

    token.set_effect("none")
    assert token.effect == "none"
    token.set_effect("applied", promote=True)
    token.set_effect("unknown", promote=True)
    assert token.effect == "none"


def test_cancel_token_boundary_lifecycle_clears_uninterruptible_state() -> None:
    token = CancelToken()
    assert token.active_boundary() is None
    assert token.has_uninterruptible_boundary() is False

    boundary_id = token.begin_boundary("write", 1, interruptible=False)
    active = token.active_boundary()
    assert active is not None
    assert active.tool == "write"
    assert active.step == 1
    assert active.interruptible is False
    assert token.has_uninterruptible_boundary() is True

    token.set_boundary_interruptible(boundary_id, True)
    assert token.has_uninterruptible_boundary() is False

    token.end_boundary(boundary_id)
    assert token.active_boundary() is None
    assert token.has_uninterruptible_boundary() is False


def test_intentional_interrupt_explicit_none_effect_is_preserved(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "explicit-none")
    ws = Path(cfg.workspace.root)
    cancel = CancelToken()

    def _on_complete(_call: int, _messages: list[dict[str, str]]) -> None:
        cancel.request("interrupt", reason="interrupt")
        cancel.set_effect("none")

    model = _ReplyModel(_READ_ACTION, on_complete=_on_complete)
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
    assert rep.aborted_step == 1
    assert list(ws.iterdir()) == []


def test_real_journaled_write_pre_publication_interrupt_keeps_none_and_target_unchanged(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path, "journal-pre")
    ws = Path(cfg.workspace.root)
    session_id = "s-journal-pre"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    fired = {"before_write": False}
    action_events = _action_events()

    def _checkpoint_observer(_step: int, reason: str) -> None:
        if reason == "before_write" and not fired["before_write"]:
            fired["before_write"] = True
            cancel.request("interrupt", reason="interrupt")

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            checkpoint_observer=_checkpoint_observer,
            action_observer=action_events.append,
        ),
        "pre-publication interrupt",
        session_id,
    )

    assert fired["before_write"] is True
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "none"
    assert rep.aborted_step == 1
    assert target.read_text(encoding="utf-8") == "old\n"
    assert (target.stat().st_mode & 0o777) == 0o600

    journal = _write_journal_rows(cfg, session_id)
    assert [row["phase"] for row in journal] == ["before"]
    assert journal[0]["rel_path"] == "out.txt"
    assert journal[0]["step"] == 1

    rows = _session_rows(cfg, session_id)
    _assert_step_aborted_row(rows, action="write", effect="none")
    assert not any(row.get("kind") == "step" and row.get("action") == "write" for row in rows)

    aborted_events = _aborted_action_events(action_events)
    assert len(aborted_events) == 1
    assert aborted_events[0]["action"] == "write"
    assert aborted_events[0]["effect"] == "none"
    assert aborted_events[0]["reason"] == "interrupt"

    checkpoint = _checkpoint(cfg, session_id)
    assert checkpoint["aborted"] is True
    assert checkpoint["abort_effect"] == "none"
    assert checkpoint["step"] == 1
    assert checkpoint["stop_reason"] == "stopped"


def test_real_journaled_write_post_publication_interrupt_reports_applied(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "journal-post")
    ws = Path(cfg.workspace.root)
    session_id = "s-journal-post"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    action_events = _action_events()

    def _write_observer(rel: str) -> None:
        assert rel == "out.txt"
        cancel.request("interrupt", reason="interrupt")

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            write_observer=_write_observer,
            action_observer=action_events.append,
        ),
        "post-publication interrupt",
        session_id,
    )

    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "applied"
    assert rep.aborted_step == 1
    assert target.read_text(encoding="utf-8") == "new\n"
    assert (target.stat().st_mode & 0o777) == 0o600

    journal = _write_journal_rows(cfg, session_id)
    assert [row["phase"] for row in journal] == ["before", "after"]
    assert {row["rel_path"] for row in journal} == {"out.txt"}
    assert {row["step"] for row in journal} == {1}

    rows = _session_rows(cfg, session_id)
    _assert_step_aborted_row(rows, action="write", effect="applied")
    assert not any(row.get("kind") == "step" and row.get("action") == "write" for row in rows)

    aborted_events = _aborted_action_events(action_events)
    assert len(aborted_events) == 1
    assert aborted_events[0]["action"] == "write"
    assert aborted_events[0]["effect"] == "applied"
    assert aborted_events[0]["reason"] == "interrupt"

    checkpoint = _checkpoint(cfg, session_id)
    assert checkpoint["aborted"] is True
    assert checkpoint["abort_effect"] == "applied"
    assert checkpoint["step"] == 1
    assert checkpoint["stop_reason"] == "stopped"


def test_real_side_effect_then_interrupt_reports_applied(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "side-effect")
    ws = Path(cfg.workspace.root)
    session_id = "s-side-effect"
    cancel = CancelToken()
    action_events = _action_events()

    def _after_write(_target: Path, _content: str) -> None:
        cancel.request("interrupt", reason="interrupt")

    port = _FakeToolPort(ws, after_write=_after_write)
    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            port_factory=lambda _children: port,
            action_observer=action_events.append,
        ),
        "side effect then interrupt",
        session_id,
    )

    target = ws / "out.txt"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "new\n"
    assert port.writes == [("out.txt", "new\n")]
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "applied"
    assert rep.aborted_step == 1

    _assert_step_aborted_row(_session_rows(cfg, session_id), action="write", effect="applied")
    aborted_events = _aborted_action_events(action_events)
    assert len(aborted_events) == 1
    assert aborted_events[0]["effect"] == "applied"
    assert aborted_events[0]["reason"] == "interrupt"


def test_interrupted_tool_with_uncertain_outcome_reports_unknown(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "uncertain")
    ws = Path(cfg.workspace.root)
    session_id = "s-uncertain"
    cancel = CancelToken()
    action_events = _action_events()

    def _after_write(_target: Path, _content: str) -> None:
        cancel.request("interrupt", reason="interrupt")

    port = _FakeToolPort(ws, after_write=_after_write, fail_after_write="simulated partial write failure")
    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            port_factory=lambda _children: port,
            action_observer=action_events.append,
        ),
        "uncertain side effect",
        session_id,
    )

    target = ws / "out.txt"
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == "new\n"
    assert port.writes == [("out.txt", "new\n")]
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "unknown"
    assert rep.aborted_step == 1

    _assert_step_aborted_row(_session_rows(cfg, session_id), action="write", effect="unknown")
    aborted_events = _aborted_action_events(action_events)
    assert len(aborted_events) == 1
    assert aborted_events[0]["effect"] == "unknown"
    assert aborted_events[0]["reason"] == "interrupt"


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
        active = token.active_boundary()
        assert active is not None
        assert active.tool == "write"
        assert active.interruptible is False
        assert token.has_uninterruptible_boundary() is True
        assert token.is_deferred is False

        _stop_command(server, cmd_id="cmd-stop-deferred", mode="interrupt", reason="interrupt")

        deferred = events.get("stop.deferred", [])
        assert len(deferred) == 1
        deferred_event = deferred[0]
        assert deferred_event["mode"] == "interrupt"
        assert deferred_event["request_id"] == "cmd-stop-deferred"
        assert deferred_event["tool"] == "write"
        assert deferred_event["effect"] == "unknown"
        assert events.get("stopping", []) == []
        assert token.is_deferred is True
        assert token.deferred_reason == "uninterruptible_boundary"
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()

    assert token.has_uninterruptible_boundary() is False
    assert token.active_boundary() is None
    assert server._in_uninterruptible is False

    frames = _frames(out)
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["reason"] == "interrupt"
    assert stop_event["partial"] is True
    assert stop_event["aborted"] is False
    assert stop_event["effect"] == "applied"
    assert "aborted_step" not in stop_event
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert (ws / "out.txt").is_file()
    assert (ws / "out.txt").read_text(encoding="utf-8") == "new\n"
    assert server.state == "stopped"


def test_sidecar_interrupted_tool_emits_canonical_step_aborted(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "step-aborted")
    ws = Path(cfg.workspace.root)
    holder: dict[str, SidecarServer] = {}

    def _interrupt_from_tool() -> None:
        holder["srv"].cancel.request("interrupt", reason="interrupt")  # type: ignore[union-attr]

    port = _FakeToolPort(ws, after_write=lambda _target, _content: _interrupt_from_tool())
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            port_factory=lambda _children: port,
        ),
    )
    holder["srv"] = server
    _start_cycle(server, ws=ws, cycle="c-effect-aborted", session="s-effect-aborted", permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()
    assert token.is_deferred is False
    assert token.has_uninterruptible_boundary() is False

    frames = _frames(out)
    aborted = [frame for frame in frames if frame.get("event") == "step.aborted"]
    assert len(aborted) == 1
    aborted_event = aborted[0]
    assert aborted_event["step"] == 1
    assert aborted_event["action"] == "write"
    assert aborted_event["effect"] == "applied"
    assert aborted_event["reason"] == "interrupt"

    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["reason"] == "interrupt"
    assert stop_event["partial"] is True
    assert stop_event["aborted"] is True
    assert stop_event["effect"] == "applied"
    assert stop_event["aborted_step"] == 1

    assert not any(
        frame.get("event") == "step"
        and frame.get("action") == "write"
        and frame.get("phase") == "completed"
        for frame in frames
    )
    assert (ws / "out.txt").is_file()
    assert (ws / "out.txt").read_text(encoding="utf-8") == "new\n"
    assert server.state == "stopped"


def test_sidecar_interrupt_after_tool_boundary_at_permission_safe_point(tmp_path: Path) -> None:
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
            model=_ReplyModel([_READ_ACTION, _WRITE_ACTION]),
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
    assert port.reads == ["app.txt"]
    assert token.is_deferred is False

    _stop_command(server, cmd_id="cmd-stop-safe", mode="interrupt", reason="interrupt")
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
    assert stop_event["aborted_step"] == 2
    assert port.writes == []
    assert not (ws / "out.txt").exists()
    assert server.state == "stopped"
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert not any(
        frame.get("event") == "step"
        and frame.get("action") == "write"
        and frame.get("phase") == "completed"
        for frame in frames
    )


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

    _stop_command(server, cmd_id="cmd-stop-graceful", mode="graceful", reason="user")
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
    assert "aborted_step" not in stop_event
    assert port.writes == []
    assert not (ws / "out.txt").exists()
    assert server.state == "stopped"


def test_sidecar_graceful_stop_lets_running_tool_finish_with_none_effect(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "graceful-running")
    ws = Path(cfg.workspace.root)
    entered = threading.Event()
    release = threading.Event()

    def _block_before_write(_target: Path, _content: str) -> None:
        entered.set()
        release.wait(timeout=10)

    port = _FakeToolPort(ws, before_write=_block_before_write)
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_WRITE_ACTION),
            approval_mode="ultra",
            port_factory=lambda _children: port,
        ),
    )
    events = _capture_events(server)
    _start_cycle(server, ws=ws, cycle="c-effect-graceful-run", session="s-effect-graceful-run", permission="full")
    token = server.cancel
    assert token is not None
    try:
        assert entered.wait(timeout=10)
        _stop_command(server, cmd_id="cmd-stop-graceful-run", mode="graceful", reason="user")
        stopping = events.get("stopping", [])
        assert any(
            item.get("request_id") == "cmd-stop-graceful-run" and item.get("mode") == "graceful"
            for item in stopping
        )
        assert events.get("stop.deferred", []) == []
        assert token.is_deferred is False
        assert token.is_interrupt is False
        assert token.has_uninterruptible_boundary() is True
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()
    assert token.has_uninterruptible_boundary() is False
    assert token.active_boundary() is None

    frames = _frames(out)
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1
    stop_event = stopped[0]
    assert stop_event["reason"] == "user"
    assert stop_event["partial"] is True
    assert stop_event["aborted"] is False
    assert stop_event["effect"] == "none"
    assert "aborted_step" not in stop_event
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert any(
        frame.get("event") == "step"
        and frame.get("action") == "step_done"
        and frame.get("phase") == "completed"
        for frame in frames
    )
    assert port.writes == [("out.txt", "new\n")]
    assert (ws / "out.txt").read_text(encoding="utf-8") == "new\n"
    assert server.state == "stopped"
