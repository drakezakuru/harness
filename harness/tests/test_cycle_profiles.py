"""S133-13: `[cycle] profile` strict parsing, CLI override and simple/advanced sidecars."""

from __future__ import annotations

import io
import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from sqwidix import cli
from sqwidix.config import Config, ConfigError, CycleConfig, ModelConfig, SessionConfig, WorkspaceConfig, parse
from sqwidix.cycle import CycleBusy, CycleRegistry
from sqwidix.simple_cycle import SimpleWorkspaceLock
from sqwidix.cycle_protocol import validate_event
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelError, ModelReply
from sqwidix.sidecar import SidecarServer

FINISH = '{"action": "finish", "params": {"summary": "done"}}'
WRITE = '{"action": "write", "params": {"path": "app.py", "content": "v=1\\n"}}'


def _cfg(ws: Path, sdir: Path, profile: str | None = None) -> Config:
    kwargs = {}
    if profile is not None:
        kwargs["cycle"] = CycleConfig(profile=profile)
    return Config(
        model=ModelConfig(model="fake-profile"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10, minutes=5),
        **kwargs,
    )


class _ScriptedModel:
    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = iter(replies)

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return next(self._replies)


def _lock_path(ws: Path, sdir: Path) -> Path:
    return SimpleWorkspaceLock(sdir, ws, "probe").path


def _start(srv: SidecarServer, ws: Path, cycle: str, session: str) -> None:
    srv.handle_command(json.dumps({
        "v": 1, "id": f"start-{cycle}", "cmd": "start", "cycle": cycle, "session": session,
        "goal": "profile fixture", "role": "lead", "permission": "full", "workspace": str(ws),
        "deadline": {"kind": "minutes", "minutes": 5}, "network": "denied", "usage_tracked": True,
    }))


def _frames(out: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def test_cycle_profile_config_is_strict_and_defaults_to_simple() -> None:
    assert parse({}).cycle.profile == "simple"
    assert parse({"cycle": {}}).cycle.profile == "simple"
    assert parse({"cycle": {"profile": "simple"}}).cycle.profile == "simple"
    assert parse({"cycle": {"profile": "advanced"}}).cycle.profile == "advanced"
    assert Config().cycle.profile == "simple"

    with pytest.raises(ConfigError, match=r"\[cycle\]\.profile"):
        parse({"cycle": {"profile": "SIMPLE"}})
    with pytest.raises(ConfigError, match=r"\[cycle\]\.profile"):
        parse({"cycle": {"profile": ""}})
    with pytest.raises(ConfigError, match=r"\[cycle\]: неизвестные ключи"):
        parse({"cycle": {"profile": "simple", "keeper": True}})


def test_cli_cycle_profile_overrides_config_only_for_this_run(tmp_path: Path, monkeypatch) -> None:
    config = tmp_path / "profile.toml"
    config.write_text('[cycle]\nprofile = "simple"\n', encoding="utf-8")
    seen: list[str] = []

    def fake_run(env) -> int:
        seen.append(env.cfg.cycle.profile)
        return 0

    monkeypatch.setattr(cli, "_cmd_run", fake_run)
    stdout, stderr = io.StringIO(), io.StringIO()
    assert cli.main(["run", "--config", str(config), "task"], stdout=stdout, stderr=stderr) == 0
    assert cli.main(["run", "--config", str(config), "--cycle-profile", "advanced", "task"],
                    stdout=stdout, stderr=stderr) == 0
    assert seen == ["simple", "advanced"]

    parser = cli._build_parser()
    assert parser.parse_args(["chat", "--cycle-profile", "advanced"]).cycle_profile == "advanced"
    assert parser.parse_args(["sidecar", "--json", "--cycle-profile", "simple"]).cycle_profile == "simple"
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--cycle-profile", "unknown", "task"])


def test_simple_sidecar_writes_no_cycle_record_or_ledger_and_snapshots_each_step(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    out = io.StringIO()
    srv = SidecarServer(
        _cfg(ws, sdir),  # no explicit profile: the new default is simple
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=_ScriptedModel([
            ModelReply(text=WRITE, input_tokens=1, output_tokens=1),
            ModelReply(text=FINISH, input_tokens=1, output_tokens=1),
        ]), approval_mode="careful"),
    )
    _start(srv, ws, "c-simple", "sess-simple")
    assert srv._worker is not None
    srv._worker.join(timeout=10)
    assert not srv._worker.is_alive()
    assert srv.state == "completed"
    assert (ws / "app.py").read_text(encoding="utf-8") == "v=1\n"

    # Simple must not create a cycle record, cycle snapshot, event ledger or global registry.
    assert not (ws / ".harness" / "cycles" / "c-simple").exists()
    assert not (ws / ".harness" / "cycles").exists()
    assert not (sdir / "sess-simple" / "events.jsonl").exists()
    assert not (sdir / "sess-simple" / "writes.jsonl").exists()
    assert not (sdir / "sess-simple" / "versions").exists()
    assert not (sdir / "active-cycles.json").exists()

    index = json.loads((sdir / "sess-simple" / "snapshots" / "index.json").read_text(encoding="utf-8"))
    assert index["v"] == 1
    assert index["cursor"] == len(index["entries"]) - 1
    assert len(index["entries"]) >= 2  # baseline + at least the write step
    assert srv.simple_history is not None
    assert srv.simple_history.status()["entries"] == len(index["entries"])

    events = [frame for frame in _frames(out) if "event" in frame]
    for event in events:
        validate_event(event)
    assert [frame["seq"] for frame in events] == sorted({frame["seq"] for frame in events})
    assert "finished" in [frame["event"] for frame in events]


def test_simple_workspace_lock_rejects_a_second_parallel_start(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    entered, release = threading.Event(), threading.Event()

    class BlockingModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            entered.set()
            release.wait(timeout=5)
            return ModelReply(text=FINISH, input_tokens=1, output_tokens=1)

    srv1 = SidecarServer(
        _cfg(ws, sdir), stdin=io.StringIO(""), stdout=io.StringIO(), stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=BlockingModel(), approval_mode="careful"),
    )
    _start(srv1, ws, "c-lock-a", "sess-lock-a")
    try:
        assert entered.wait(timeout=5), "the first simple cycle never reached the model"
        lock = _lock_path(ws, sdir)
        assert lock.is_file()
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600
        payload = json.loads(lock.read_text(encoding="utf-8"))
        assert payload["pid"] == os.getpid()
        assert payload["cycle"] == "c-lock-a"
        assert payload["process_start_time"]
        assert payload["created_at"]

        out2, err2 = io.StringIO(), io.StringIO()
        srv2 = SidecarServer(
            _cfg(ws, sdir), stdin=io.StringIO(""), stdout=out2, stderr=err2,
            deps_factory=lambda _c, _cmd: Deps(
                model=_ScriptedModel([ModelReply(text=FINISH, input_tokens=1, output_tokens=1)]),
                approval_mode="careful"),
        )
        _start(srv2, ws, "c-lock-b", "sess-lock-b")
        reply = json.loads(out2.getvalue().splitlines()[0])
        assert reply["ok"] is False
        assert reply["error"]["code"] == "cycle_busy"
        assert srv2._worker is None
    finally:
        release.set()
    assert srv1._worker is not None
    srv1._worker.join(timeout=10)
    assert srv1.state == "completed"
    assert not _lock_path(ws, sdir).exists()


def test_simple_and_advanced_locks_exclude_each_other(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    simple = SimpleWorkspaceLock(sdir, ws, "c-simple")
    assert simple.acquire() is False
    try:
        with pytest.raises(CycleBusy):
            CycleRegistry(ws, state_dir=sdir).claim("c-advanced", "sess-advanced")
    finally:
        assert simple.release() is True

    registry = CycleRegistry(ws, state_dir=sdir)
    token, _ = registry.claim("c-advanced-2", "sess-advanced-2")
    try:
        with pytest.raises(CycleBusy):
            SimpleWorkspaceLock(sdir, ws, "c-simple-2").acquire()
    finally:
        registry.release(token, status="stopped")


@pytest.mark.parametrize("raw", [
    json.dumps({"pid": 2**31 - 1, "process_start_time": "1", "cycle": "old", "created_at": "old"}),
    "{not json",
], ids=["dead-pid", "corrupt-data"])
def test_simple_stale_workspace_lock_is_recovered(tmp_path: Path, raw: str) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    lock_path = _lock_path(ws, sdir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(raw, encoding="utf-8")
    os.chmod(lock_path, 0o600)

    err = io.StringIO()
    srv = SidecarServer(
        _cfg(ws, sdir), stdin=io.StringIO(""), stdout=io.StringIO(), stderr=err,
        deps_factory=lambda _c, _cmd: Deps(
            model=_ScriptedModel([ModelReply(text=FINISH, input_tokens=1, output_tokens=1)]),
            approval_mode="careful"),
    )
    _start(srv, ws, "c-stale", "sess-stale")
    assert srv._worker is not None
    srv._worker.join(timeout=10)
    assert srv.state == "completed"
    assert "stale simple workspace lock recovered" in err.getvalue()
    assert not lock_path.exists()


def test_simple_lock_is_released_after_stop(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    entered = threading.Event()

    class SlowModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            entered.set()
            time.sleep(0.3)
            return ModelReply(text=FINISH, input_tokens=1, output_tokens=1)

    srv = SidecarServer(
        _cfg(ws, sdir), stdin=io.StringIO(""), stdout=io.StringIO(), stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=SlowModel(), approval_mode="careful"),
    )
    _start(srv, ws, "c-stop", "sess-stop")
    assert entered.wait(timeout=5)
    lock_path = _lock_path(ws, sdir)
    assert lock_path.is_file()
    srv.handle_command(json.dumps({"v": 1, "id": "stop", "cmd": "stop", "mode": "graceful", "reason": "user"}))
    assert srv._worker is not None
    srv._worker.join(timeout=10)
    assert srv.state in {"stopped", "completed"}
    assert not lock_path.exists()


def test_simple_snapshot_failure_does_not_fail_the_step(tmp_path: Path, monkeypatch) -> None:
    from sqwidix import snapshot as snapshot_module

    def fail(*_args, **_kwargs):
        raise OSError("snapshot boom")

    monkeypatch.setattr(snapshot_module, "create_snapshot", fail)
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    out = io.StringIO()
    srv = SidecarServer(
        _cfg(ws, sdir, "simple"),
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=_ScriptedModel([
            ModelReply(text=WRITE, input_tokens=1, output_tokens=1),
            ModelReply(text=FINISH, input_tokens=1, output_tokens=1),
        ]), approval_mode="careful"),
    )
    _start(srv, ws, "c-nosnap", "sess-nosnap")
    assert srv._worker is not None
    srv._worker.join(timeout=10)
    assert srv.state == "completed"
    assert srv.summary == "done"
    assert (ws / "app.py").read_text(encoding="utf-8") == "v=1\n"

    failures = [frame for frame in _frames(out)
                if frame.get("event") == "error" and frame.get("code") == "snapshot_failed"]
    assert failures, "a snapshot failure must be observable as snapshot_failed"
    assert all(frame.get("fatal") is False for frame in failures)


def test_simple_sidecar_resumes_after_a_crash_without_cycle_artifacts(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    cfg = _cfg(ws, sdir, "simple")

    class CrashModel:
        def __init__(self) -> None:
            self.calls = 0

        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            self.calls += 1
            if self.calls == 1:
                return ModelReply(text=WRITE, input_tokens=1, output_tokens=1)
            raise ModelError("crash fixture")

    first = SidecarServer(cfg, stdin=io.StringIO(""), stdout=io.StringIO(), stderr=io.StringIO(),
                          deps_factory=lambda _c, _cmd: Deps(model=CrashModel(), approval_mode="careful"))
    _start(first, ws, "c-resume", "sess-resume")
    assert first._worker is not None
    first._worker.join(timeout=10)
    assert first.state == "error"
    assert not _lock_path(ws, sdir).exists()
    checkpoint = json.loads((sdir / "sess-resume" / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint.get("finished") is False
    before = len(json.loads((sdir / "sess-resume" / "snapshots" / "index.json").read_text())["entries"])

    second = SidecarServer(cfg, stdin=io.StringIO(""), stdout=io.StringIO(), stderr=io.StringIO(),
                           deps_factory=lambda _c, _cmd: Deps(
                               model=_ScriptedModel([ModelReply(text=FINISH, input_tokens=1, output_tokens=1)]),
                               approval_mode="careful"))
    second.handle_command(json.dumps({
        "v": 1, "id": "resume", "cmd": "start", "cycle": "c-resume", "session": "sess-resume",
        "resume": True, "goal": "resume fixture", "role": "lead", "permission": "full",
        "workspace": str(ws), "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied", "usage_tracked": True,
    }))
    assert second._worker is not None
    second._worker.join(timeout=10)
    assert second.state == "completed"
    after = len(json.loads((sdir / "sess-resume" / "snapshots" / "index.json").read_text())["entries"])
    assert after >= before
    assert not (ws / ".harness" / "cycles" / "c-resume").exists()


def test_advanced_profile_keeps_cycle_artifacts(tmp_path: Path) -> None:
    ws, sdir = tmp_path / "ws", tmp_path / "sessions"
    ws.mkdir()
    (ws / "app.py").write_text("v=0\n", encoding="utf-8")
    srv = SidecarServer(
        _cfg(ws, sdir, "advanced"),
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=_ScriptedModel([
            ModelReply(text=WRITE, input_tokens=1, output_tokens=1),
            ModelReply(text=FINISH, input_tokens=1, output_tokens=1),
        ]), approval_mode="careful"),
    )
    _start(srv, ws, "c-advanced", "sess-advanced")
    assert srv._worker is not None
    srv._worker.join(timeout=10)
    assert srv.state == "completed"
    artifact = ws / ".harness" / "cycles" / "c-advanced"
    assert (artifact / "events.jsonl").is_file()
    assert (artifact / "manifest.json").is_file()
    assert (artifact / "writes.jsonl").is_file()
    assert not (sdir / "sess-advanced" / "snapshots").exists()
    assert not _lock_path(ws, sdir).exists()
