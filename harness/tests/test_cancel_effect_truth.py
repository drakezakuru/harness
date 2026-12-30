"""Independent regressions for truthful cancel/abort effect semantics (r29/r29b).

Pins PROTOCOL.md §6.3 and the r29b truth table through actual public runner
paths — `run_task` and the `SidecarServer` worker — using the real `LocalPort`
and the real journaled write path (`WriteJournal` in the advanced cycle profile
and default `run_task` journal), plus local fakes/tmp_path only:
- sidecar real journaled pre-publication cancel (interrupt injected at the
  loop's actual `checkpoint` `before_write` event) aborts at the safe point:
  `stopping` (never `stop.deferred`), canonical `step.aborted {step:1,
  action:"write", effect:"none", reason:"interrupt"}`, no completed step for
  the aborted write, target content/mode unchanged, `writes.jsonl` only the
  pre-publication intent, stopped `reason:"interrupt" partial:true aborted:true
  effect:"none" aborted_step:1`, boundary cleaned;
- sidecar real journaled genuine publication commit under a deferred interrupt
  (interrupt injected after the `before_write` safe check while the write
  transaction publication is active): exactly one `stop.deferred` with tool
  `"write"` and effect `unknown|applied` (never `none`), no `step.aborted`, the
  committed write completes as a legitimate `step_done`, stopped `reason:
  "interrupt" partial:true aborted:false effect:"applied"` with no
  `aborted_step`, target new content/mode preserved, journal before+after,
  boundary cleaned;
- direct `run_task` real journaled write pre-publication (`step_aborted none`,
  target unchanged) and post-publication (`step_aborted applied`, target new);
  manual `set_effect("none")` is preserved only for true pre-publication abort
  without mutation, and does not override later observed committed mutation;
- sidecar blocked fake read interrupt (interruptible boundary) aborts with
  canonical `step.aborted action:"read" effect:"none"` and no completed read;
- sidecar permission-wait interrupt (read then write script, permission ask)
  emits canonical `step.aborted {step:2, action:"write", effect:"none"}` and no
  completed refusal/`step_done` for the write, stopped `aborted:true
  effect:"none" aborted_step:2`, no writes/target;
- deferred noninterruptible tool (`mcp_call`, real sidecar MCP wiring with a
  local fake executor) emits `stop.deferred`, no `step.aborted`, finishes the
  operation, terminal `stopped aborted:false effect:"unknown"` because MCP has
  no local commit proof; legacy manual `_in_uninterruptible` behavior stays
  covered by `test_stop_interrupt.py`;
- unproven `mcp_call` success under interrupt is `unknown` (never fabricated
  `applied`); `plan_write`/`plan_split`/`plan_run` run inside real `CancelToken`
  boundaries (r29d `_plan_dispatch`): a sidecar stop(interrupt) during the
  active boundary emits `stop.deferred` with the plan tool name and effect
  `unknown` (never `none`), the committed handler completes, and the terminal
  report is `stopped partial:true aborted:false` with truthful effect
  (`plan_write` applied only with the real `plan/plan-1.md` artifact;
  `plan_split` applied only with real zone artifacts `zones.json`/`PLAN.md`/
  `BRIEF.md`; `plan_run` success stays `unknown` because the merge proof is not
  local). Direct interrupt inside a plan gate/handler finishes the completed
  step and stops `aborted:false` with truthful effect, never false
  `finish partial:false` success and never `aborted:true` plus a completed
  row; pre-handler interrupt aborts `step.aborted none` with no artifact.
  Candid writer limitation pinned here: the plan-phase `finish` action that
  saves the plan artifact and waits at the plan gate is not wrapped in a
  boundary, so a sidecar stop(interrupt) during that gate emits `stopping`
  rather than `stop.deferred` (effect truth/reporting still holds);
- graceful stop semantics unchanged (`aborted:false`, `effect:"none"`, running
  tool finishes, no `stop.deferred`/`step.aborted`).
All sidecar frames are canonical-validated via `cycle_protocol.validate_event`;
every artifact stays under `tmp_path`; no provider/network/real HOME is used.
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import sqwidix.loop as loop_module
from sqwidix.config import (
    ArtifactsConfig,
    Config,
    CycleConfig,
    ModelConfig,
    SessionConfig,
    WorkspaceConfig,
    parse,
)
from sqwidix.cycle_protocol import validate_event
from sqwidix.limits import Limits
from sqwidix.loop import Deps, run_task
from sqwidix.mcp import McpServerConfig
from sqwidix.model import ModelReply
from sqwidix.port import ToolError, ToolPort
from sqwidix.sidecar import SidecarServer
from sqwidix.stop import CancelToken
from sqwidix.write_journal import WriteJournal

_WRITE_ACTION = '{"action": "write", "params": {"path": "out.txt", "content": "new\\n"}}'
_READ_ACTION = '{"action": "read", "params": {"path": "app.txt"}}'
_MCP_ACTION = '{"action": "mcp_call", "params": {"server": "srv", "tool": "ping"}}'
_PLAN_ACTION = (
    '{"action": "plan_write", "params": {"plan": "# Plan\\nStep one", "summary": "s", '
    '"files_planned": ["out.txt"], "risks": [], "checks": []}}'
)
_WORK_PLAN = """## Задача
- [ ] **S100-01** · core · risk low · license MIT · source test
      files: a.py
- [ ] **S100-02** · core · risk low · license MIT · source test
      files: b.py
"""
_PLAN_SPLIT_ACTION = json.dumps({"action": "plan_split", "params": {"plan": _WORK_PLAN}})
_PLAN_RUN_ACTION = json.dumps({"action": "plan_run", "params": {"run_id": "zr-test-01"}})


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
    """Local fake tool port with deterministic hooks and tmp_path-only writes."""

    def __init__(
        self,
        workspace: Path,
        *,
        before_write: Callable[[Path, str], None] | None = None,
        after_write: Callable[[Path, str], None] | None = None,
        fail_after_write: str | None = None,
        on_read: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace = workspace
        self.before_write = before_write
        self.after_write = after_write
        self.fail_after_write = fail_after_write
        self.on_read = on_read
        self.writes: list[tuple[str, str]] = []
        self.reads: list[str] = []

    def _unused(self, *_args: Any, **_kwargs: Any) -> str:
        raise ToolError("unused action in cancel effect test")

    def read(self, path: str, offset: int = 0, limit: int | None = None, *,
             start_line: int | None = None, end_line: int | None = None) -> str:
        self.reads.append(path)
        if self.on_read is not None:
            self.on_read(path)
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

    def spawn(self, role: str, goal: str, *, limits: dict[str, int | float] | None = None,
              model: str | None = None, worktree: bool = False,
              background: bool = False, task_id: str | None = None,
              target: str = "local", isolation: str = "shared",
              brief: dict[str, Any] | None = None, isolation_note: str | None = None,
              parent_conversation_id: str | None = None) -> str:
        return self._unused(role, goal, limits, model, worktree, background, task_id, target,
                            isolation, brief, isolation_note, parent_conversation_id)

    def wait_children(self, child_id: str | None = None) -> str:
        return self._unused(child_id)


def _config(tmp_path: Path, name: str, *, profile: str = "simple") -> Config:
    ws = tmp_path / f"ws-{name}"
    ws.mkdir(parents=True, exist_ok=True)
    return Config(
        cycle=CycleConfig(profile=profile),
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


def _cycle_writes_rows(cfg: Config, cycle_id: str) -> list[dict[str, Any]]:
    return _jsonl(Path(cfg.workspace.root) / ".harness" / "cycles" / cycle_id / "writes.jsonl")


def _checkpoint(cfg: Config, session_id: str) -> dict[str, Any]:
    return json.loads(
        (Path(cfg.session.dir) / session_id / "checkpoint.json").read_text(encoding="utf-8")
    )


def _frames(out: io.StringIO) -> list[dict[str, Any]]:
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    for frame in frames:
        if "event" in frame:
            validate_event(frame)
    return frames


def _event_frames(out: io.StringIO, name: str | None = None) -> list[dict[str, Any]]:
    frames = _frames(out)
    events = [frame for frame in frames if "event" in frame]
    return [frame for frame in events if name is None or frame.get("event") == name]


def _start_cycle(
    server: SidecarServer,
    *,
    ws: Path,
    cycle: str,
    session: str,
    permission: str = "full",
) -> None:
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


def _stop_command(server: SidecarServer, *, cmd_id: str, mode: str, reason: str) -> None:
    server.handle_command(json.dumps({
        "v": 1,
        "id": cmd_id,
        "cmd": "stop",
        "mode": mode,
        "reason": reason,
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


def _assert_step_aborted_frame(
    frames: list[dict[str, Any]],
    *,
    step: int,
    action: str,
    effect: str,
    reason: str = "interrupt",
) -> dict[str, Any]:
    aborted = [frame for frame in frames if frame.get("event") == "step.aborted"]
    assert len(aborted) == 1, f"expected exactly one canonical step.aborted, got {aborted}"
    event = aborted[0]
    assert event["step"] == step
    assert event["action"] == action
    assert event["effect"] == effect
    assert event["reason"] == reason
    return event


def _assert_stopped_frame(
    frames: list[dict[str, Any]],
    *,
    reason: str,
    partial: bool,
    aborted: bool,
    effect: str,
    aborted_step: int | None,
) -> dict[str, Any]:
    stopped = [frame for frame in frames if frame.get("event") == "stopped"]
    assert len(stopped) == 1, f"expected exactly one stopped event, got {stopped}"
    event = stopped[0]
    assert event["reason"] == reason
    assert event["partial"] is partial
    assert event["aborted"] is aborted
    assert event["effect"] == effect
    if aborted_step is None:
        assert "aborted_step" not in event
    else:
        assert event["aborted_step"] == aborted_step
    return event


def _assert_no_completed_step(frames: list[dict[str, Any]], action: str) -> None:
    token = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(action)}(?![A-Za-z0-9_])")
    for frame in frames:
        if frame.get("event") != "step":
            continue
        if frame.get("action") == action and frame.get("phase") == "completed":
            raise AssertionError(f"aborted action {action!r} was reported as a completed step: {frame}")
        if frame.get("action") == "step_done" and token.search(str(frame.get("note") or "")):
            raise AssertionError(f"aborted action {action!r} has a step_done event: {frame}")


def _assert_session_step_aborted(
    rows: list[dict[str, Any]],
    *,
    step: int,
    action: str,
    effect: str,
    reason: str = "interrupt",
) -> None:
    aborted = [row for row in rows if row.get("kind") == "step_aborted"]
    assert len(aborted) == 1, f"expected one journaled step_aborted row, got {aborted}"
    row = aborted[0]
    assert row["step"] == step
    assert row["action"] == action
    assert row["effect"] == effect
    assert row["reason"] == reason
    assert row["agent"] == "root"


def _assert_no_completed_action_row(rows: list[dict[str, Any]], action: str) -> None:
    completed = [
        row for row in rows
        if row.get("action") == action and row.get("kind") != "step_aborted" and "note" in row
    ]
    assert completed == [], f"aborted action {action!r} has a completed journal row: {completed}"


def _assert_boundaries_clean(server: SidecarServer, token: CancelToken | None = None) -> None:
    current = token if token is not None else server.cancel
    assert current is not None
    assert current.active_boundary() is None
    assert current.has_uninterruptible_boundary() is False
    assert server._in_uninterruptible is False


def test_cancel_token_effect_promotion_is_monotonic_and_manual_none_does_not_block() -> None:
    token = CancelToken()
    token.set_effect("none")
    assert token.effect == "none"
    token.set_effect("applied", promote=True)
    assert token.effect == "applied"
    token.set_effect("none", promote=True)
    assert token.effect == "applied"
    token.set_effect("unknown", promote=True)
    assert token.effect == "unknown"
    token.set_effect("applied", promote=True)
    token.set_effect("none", promote=True)
    assert token.effect == "unknown"

    manual = CancelToken()
    manual.set_effect("none")
    assert manual.effect == "none"
    manual.set_effect("applied")
    assert manual.effect == "applied"
    manual.set_effect("none")
    assert manual.effect == "applied"
    manual.set_effect("unknown")
    assert manual.effect == "unknown"
    manual.set_effect("none")
    assert manual.effect == "unknown"

    blocked = CancelToken()
    blocked.set_effect("applied")
    blocked.set_effect("none", promote=True)
    assert blocked.effect == "applied"
    with pytest.raises(ValueError):
        blocked.set_effect("bogus")  # type: ignore[arg-type]


def test_cancel_token_boundary_lifecycle_and_interruptibility() -> None:
    token = CancelToken()
    assert token.active_boundary() is None
    assert token.has_uninterruptible_boundary() is False

    first = token.begin_boundary("write", 1, interruptible=False)
    active = token.active_boundary()
    assert active is not None
    assert (active.boundary_id, active.tool, active.step, active.interruptible) == (first, "write", 1, False)
    assert token.has_uninterruptible_boundary() is True

    token.set_boundary_interruptible(first, True)
    active = token.active_boundary()
    assert active is not None and active.interruptible is True
    assert token.has_uninterruptible_boundary() is False

    second = token.begin_boundary("read", 2, interruptible=True)
    assert token.active_boundary() is not None
    assert token.active_boundary().boundary_id == second

    token.set_boundary_interruptible(second, False)
    assert token.has_uninterruptible_boundary() is True

    token.end_boundary(second)
    token.end_boundary(first)
    assert token.active_boundary() is None
    assert token.has_uninterruptible_boundary() is False
    token.end_boundary(None)
    token.set_boundary_interruptible(None, True)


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
    rows = _session_rows(cfg, "s-explicit-none")
    _assert_session_step_aborted(rows, step=1, action="read", effect="none")
    _assert_no_completed_action_row(rows, "read")


def test_direct_run_task_journaled_pre_publication_abort_is_none(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "journal-pre")
    ws = Path(cfg.workspace.root)
    session_id = "s-journal-pre"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    fired = {"before_write": False}
    action_events: list[dict[str, Any]] = []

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
    _assert_session_step_aborted(rows, step=1, action="write", effect="none")
    _assert_no_completed_action_row(rows, "write")

    aborted_events = [event for event in action_events if event.get("phase") == "aborted"]
    assert len(aborted_events) == 1
    assert aborted_events[0]["action"] == "write"
    assert aborted_events[0]["effect"] == "none"
    assert aborted_events[0]["reason"] == "interrupt"

    checkpoint = _checkpoint(cfg, session_id)
    assert checkpoint["aborted"] is True
    assert checkpoint["abort_effect"] == "none"
    assert checkpoint["step"] == 1
    assert checkpoint["stop_reason"] == "stopped"


def test_manual_none_is_preserved_on_true_pre_publication_abort(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "manual-pre")
    ws = Path(cfg.workspace.root)
    session_id = "s-manual-pre"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    cancel.set_effect("none")
    fired = {"before_write": False}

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
        ),
        "manual none pre-publication abort",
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
    assert [row["phase"] for row in _write_journal_rows(cfg, session_id)] == ["before"]
    rows = _session_rows(cfg, session_id)
    _assert_session_step_aborted(rows, step=1, action="write", effect="none")
    _assert_no_completed_action_row(rows, "write")


def test_direct_run_task_journaled_post_publication_interrupt_reports_applied(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "journal-post")
    ws = Path(cfg.workspace.root)
    session_id = "s-journal-post"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    action_events: list[dict[str, Any]] = []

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
    _assert_session_step_aborted(rows, step=1, action="write", effect="applied")
    _assert_no_completed_action_row(rows, "write")

    aborted_events = [event for event in action_events if event.get("phase") == "aborted"]
    assert len(aborted_events) == 1
    assert aborted_events[0]["action"] == "write"
    assert aborted_events[0]["effect"] == "applied"
    assert aborted_events[0]["reason"] == "interrupt"

    checkpoint = _checkpoint(cfg, session_id)
    assert checkpoint["aborted"] is True
    assert checkpoint["abort_effect"] == "applied"
    assert checkpoint["step"] == 1
    assert checkpoint["stop_reason"] == "stopped"


def test_manual_none_does_not_override_observed_committed_write(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "manual-applied")
    ws = Path(cfg.workspace.root)
    session_id = "s-manual-applied"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
    cancel = CancelToken()
    cancel.set_effect("none")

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
        ),
        "manual none must not override applied",
        session_id,
    )

    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "applied"
    assert rep.aborted_step == 1
    assert target.read_text(encoding="utf-8") == "new\n"
    assert (target.stat().st_mode & 0o777) == 0o600
    assert [row["phase"] for row in _write_journal_rows(cfg, session_id)] == ["before", "after"]
    rows = _session_rows(cfg, session_id)
    _assert_session_step_aborted(rows, step=1, action="write", effect="applied")
    _assert_no_completed_action_row(rows, "write")


def test_direct_run_task_mcp_call_success_under_interrupt_is_unknown(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "mcp-direct")
    ws = Path(cfg.workspace.root)
    session_id = "s-mcp-direct"
    cancel = CancelToken()

    def _fake_mcp(_server: str, _tool: str, _arguments: dict[str, Any] | None = None) -> str:
        cancel.request("interrupt", reason="interrupt")
        return "pong"

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_MCP_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            mcp_call=_fake_mcp,
            confirm_action=lambda _action, _label, _reason: True,
        ),
        "mcp success under interrupt",
        session_id,
    )

    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "unknown"
    assert rep.aborted_step == 1
    assert list(ws.iterdir()) == []
    rows = _session_rows(cfg, session_id)
    _assert_session_step_aborted(rows, step=1, action="mcp_call", effect="unknown")
    _assert_no_completed_action_row(rows, "mcp_call")


def test_direct_run_task_plan_write_pre_handler_interrupt_is_none_without_artifact(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path, "plan-pre")
    ws = Path(cfg.workspace.root)
    session_id = "s-plan-pre"
    cancel = CancelToken()

    def _action_observer(event: dict[str, Any]) -> None:
        if event.get("action") == "plan_write" and event.get("phase") == "start":
            cancel.request("interrupt", reason="interrupt")

    gate_calls: list[dict[str, Any]] = []

    def _plan_gate(payload: dict[str, Any]) -> dict[str, Any]:
        gate_calls.append(payload)
        return {"decision": "revise", "note": "tighten"}

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_PLAN_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            phase="plan",
            plan_gate=_plan_gate,
            action_observer=_action_observer,
        ),
        "plan write pre-handler interrupt",
        session_id,
    )

    assert gate_calls == []
    plan_files = sorted((Path(cfg.session.dir) / session_id / "plan").glob("plan-*.md"))
    assert plan_files == [], "pre-handler abort must not fabricate a plan artifact"
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "none"
    assert rep.aborted_step == 1
    rows = _session_rows(cfg, session_id)
    _assert_session_step_aborted(rows, step=1, action="plan_write", effect="none")
    _assert_no_completed_action_row(rows, "plan_write")
    assert not any(row.get("kind") == "plan.ready" for row in rows)
    assert cancel.active_boundary() is None
    assert not (ws / "out.txt").exists()


def test_direct_run_task_plan_write_interrupt_inside_gate_is_applied_with_real_artifact(
    tmp_path: Path,
) -> None:
    """plan_write applies only after the real artifact exists; interrupt inside the
    active plan gate finishes the committed step and stops without false success.
    """
    cfg = _config(tmp_path, "plan-applied")
    ws = Path(cfg.workspace.root)
    session_id = "s-plan-applied"
    cancel = CancelToken()
    action_events: list[dict[str, Any]] = []

    def _action_observer(event: dict[str, Any]) -> None:
        action_events.append(event)

    gate_calls: list[dict[str, Any]] = []

    def _plan_gate(payload: dict[str, Any]) -> dict[str, Any]:
        gate_calls.append(payload)
        cancel.request("interrupt", reason="interrupt")
        return {"decision": "revise", "note": "tighten"}

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_PLAN_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            phase="plan",
            plan_gate=_plan_gate,
            action_observer=_action_observer,
        ),
        "plan write under interrupt",
        session_id,
    )

    plan_files = sorted((Path(cfg.session.dir) / session_id / "plan").glob("plan-*.md"))
    assert len(plan_files) == 1
    assert plan_files[0].read_text(encoding="utf-8").strip()
    assert (plan_files[0].stat().st_mode & 0o777) == 0o600
    assert len(gate_calls) == 1
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is False
    assert rep.abort_effect == "applied"
    assert rep.aborted_step is None
    rows = _session_rows(cfg, session_id)
    assert any(row.get("kind") == "plan.ready" for row in rows)
    assert any(row.get("action") == "plan_write" and row.get("note") == "plan revise" for row in rows)
    assert not any(row.get("kind") == "step_aborted" for row in rows)
    assert not any(event.get("phase") == "aborted" for event in action_events)
    assert cancel.active_boundary() is None
    assert cancel.is_deferred is False
    assert not (ws / "out.txt").exists()


def test_plan_write_approve_gate_interrupt_is_not_false_finish_success(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path, "plan-approve")
    session_id = "s-plan-approve"
    cancel = CancelToken()

    def _plan_gate(_payload: dict[str, Any]) -> dict[str, Any]:
        cancel.request("interrupt", reason="interrupt")
        return {"decision": "approve", "note": ""}

    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel(_PLAN_ACTION),
            approval_mode="ultra",
            cancel=cancel,
            phase="plan",
            plan_gate=_plan_gate,
        ),
        "plan approve gate interrupt",
        session_id,
    )

    plan_files = sorted((Path(cfg.session.dir) / session_id / "plan").glob("plan-*.md"))
    assert len(plan_files) == 1
    assert plan_files[0].read_text(encoding="utf-8").strip()
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is False
    assert rep.abort_effect == "applied"
    assert rep.aborted_step is None
    assert not (rep.stop_reason == "finish" and rep.partial is False)
    rows = _session_rows(cfg, session_id)
    assert any(row.get("kind") == "plan.ready" for row in rows)
    assert any(row.get("action") == "plan_write" and row.get("note") == "plan approved" for row in rows)
    assert not any(row.get("kind") == "step_aborted" for row in rows)
    assert cancel.active_boundary() is None


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    git = ("git", "-C", str(path))
    init = subprocess.run([*git, "init", "-q"], check=False)
    assert init.returncode == 0
    commit = subprocess.run(
        [*git, "-c", "user.email=test@example.invalid", "-c", "user.name=Test",
         "commit", "--allow-empty", "-qm", "base"],
        check=False,
    )
    assert commit.returncode == 0
    return path


def test_direct_run_task_plan_split_under_interrupt_is_applied_only_with_real_zones(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan_split runs in a real CancelToken boundary; interrupt during the split
    finishes the committed step and applies only when real zone artifacts exist.
    """
    repo = _git_repo(tmp_path / "ws-plan-split")
    session_dir = tmp_path / "sess-plan-split"
    cfg = parse({
        "workspace": {"root": str(repo)},
        "session": {"dir": str(session_dir)},
        "plan_split": {"enabled": True},
    })
    cancel = CancelToken()
    original_split = loop_module.split_plan_zones
    observed: dict[str, Any] = {}

    def _wrapped_split(*args: Any, **kwargs: Any) -> Any:
        observed["active_boundary"] = cancel.active_boundary()
        cancel.request("interrupt", reason="interrupt")
        return original_split(*args, **kwargs)

    monkeypatch.setattr(loop_module, "split_plan_zones", _wrapped_split)
    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel([_PLAN_SPLIT_ACTION, '{"action": "finish", "params": {"summary": "done"}}']),
            approval_mode="ultra",
            cancel=cancel,
        ),
        "split plan under interrupt",
        "s-plan-split",
    )
    monkeypatch.undo()

    active = observed.get("active_boundary")
    assert active is not None
    assert active.tool == "plan_split"
    assert active.interruptible is False
    run_dirs = sorted((session_dir / "s-plan-split" / "zones").iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    zones_payload = json.loads((run_dir / "zones.json").read_text(encoding="utf-8"))
    assert zones_payload["status"] == "planned"
    assert len(zones_payload["zones"]) == 2
    assert (run_dir / "PLAN.md").is_file()
    assert all((run_dir / zone["id"] / "BRIEF.md").is_file() for zone in zones_payload["zones"])
    assert not (repo / "zones").exists()

    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is False
    assert rep.abort_effect == "applied"
    assert rep.aborted_step is None
    rows = _session_rows(cfg, "s-plan-split")
    assert any(row.get("action") == "plan_split" and row.get("note") == "ok" for row in rows)
    assert not any(row.get("kind") == "step_aborted" for row in rows)
    assert cancel.active_boundary() is None
    assert cancel.is_deferred is False


def test_direct_run_task_plan_run_under_interrupt_is_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan_run runs in a real CancelToken boundary; interrupt during the run
    finishes the completed step and stops `aborted:false` with effect `unknown`
    (never fabricated `applied`; merge proof is not local).
    """
    repo = _git_repo(tmp_path / "ws-plan-run")
    session_dir = tmp_path / "sess-plan-run"
    cfg = parse({
        "workspace": {"root": str(repo)},
        "session": {"dir": str(session_dir)},
        "plan_split": {"enabled": True},
    })
    observed: dict[str, Any] = {}
    cancel = CancelToken()

    def _fake_run_split_zones(manager: Any, **kwargs: Any) -> Any:
        observed["manager"] = manager
        observed["run_id"] = kwargs.get("run_id")
        observed["active_boundary"] = cancel.active_boundary()
        cancel.request("interrupt", reason="interrupt")

        class _Result:
            run_id = "zr-test-01"
            status = "completed"
            report = {"totals": {"merged": 2, "failed": 0, "rejected": 0, "skipped": 0}, "zones": []}
            zones_json = str(session_dir / "s-plan-run" / "zones" / "zr-test-01" / "zones.json")

        return _Result()

    monkeypatch.setattr(loop_module, "run_split_zones", _fake_run_split_zones)
    rep = run_task(
        cfg,
        Deps(
            model=_ReplyModel([_PLAN_RUN_ACTION, '{"action": "finish", "params": {"summary": "done"}}']),
            approval_mode="ultra",
            cancel=cancel,
        ),
        "run plan under interrupt",
        "s-plan-run",
    )
    monkeypatch.undo()

    active = observed.get("active_boundary")
    assert active is not None
    assert active.tool == "plan_run"
    assert active.interruptible is False
    assert observed["run_id"] == "zr-test-01"
    assert observed["manager"] is not None
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is False
    assert rep.abort_effect == "unknown"
    assert rep.aborted_step is None
    assert not any((session_dir / "s-plan-run" / "zones").glob("zr-test-01/zones.json"))
    rows = _session_rows(cfg, "s-plan-run")
    assert any(row.get("action") == "plan_run" and row.get("note") == "ok" for row in rows)
    assert not any(row.get("kind") == "step_aborted" for row in rows)
    assert cancel.active_boundary() is None
    assert cancel.is_deferred is False


def test_sidecar_plan_write_stop_interrupt_during_plan_gate_defers_and_applies(
    tmp_path: Path,
) -> None:
    repo = _git_repo(tmp_path / "ws-sidecar-plan-write")
    session_dir = tmp_path / "sess-sidecar-plan-write"
    cfg = parse({
        "workspace": {"root": str(repo)},
        "session": {"dir": str(session_dir)},
        "plan_split": {"enabled": True},
        "cycle": {"profile": "simple"},
    })
    out = io.StringIO()
    err = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=lambda _cfg, _cmd: Deps(model=_ReplyModel(_PLAN_ACTION), approval_mode="ultra"),
    )
    triggered = threading.Event()

    def on_event(name: str, payload: dict[str, Any]) -> None:
        if name == "plan.ready" and not triggered.is_set():
            triggered.set()
            server.handle_command(json.dumps({
                "v": 1,
                "id": "cmd-stop-plan-write",
                "cmd": "stop",
                "mode": "interrupt",
                "reason": "interrupt",
            }))

    captured = _capture_events(server, on_event=on_event)
    server.handle_command(json.dumps({
        "v": 1,
        "id": "cmd-start-plan-write",
        "cmd": "start",
        "cycle": "c-plan-write",
        "session": "s-plan-write",
        "goal": "plan write deferred",
        "role": "lead",
        "permission": "full",
        "workspace": str(repo),
        "mode": "plan",
        "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied",
        "usage_tracked": True,
    }))
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()
    assert triggered.is_set()

    frames = _frames(out)
    assert captured.get("stopping", []) == []
    deferred = _event_frames(out, "stop.deferred")
    assert len(deferred) == 1
    assert deferred[0]["mode"] == "interrupt"
    assert deferred[0]["request_id"] == "cmd-stop-plan-write"
    assert deferred[0]["tool"] == "plan_write"
    assert deferred[0]["effect"] == "unknown"
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=False,
        effect="applied",
        aborted_step=None,
    )
    assert any(
        frame.get("event") == "step"
        and frame.get("action") == "step_done"
        and "plan_write" in str(frame.get("note") or "")
        for frame in frames
    )
    assert server.state == "stopped"
    assert server.aborted is False
    assert server.partial is True
    plan_files = sorted((session_dir / "s-plan-write-plan" / "plan").glob("plan-*.md"))
    assert len(plan_files) == 1
    assert plan_files[0].read_text(encoding="utf-8").strip()
    assert (plan_files[0].stat().st_mode & 0o777) == 0o600
    _assert_boundaries_clean(server, token)


def test_sidecar_plan_split_stop_interrupt_during_boundary_defers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _git_repo(tmp_path / "ws-sidecar-plan-split")
    session_dir = tmp_path / "sess-sidecar-plan-split"
    cfg = parse({
        "workspace": {"root": str(repo)},
        "session": {"dir": str(session_dir)},
        "plan_split": {"enabled": True},
        "cycle": {"profile": "simple"},
    })
    out = io.StringIO()
    err = io.StringIO()
    holder: dict[str, SidecarServer] = {}
    original_split = loop_module.split_plan_zones

    def _wrapped_split(*args: Any, **kwargs: Any) -> Any:
        server = holder["srv"]
        token = server.cancel
        assert token is not None
        active = token.active_boundary()
        assert active is not None and active.tool == "plan_split"
        assert active.interruptible is False
        server.handle_command(json.dumps({
            "v": 1,
            "id": "cmd-stop-plan-split",
            "cmd": "stop",
            "mode": "interrupt",
            "reason": "interrupt",
        }))
        return original_split(*args, **kwargs)

    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel([_PLAN_SPLIT_ACTION, '{"action": "finish", "params": {"summary": "done"}}']),
            approval_mode="ultra",
        ),
    )
    holder["srv"] = server
    monkeypatch.setattr(loop_module, "split_plan_zones", _wrapped_split)
    captured = _capture_events(server)
    _start_cycle(server, ws=repo, cycle="c-plan-split", session="s-plan-split", permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()
    monkeypatch.undo()

    frames = _frames(out)
    assert captured.get("stopping", []) == []
    deferred = _event_frames(out, "stop.deferred")
    assert len(deferred) == 1
    assert deferred[0]["mode"] == "interrupt"
    assert deferred[0]["request_id"] == "cmd-stop-plan-split"
    assert deferred[0]["tool"] == "plan_split"
    assert deferred[0]["effect"] == "unknown"
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=False,
        effect="applied",
        aborted_step=None,
    )
    run_dirs = sorted((session_dir / "s-plan-split" / "zones").iterdir())
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    zones_payload = json.loads((run_dir / "zones.json").read_text(encoding="utf-8"))
    assert zones_payload["status"] == "planned"
    assert (run_dir / "PLAN.md").is_file()
    assert all((run_dir / zone["id"] / "BRIEF.md").is_file() for zone in zones_payload["zones"])
    assert server.state == "stopped"
    assert server.aborted is False
    assert server.partial is True
    _assert_boundaries_clean(server, token)


def test_sidecar_plan_run_stop_interrupt_during_boundary_defers_with_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _git_repo(tmp_path / "ws-sidecar-plan-run")
    session_dir = tmp_path / "sess-sidecar-plan-run"
    cfg = parse({
        "workspace": {"root": str(repo)},
        "session": {"dir": str(session_dir)},
        "plan_split": {"enabled": True},
        "cycle": {"profile": "simple"},
    })
    out = io.StringIO()
    err = io.StringIO()
    holder: dict[str, SidecarServer] = {}
    observed: dict[str, Any] = {}

    def _fake_run_split_zones(manager: Any, **kwargs: Any) -> Any:
        server = holder["srv"]
        token = server.cancel
        assert token is not None
        active = token.active_boundary()
        observed["active"] = active
        observed["run_id"] = kwargs.get("run_id")
        server.handle_command(json.dumps({
            "v": 1,
            "id": "cmd-stop-plan-run",
            "cmd": "stop",
            "mode": "interrupt",
            "reason": "interrupt",
        }))

        class _Result:
            run_id = "zr-test-01"
            status = "completed"
            report = {"totals": {"merged": 2, "failed": 0, "rejected": 0, "skipped": 0}, "zones": []}
            zones_json = str(session_dir / "s-plan-run" / "zones" / "zr-test-01" / "zones.json")

        return _Result()

    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel([_PLAN_RUN_ACTION, '{"action": "finish", "params": {"summary": "done"}}']),
            approval_mode="ultra",
        ),
    )
    holder["srv"] = server
    monkeypatch.setattr(loop_module, "run_split_zones", _fake_run_split_zones)
    captured = _capture_events(server)
    _start_cycle(server, ws=repo, cycle="c-plan-run", session="s-plan-run", permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()
    monkeypatch.undo()

    active = observed.get("active")
    assert active is not None
    assert active.tool == "plan_run"
    assert active.interruptible is False
    assert observed.get("run_id") == "zr-test-01"
    frames = _frames(out)
    assert captured.get("stopping", []) == []
    deferred = _event_frames(out, "stop.deferred")
    assert len(deferred) == 1
    assert deferred[0]["mode"] == "interrupt"
    assert deferred[0]["request_id"] == "cmd-stop-plan-run"
    assert deferred[0]["tool"] == "plan_run"
    assert deferred[0]["effect"] == "unknown"
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=False,
        effect="unknown",
        aborted_step=None,
    )
    assert not (session_dir / "s-plan-run" / "zones" / "zr-test-01" / "zones.json").exists()
    assert server.state == "stopped"
    assert server.aborted is False
    assert server.partial is True
    _assert_boundaries_clean(server, token)


def test_sidecar_real_journaled_pre_publication_cancel_aborts_with_step_aborted_none(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path, "sidecar-pre", profile="advanced")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-pre"
    session_id = "s-effect-pre"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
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
        ),
    )
    injected = {"before_write": False}

    def on_event(name: str, payload: dict[str, Any]) -> None:
        if name == "checkpoint" and payload.get("reason") == "before_write" and not injected["before_write"]:
            injected["before_write"] = True
            _stop_command(server, cmd_id="cmd-stop-pre", mode="interrupt", reason="interrupt")

    captured = _capture_events(server, on_event=on_event)
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    assert injected["before_write"] is True
    assert any(item.get("reason") == "before_write" for item in captured.get("checkpoint", []))
    assert captured.get("stop.deferred", []) == []

    frames = _frames(out)
    stopping = _event_frames(out, "stopping")
    assert any(
        frame.get("request_id") == "cmd-stop-pre" and frame.get("mode") == "interrupt"
        for frame in stopping
    )
    _assert_step_aborted_frame(frames, step=1, action="write", effect="none")
    _assert_no_completed_step(frames, "write")
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=True,
        effect="none",
        aborted_step=1,
    )
    assert server.state == "stopped"
    assert server.aborted is True
    assert server.partial is True

    assert target.read_text(encoding="utf-8") == "old\n"
    assert (target.stat().st_mode & 0o777) == 0o600
    journal = _cycle_writes_rows(cfg, cycle_id)
    assert [row["phase"] for row in journal] == ["before"]
    assert journal[0]["rel_path"] == "out.txt"
    assert journal[0]["step"] == 1

    checkpoint = _checkpoint(cfg, session_id)
    assert checkpoint["aborted"] is True
    assert checkpoint["abort_effect"] == "none"
    assert checkpoint["step"] == 1
    assert checkpoint["stop_reason"] == "stopped"
    _assert_session_step_aborted(_session_rows(cfg, session_id), step=1, action="write", effect="none")
    _assert_boundaries_clean(server, token)
    assert token.is_deferred is False


def test_sidecar_real_journaled_deferred_publication_commit_reports_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path, "sidecar-deferred", profile="advanced")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-deferred"
    session_id = "s-effect-deferred"
    target = ws / "out.txt"
    target.write_text("old\n", encoding="utf-8")
    os.chmod(target, 0o600)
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
        ),
    )
    injected = {"before_write": False}
    original_transaction = WriteJournal.transaction

    @contextmanager
    def wrapped_transaction(
        self: WriteJournal,
        rel: str,
        before: bytes | None,
        before_mode: int | None,
        after: bytes,
        after_mode: int,
        before_identity: Any,
        *,
        step: int,
        checkpoint_cb: Callable[[str, int], None] | None = None,
    ):
        def cb(phase: str, seq: int) -> None:
            if checkpoint_cb is not None:
                checkpoint_cb(phase, seq)
            if phase == "before_write" and not injected["before_write"]:
                # Safe check passed and publication is active: the boundary is
                # uninterruptible now, so the sidecar must defer the interrupt.
                injected["before_write"] = True
                _stop_command(server, cmd_id="cmd-stop-deferred", mode="interrupt", reason="interrupt")

        with original_transaction(
            self,
            rel,
            before,
            before_mode,
            after,
            after_mode,
            before_identity,
            step=step,
            checkpoint_cb=cb,
        ):
            yield

    monkeypatch.setattr(WriteJournal, "transaction", wrapped_transaction)
    captured = _capture_events(server)
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()
    monkeypatch.undo()

    assert injected["before_write"] is True
    assert captured.get("stopping", []) == []
    deferred = captured.get("stop.deferred", [])
    assert len(deferred) == 1
    deferred_event = deferred[0]
    assert deferred_event["mode"] == "interrupt"
    assert deferred_event["request_id"] == "cmd-stop-deferred"
    assert deferred_event["tool"] == "write"
    assert deferred_event["effect"] in {"unknown", "applied"}
    assert deferred_event["effect"] != "none"

    frames = _frames(out)
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert any(
        frame.get("event") == "step"
        and frame.get("action") == "step_done"
        and "write" in str(frame.get("note") or "")
        for frame in frames
    )
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=False,
        effect="applied",
        aborted_step=None,
    )
    assert server.state == "stopped"
    assert server.aborted is False
    assert server.partial is True

    assert target.read_text(encoding="utf-8") == "new\n"
    assert (target.stat().st_mode & 0o777) == 0o600
    journal = _cycle_writes_rows(cfg, cycle_id)
    assert [row["phase"] for row in journal] == ["before", "after"]
    assert {row["rel_path"] for row in journal} == {"out.txt"}
    assert {row["step"] for row in journal} == {1}
    _assert_boundaries_clean(server, token)


def test_sidecar_blocked_read_interrupt_aborts_with_step_aborted_none(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "sidecar-read")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-read"
    session_id = "s-effect-read"
    entered = threading.Event()
    release = threading.Event()

    def _block_read(_path: str) -> None:
        entered.set()
        release.wait(timeout=10)

    port = _FakeToolPort(ws, on_read=_block_read)
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_READ_ACTION),
            approval_mode="careful",
            port_factory=lambda _children: port,
        ),
    )
    captured = _capture_events(server)
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="ask")
    token = server.cancel
    assert token is not None
    try:
        assert entered.wait(timeout=10)
        active = token.active_boundary()
        assert active is not None
        assert active.tool == "read"
        assert active.interruptible is True
        assert token.has_uninterruptible_boundary() is False
        assert token.is_deferred is False
        _stop_command(server, cmd_id="cmd-stop-read", mode="interrupt", reason="interrupt")
        assert captured.get("stop.deferred", []) == []
        assert token.is_deferred is False
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()

    frames = _frames(out)
    assert port.reads == ["app.txt"]
    stopping = _event_frames(out, "stopping")
    assert any(
        frame.get("request_id") == "cmd-stop-read" and frame.get("mode") == "interrupt"
        for frame in stopping
    )
    assert captured.get("stop.deferred", []) == []
    _assert_step_aborted_frame(frames, step=1, action="read", effect="none")
    _assert_no_completed_step(frames, "read")
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=True,
        effect="none",
        aborted_step=1,
    )
    assert server.state == "stopped"
    assert server.aborted is True
    _assert_session_step_aborted(_session_rows(cfg, session_id), step=1, action="read", effect="none")
    _assert_boundaries_clean(server, token)
    assert list(ws.iterdir()) == []


def test_sidecar_permission_wait_interrupt_emits_step_aborted_for_write(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "sidecar-perm")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-perm"
    session_id = "s-effect-perm"
    (ws / "app.txt").write_text("hello\n", encoding="utf-8")
    global_perm = threading.Event()
    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel([_READ_ACTION, _WRITE_ACTION]),
            approval_mode="careful",
        ),
    )
    captured = _capture_events(
        server,
        on_event=lambda name, _payload: global_perm.set() if name == "permission.request" else None,
    )
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="ask")
    token = server.cancel
    assert token is not None
    assert global_perm.wait(timeout=10)
    assert token.active_boundary() is None
    assert token.has_uninterruptible_boundary() is False
    assert token.is_deferred is False

    _stop_command(server, cmd_id="cmd-stop-perm", mode="interrupt", reason="interrupt")
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    frames = _frames(out)
    assert captured.get("stop.deferred", []) == []
    stopping = _event_frames(out, "stopping")
    assert any(
        frame.get("request_id") == "cmd-stop-perm" and frame.get("mode") == "interrupt"
        for frame in stopping
    )
    _assert_step_aborted_frame(frames, step=2, action="write", effect="none")
    _assert_no_completed_step(frames, "write")
    assert not any(
        frame.get("event") == "step" and frame.get("action") == "write"
        for frame in frames
    )
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=True,
        effect="none",
        aborted_step=2,
    )
    assert server.state == "stopped"
    assert server.aborted is True
    assert not (ws / "out.txt").exists()
    rows = _session_rows(cfg, session_id)
    _assert_session_step_aborted(rows, step=2, action="write", effect="none")
    _assert_no_completed_action_row(rows, "write")
    _assert_boundaries_clean(server, token)
    assert token.is_deferred is False


def test_sidecar_mid_tool_interrupt_emits_canonical_step_aborted(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "sidecar-mid")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-mid"
    session_id = "s-effect-mid"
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
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="full")
    token = server.cancel
    assert token is not None
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    frames = _frames(out)
    _assert_step_aborted_frame(frames, step=1, action="write", effect="applied")
    _assert_no_completed_step(frames, "write")
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=True,
        effect="applied",
        aborted_step=1,
    )
    assert port.writes == [("out.txt", "new\n")]
    assert (ws / "out.txt").read_text(encoding="utf-8") == "new\n"
    assert server.state == "stopped"
    _assert_boundaries_clean(server, token)
    assert token.is_deferred is False


def test_sidecar_deferred_noninterruptible_mcp_call_finishes_with_unknown(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "sidecar-mcp")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-mcp"
    session_id = "s-effect-mcp"
    entered = threading.Event()
    release = threading.Event()
    executor_calls: list[tuple[str, str]] = []

    def _fake_executor(server_cfg: McpServerConfig, tool_name: str, arguments: Any = None) -> str:
        executor_calls.append((server_cfg.name, tool_name))
        entered.set()
        release.wait(timeout=10)
        return "pong"

    out = io.StringIO()
    server = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _cfg, _cmd: Deps(
            model=_ReplyModel(_MCP_ACTION),
            approval_mode="ultra",
        ),
        mcp_servers=(
            McpServerConfig(
                name="srv",
                transport="stdio",
                command="echo",
                allowed_tools=frozenset({"ping"}),
            ),
        ),
        mcp_executor=_fake_executor,
    )

    def on_event(name: str, payload: dict[str, Any]) -> None:
        if name == "permission.request":
            server.handle_command(json.dumps({
                "v": 1,
                "id": "perm-allow-once",
                "cmd": "permission",
                "permission_id": payload["permission_id"],
                "decision": "allow_once",
            }))

    captured = _capture_events(server, on_event=on_event)
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="full")
    token = server.cancel
    assert token is not None
    try:
        assert entered.wait(timeout=10)
        assert executor_calls == [("srv", "ping")]
        active = token.active_boundary()
        assert active is not None
        assert active.tool == "mcp_call"
        assert active.interruptible is False
        assert token.has_uninterruptible_boundary() is True
        assert token.is_deferred is False
        _stop_command(server, cmd_id="cmd-stop-mcp", mode="interrupt", reason="interrupt")
        assert captured.get("stopping", []) == []
        deferred = captured.get("stop.deferred", [])
        assert len(deferred) == 1
        deferred_event = deferred[0]
        assert deferred_event["mode"] == "interrupt"
        assert deferred_event["request_id"] == "cmd-stop-mcp"
        assert deferred_event["tool"] == "mcp_call"
        assert deferred_event["effect"] == "unknown"
        assert token.is_deferred is True
        assert token.deferred_reason
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()

    frames = _frames(out)
    assert captured.get("stopping", []) == []
    deferred_frames = _event_frames(out, "stop.deferred")
    assert len(deferred_frames) == 1
    assert deferred_frames[0]["tool"] == "mcp_call"
    assert deferred_frames[0]["effect"] == "unknown"
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert any(
        frame.get("event") == "step"
        and frame.get("action") == "step_done"
        and "mcp_call" in str(frame.get("note") or "")
        for frame in frames
    )
    _assert_stopped_frame(
        frames,
        reason="interrupt",
        partial=True,
        aborted=False,
        effect="unknown",
        aborted_step=None,
    )
    assert server.state == "stopped"
    assert server.aborted is False
    assert list(ws.iterdir()) == []
    _assert_boundaries_clean(server, token)


def test_sidecar_graceful_stop_semantics_unchanged(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "graceful")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-graceful"
    session_id = "s-effect-graceful"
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
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="ask")
    token = server.cancel
    assert token is not None
    assert permission_asked.wait(timeout=10)

    _stop_command(server, cmd_id="cmd-stop-graceful", mode="graceful", reason="user")
    assert server._worker is not None
    server._worker.join(timeout=10)
    assert not server._worker.is_alive()

    frames = _frames(out)
    assert events.get("stop.deferred", []) == []
    stopping = _event_frames(out, "stopping")
    assert any(
        frame.get("request_id") == "cmd-stop-graceful" and frame.get("mode") == "graceful"
        for frame in stopping
    )
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert token.is_deferred is False
    assert token.is_interrupt is False
    _assert_stopped_frame(
        frames,
        reason="user",
        partial=True,
        aborted=False,
        effect="none",
        aborted_step=None,
    )
    assert port.writes == []
    assert not (ws / "out.txt").exists()
    assert server.state == "stopped"
    _assert_boundaries_clean(server, token)


def test_sidecar_graceful_stop_lets_running_tool_finish_with_none_effect(tmp_path: Path) -> None:
    cfg = _config(tmp_path, "graceful-running")
    ws = Path(cfg.workspace.root)
    cycle_id = "c-effect-graceful-run"
    session_id = "s-effect-graceful-run"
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
    _start_cycle(server, ws=ws, cycle=cycle_id, session=session_id, permission="full")
    token = server.cancel
    assert token is not None
    try:
        assert entered.wait(timeout=10)
        _stop_command(server, cmd_id="cmd-stop-graceful-run", mode="graceful", reason="user")
        assert events.get("stop.deferred", []) == []
        assert token.is_deferred is False
        assert token.is_interrupt is False
    finally:
        release.set()
        if server._worker is not None:
            server._worker.join(timeout=10)
    assert server._worker is not None and not server._worker.is_alive()

    frames = _frames(out)
    stopping = _event_frames(out, "stopping")
    assert any(
        frame.get("request_id") == "cmd-stop-graceful-run" and frame.get("mode") == "graceful"
        for frame in stopping
    )
    assert not any(frame.get("event") == "step.aborted" for frame in frames)
    assert any(
        frame.get("event") == "step"
        and frame.get("action") == "step_done"
        and "write" in str(frame.get("note") or "")
        for frame in frames
    )
    _assert_stopped_frame(
        frames,
        reason="user",
        partial=True,
        aborted=False,
        effect="none",
        aborted_step=None,
    )
    assert port.writes == [("out.txt", "new\n")]
    assert (ws / "out.txt").read_text(encoding="utf-8") == "new\n"
    assert server.state == "stopped"
    _assert_boundaries_clean(server, token)
