"""Non-blocking `sqwidix chat` talker REPL tests (`S133-09` / `PHASES.md §3.5`)."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_deps
from sqwidix.cli import main
from sqwidix.loop import Report
from sqwidix.steer_store import LocalSteerTransport
from sqwidix.tui import chat_repl
from sqwidix.tui.worker import WorkerController, WorkerTask


class CountingModel(FakeModel):
    def __init__(self, replies=()):
        super().__init__(list(replies))
        self.check_calls = 0

    def check(self) -> bool:
        self.check_calls += 1
        return True


def _drive_repl(inputs_and_hooks):
    """Return an `input_fn(prompt)` driven by a list of `(value | Exception | callable)` steps."""
    steps = iter(inputs_and_hooks)

    def input_fn(_prompt: str) -> str:
        item = next(steps)
        if callable(item) and not isinstance(item, BaseException):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return str(item)

    return input_fn


def test_prompt_returns_before_worker_completes_and_transitions_idle_running_idle(cfg, monkeypatch):
    model = CountingModel()
    deps, _ = make_deps(model, FakeBridge())
    started = threading.Event()
    release = threading.Event()
    seen_models = []
    seen_states_at_prompt = []

    def fake_run_task(effective_cfg, turn_deps, task, sid):
        # W045-09: the worker model is a usage-tap proxy over the same REPL model.
        seen_models.append((effective_cfg.model.model,
                            getattr(turn_deps.model, "__wrapped__", turn_deps.model) is deps.model))
        started.set()
        assert release.wait(timeout=5.0)
        return Report(f"done:{task}", False, "finish", 2, 0.01, sid, tokens_in=3, tokens_out=4)

    monkeypatch.setattr(chat_repl, "run_task", fake_run_task)
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "talker-s1")

    output: list[str] = []

    def step_status_while_running():
        assert started.wait(timeout=5.0)
        seen_states_at_prompt.append("prompt_reached_while_blocked")
        return "/status"

    def step_release_and_exit():
        release.set()
        # Wait briefly for worker output to be emitted before checking final /status
        deadline = threading.Event()
        for _ in range(100):
            if any(line.startswith("[worker] итог: done:build app") for line in output):
                break
            deadline.wait(0.02)
        return "/status"

    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl(["build app", step_status_while_running, step_release_and_exit, "/exit"]),
        out_fn=output.append,
        approval_mode="smart",
    )

    assert code == 0
    assert seen_states_at_prompt == ["prompt_reached_while_blocked"]
    assert seen_models == [(cfg.model.model, True)]
    assert model.check_calls == 1

    status_lines = [line for line in output if line.startswith("сессия:")]
    assert len(status_lines) == 2
    assert "worker: running" in status_lines[0]
    assert "worker_session: talker-s1" in status_lines[0]
    assert "elapsed:" in status_lines[0]
    assert "queue: 0/" in status_lines[0]
    assert "worker: idle" in status_lines[1]
    assert "last_summary: done:build app" in status_lines[1]
    assert any(line.startswith("[worker] итог: done:build app") for line in output)


def test_steer_writes_steer_store_passes_transport_and_rejects_empty_or_secret(cfg, monkeypatch):
    deps, _ = make_deps(CountingModel(), FakeBridge())
    started = threading.Event()
    release = threading.Event()
    captured_steers: list[str] = []

    def fake_run_task(_cfg, turn_deps, _task, sid):
        assert isinstance(turn_deps.steer, LocalSteerTransport)
        started.set()
        assert release.wait(timeout=5.0)
        captured_steers.extend(item.text for item in turn_deps.steer.fetch())
        return Report("steered ok", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", fake_run_task)
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "steer-s1")

    output: list[str] = []

    def wait_started(cmd: str):
        assert started.wait(timeout=5.0)
        return cmd

    def release_after():
        release.set()
        ev = threading.Event()
        for _ in range(100):
            if any("итог: steered ok" in line for line in output):
                break
            ev.wait(0.02)
        return "/steer too late"

    secret_token = "sk-" + "1234567890abcdef123456"
    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl([
            "/steer while idle",
            "run work",
            lambda: wait_started("/steer"),
            f"/steer {secret_token}",
            f"/steer focus on tests {secret_token}",
            release_after,
            "/exit",
        ]),
        out_fn=output.append,
        approval_mode="smart",
    )

    assert code == 0
    assert any("steer_unavailable" in line for line in output)
    assert any("пустой текст директивы" in line for line in output)
    assert any("пустой текст после фильтрации секретов" in line for line in output)
    assert any("steer отправлен (сессия steer-s1): focus on tests [секрет вырезан]" in line for line in output)
    assert secret_token not in "\n".join(output)
    assert captured_steers == ["focus on tests [секрет вырезан]"]
    steer_file = Path(cfg.session.dir) / "steer-s1" / "steer.jsonl"
    assert steer_file.is_file()
    raw = steer_file.read_text(encoding="utf-8")
    assert "focus on tests [секрет вырезан]" in raw
    assert secret_token not in raw
    assert output[-2].startswith("steer_unavailable")


def test_stop_worker_cancels_preserves_or_clears_queue_and_handles_timeout(cfg, monkeypatch):
    deps, _ = make_deps(CountingModel(), FakeBridge())
    started = threading.Event()
    can_exit = threading.Event()
    cancel_observed = []

    def cooperative_run_task(_cfg, turn_deps, _task, sid):
        started.set()
        while not (turn_deps.cancel.is_set and turn_deps.should_stop()):
            can_exit.wait(0.01)
        cancel_observed.append((turn_deps.cancel.is_set, turn_deps.should_stop()))
        return Report("stopped", True, "stopped", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", cooperative_run_task)
    ids = iter(["stop-s1", "queued-s2"])
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))

    output: list[str] = []
    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl([
            "first",
            lambda: (started.wait(5.0), "/queue second")[1],
            "/stop-worker",
            "/queue",
            "/stop-worker --clear",
            "/queue",
            "/exit",
        ]),
        out_fn=output.append,
        approval_mode="smart",
    )
    assert code == 0
    assert cancel_observed == [(True, True)]
    assert any("воркер остановлен" in line for line in output)
    assert any("queued-s2" in line and "second" in line for line in output)
    assert any("очередь пуста" in line for line in output)

    # Timeout path: mock short timeout so test finishes instantaneously
    block_forever = threading.Event()
    started2 = threading.Event()

    def stuck_run_task(_cfg, _turn_deps, _task, sid):
        started2.set()
        block_forever.wait(5.0)
        return Report("late", False, "finish", 1, 0.0, sid)

    ctrl = WorkerController(run_task_fn=stuck_run_task, out_fn=lambda _: None, stop_timeout=0.05)
    ok, _ = ctrl.submit(
        WorkerTask(session_id="stuck-1", task_text="stuck", effective_cfg=cfg, turn_deps=deps)
    )
    assert ok
    assert started2.wait(5.0)
    res = ctrl.stop(clear_queue=False)
    assert res.timed_out is True
    assert res.status == "stopping"
    assert "worker_stopping" in res.message
    assert ctrl.state == "stopping"
    block_forever.set()


def test_worker_exception_redacted_keeps_repl_alive_and_drains_queue(cfg, monkeypatch):
    deps, _ = make_deps(CountingModel(), FakeBridge())
    first_started = threading.Event()
    release_first = threading.Event()
    second_done = threading.Event()
    calls = []

    secret_token = "sk-" + "1234567890abcdef123456"

    def flaky_run_task(_cfg, _turn_deps, task, sid):
        calls.append(task)
        if task == "boom":
            first_started.set()
            assert release_first.wait(5.0)
            raise RuntimeError(f"boom {secret_token}")
        second_done.set()
        return Report("recovered", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", flaky_run_task)
    ids = iter(["err-s1", "ok-s2"])
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))

    output: list[str] = []

    def wait_and_exit():
        release_first.set()
        assert second_done.wait(5.0)
        ev = threading.Event()
        for _ in range(100):
            if any("итог: recovered" in line for line in output):
                break
            ev.wait(0.02)
        return "/status"

    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl([
            "boom",
            lambda: (first_started.wait(5.0), "/queue follow-up")[1],
            wait_and_exit,
            "/exit",
        ]),
        out_fn=output.append,
        approval_mode="smart",
    )

    assert code == 0
    assert calls == ["boom", "follow-up"]
    joined = "\n".join(output)
    assert "[worker] worker_error: RuntimeError" in joined
    assert "Traceback" not in joined
    assert secret_token not in joined
    assert "[worker] итог: recovered" in joined


def test_ctrl_c_semantics_running_vs_idle(cfg, monkeypatch):
    deps, _ = make_deps(CountingModel(), FakeBridge())
    started = threading.Event()
    release = threading.Event()
    cancel_seen = []

    def run_wait(_cfg, turn_deps, _task, sid):
        started.set()
        while not turn_deps.cancel.is_set:
            if release.wait(0.02):
                break
        cancel_seen.append(turn_deps.cancel.is_set)
        return Report("stopped", True, "stopped", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", run_wait)
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "ctrlc-s1")

    # 1st Ctrl-C while running stops worker without exiting; 2nd consecutive Ctrl-C exits saving session
    out1: list[str] = []
    code1 = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl([
            "long task",
            lambda: (started.wait(5.0), KeyboardInterrupt())[1],
            KeyboardInterrupt(),
        ]),
        out_fn=out1.append,
        approval_mode="smart",
    )
    release.set()
    assert code1 == 0
    assert cancel_seen == [True]
    assert any("остановка воркера; сессия ctrlc-s1 сохранена (/resume ctrlc-s1)." in line for line in out1)
    assert any("прервано; сессия ctrlc-s1 сохранена (/resume ctrlc-s1)." in line for line in out1)

    # When idle: Ctrl-C returns 0 with "\nпрервано."
    out2: list[str] = []
    code2 = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl([KeyboardInterrupt()]),
        out_fn=out2.append,
        approval_mode="smart",
    )
    assert code2 == 0
    assert out2[-1] == "\nпрервано."


def test_model_check_not_called_on_slash_commands_and_help_updated(cfg):
    model = CountingModel()
    deps, _ = make_deps(model, FakeBridge())
    output: list[str] = []

    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl(["/help", "/status", "/queue", "/steer hi", "/stop-worker", "/exit"]),
        out_fn=output.append,
        approval_mode="smart",
    )

    assert code == 0
    assert model.check_calls == 0
    help_text = next(line for line in output if "Доступные слэш-команды:" in line)
    for cmd in ("/queue", "/status", "/steer", "/stop-worker"):
        assert cmd in help_text
    assert any("worker: idle" in line for line in output)


def test_blocking_turn_cli_flag_and_queue_limit_validation(tmp_path: Path, capsys):
    work = tmp_path / "work"
    work.mkdir()
    cfg_path = tmp_path / "local.toml"
    cfg_path.write_text(f'[workspace]\nroot = "{work}"\n[session]\ndir = "{tmp_path}/sessions"\n', encoding="utf-8")
    deps, _ = make_deps(FakeModel([act("finish", summary="sync done")]), FakeBridge())

    # Invalid --queue-limit rejected with EXIT_USAGE (2)
    rc_bad = main(["chat", "--queue-limit", "9", "--config", str(cfg_path)], deps, input_fn=lambda _: "/exit")
    assert rc_bad == 2
    assert "--queue-limit" in capsys.readouterr().err

    # --blocking-turn runs synchronously
    cmds = iter(["sync task", "/status", "/exit"])
    rc_ok = main(["chat", "--mode", "ultra", "--blocking-turn", "--queue-limit", "4", "--config", str(cfg_path)], deps, input_fn=lambda _: next(cmds))
    assert rc_ok == 0
    out = capsys.readouterr().out
    assert "итог: sync done" in out
    assert "шагов: 1" in out


def test_careful_intake_runs_before_spawning_worker(cfg, monkeypatch):
    deps, _ = make_deps(CountingModel(), FakeBridge())
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "intake-talker")
    done = threading.Event()
    seen_tasks: list[str] = []

    def fake_run_task(_cfg, _deps, task, sid):
        seen_tasks.append(task)
        done.set()
        return Report("intake done", False, "finish", 1, 0.0, sid)

    monkeypatch.setattr(chat_repl, "run_task", fake_run_task)
    output: list[str] = []

    def wait_done_and_exit():
        assert done.wait(5.0)
        return "/exit"

    code = chat_repl.run_chat_repl(
        cfg,
        deps,
        input_fn=_drive_repl(["сделать API"] + ["ответ"] * 10 + ["y"] * 4 + [wait_done_and_exit]),
        out_fn=output.append,
        approval_mode="careful",
        intake_mode="careful",  # W045-02: intake is explicit, not implied by approval mode
    )
    assert code == 0
    assert len(seen_tasks) == 1
    assert "# Spec: сделать API" in seen_tasks[0]
