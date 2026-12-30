"""Local REPL accounting and command failures, without model/SSH/HTTP services."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.loop import Report
from sqwidix.model import ModelError
from sqwidix.session import SessionError
from sqwidix.tui import LocalOfflineSwarmdeckClient
from sqwidix.tui import chat_repl


def run_commands(cfg, deps, commands, **kwargs):
    commands = iter(commands)
    output = []
    kwargs.setdefault("blocking_turn", True)
    code = chat_repl.run_chat_repl(
        cfg, deps, input_fn=lambda _: next(commands), out_fn=output.append, **kwargs
    )
    return code, output


def statuses(output):
    return [line for line in output if line.startswith("сессия:")]


def report(sid, steps, usd, partial=False):
    return Report("synthetic result", partial, "model_error" if partial else "finish", steps, usd, sid)


def test_real_partial_run_and_resume_count_only_new_usage(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, model={"input_usd_per_mtok": 1_000_000.0})
    deps, _ = make_deps(
        FakeModel([act("wait_children"), ModelError("offline"), act("finish", summary="done")], tokens=(1, 0)),
        FakeBridge(),
    )
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: "session-one")

    code, output = run_commands(cfg, deps, [
        "task", "/status", "/resume session-one", "/status",
        "/resume session-one", "/status", "/exit",
    ], approval_mode="ultra")

    assert code == 0
    assert "[partial]" in next(line for line in output if line.startswith("итог:"))
    assert "шагов: 1 | расход: 1.0000 USD" in statuses(output)[0]
    assert "шагов: 2 | расход: 2.0000 USD" in statuses(output)[1]
    assert statuses(output)[1] == statuses(output)[2]
    assert any("ошибка сессии:" in line and "завершена штатно" in line for line in output)
    assert len(deps.model.calls) == 3


def test_two_sessions_repeated_partial_resume_and_clear_keep_contributions(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    ids = iter(["one", "two"])
    monkeypatch.setattr(chat_repl, "new_session_id", lambda: next(ids))
    monkeypatch.setattr(chat_repl, "run_task", lambda cfg, deps, task, sid: {
        "one": report("one", 2, 0.2, True), "two": report("two", 5, 0.5),
    }[sid])
    resumes = iter([
        report("one", 3, 0.3, True), report("one", 3, 0.3, True),
        report("two", 7, 0.7), report("one", 4, 0.4),
    ])

    def resume(cfg, deps, sid):
        result = next(resumes)
        assert sid == result.session
        return result

    monkeypatch.setattr(chat_repl, "resume_task", resume)
    code, output = run_commands(cfg, deps, [
        "first task", "second task", "/status",
        "/resume one", "/status", "/resume one", "/status",
        "/clear", "/status", "/resume two", "/status",
        "/resume one", "/status", "/exit",
    ], approval_mode="ultra")
    assert code == 0
    for line, steps, usd in zip(statuses(output), [7, 8, 8, 8, 10, 11], [0.7, 0.8, 0.8, 0.8, 1.0, 1.1], strict=True):
        assert f"шагов: {steps} | расход: {usd:.4f} USD" in line
    assert "сессия: нет" in statuses(output)[3]
    assert "сессия: two" in statuses(output)[4]
    resumed = [line for line in output if line.startswith("возобновлено")]
    assert "[partial]" in resumed[0] and "[partial]" in resumed[1]
    assert "[partial]" not in resumed[-1]


def test_initial_session_resume_and_failed_resume_preserve_totals(cfg, monkeypatch):
    deps, _ = make_deps(FakeModel([]), FakeBridge())

    def resume(cfg, deps, sid):
        if sid == "missing":
            raise SessionError("нет чекпоинта")
        return report(sid, 9, 0.9, True)

    monkeypatch.setattr(chat_repl, "resume_task", resume)
    code, output = run_commands(cfg, deps, [
        "/status", "/resume existing", "/status", "/resume missing", "/status",
        "/clear", "/resume existing", "/status", "/exit",
    ], initial_session_id="existing")
    assert code == 0
    assert "сессия: existing" in statuses(output)[0]
    assert "шагов: 0 | расход: 0.0000 USD" in statuses(output)[0]
    assert statuses(output)[1] == statuses(output)[2] == statuses(output)[3]
    assert "шагов: 9 | расход: 0.9000 USD" in statuses(output)[1]


@pytest.mark.parametrize("bad", ["../outside01", "/tmp/outside01", "a/b", ""])
def test_run_chat_repl_rejects_path_like_initial_session(cfg, bad):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(ValueError):
        chat_repl.run_chat_repl(
            cfg, deps, input_fn=lambda _prompt: "/exit", out_fn=lambda _line: None,
            initial_session_id=bad, blocking_turn=True,
        )


def test_run_chat_repl_rejects_symlink_initial_session(tmp_path):
    cfg = make_config(tmp_path)
    base = Path(cfg.session.dir)
    base.mkdir(parents=True)
    outside = tmp_path / "outside01"
    outside.mkdir()
    (base / "link01").symlink_to(outside, target_is_directory=True)
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    with pytest.raises(ValueError, match="небезопасный"):
        chat_repl.run_chat_repl(
            cfg, deps, input_fn=lambda _prompt: "/exit", out_fn=lambda _line: None,
            initial_session_id="link01", blocking_turn=True,
        )


def test_clear_keeps_history_reset_and_legacy_state_constructor(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    state = chat_repl.ChatReplState(cfg, deps, LocalOfflineSwarmdeckClient(cfg), "always", "one", 0.2, 2, ["task"])
    state.account_report(report("two", 3, 0.3))
    assert chat_repl._handle_slash(state, "/clear", lambda _: None) == (False, 0)
    assert state.active_session_id is None and state.history == []
    state.account_report(report("two", 4, 0.4))
    assert state.last_steps == 6 and state.last_usd == pytest.approx(0.6)
    assert state.approval_mode == "always"


@pytest.mark.parametrize("command,method", [
    ("/steer root.1 inspect", "steer_agent"), ("/preset pytest", "run_check_preset"),
])
@pytest.mark.parametrize("error", [RuntimeError("API unavailable"), ConnectionError("offline"), TimeoutError("timeout")])
def test_client_failure_accepts_next_command_and_retry(cfg, monkeypatch, command, method, error):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    client = LocalOfflineSwarmdeckClient(cfg)
    original = getattr(client, method)
    calls = []

    def fail_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise error
        return original(*args)

    monkeypatch.setattr(client, method, fail_once)
    code, output = run_commands(cfg, deps, [command, "/status", command, "/exit"], client=client)
    assert code == 0 and len(calls) == 2 and len(statuses(output)) == 1
    assert output[1] == f"ошибка {command.split()[0]}: {error}"
    assert calls[0] == calls[1]
    if method == "steer_agent":
        assert calls[0] == ("active", "root.1", "inspect")
        assert output[3] == "steer отправлен агенту root.1: inspect"
    else:
        assert calls[0] == ("local", "pytest")
        assert output[3] == "пресет pytest на сервере local: queued"
    assert deps.model.calls == []


def test_offline_steer_file_error_is_reported_and_loop_continues(cfg):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    session_dir = Path(cfg.session.dir) / "existing"
    (session_dir / "steer.jsonl").mkdir(parents=True)
    code, output = run_commands(cfg, deps, [
        "/steer root inspect", "/status", "/exit",
    ], initial_session_id="existing")
    assert code == 0 and len(statuses(output)) == 1
    assert output[1].startswith("ошибка /steer:")
    assert not any("steer отправлен" in line for line in output)


@pytest.mark.parametrize("command,method", [
    ("/steer root inspect", "steer_agent"), ("/preset pytest", "run_check_preset"),
])
@pytest.mark.parametrize("error", [KeyError("bad DTO"), TypeError("bad call"), ValueError("bug"), AssertionError("bug"), SystemExit(9)])
def test_programmer_and_system_errors_propagate(cfg, monkeypatch, command, method, error):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    client = LocalOfflineSwarmdeckClient(cfg)

    def fail(*args):
        raise error

    monkeypatch.setattr(client, method, fail)
    with pytest.raises(type(error)):
        run_commands(cfg, deps, [command], client=client)


@pytest.mark.parametrize("error,message", [(EOFError(), "выход."), (KeyboardInterrupt(), "прервано.")])
@pytest.mark.parametrize("source", ["input", "steer", "preset"])
def test_eof_and_keyboard_interrupt_exit_cleanly(cfg, monkeypatch, error, message, source):
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    client = LocalOfflineSwarmdeckClient(cfg)
    output = []

    def fail(*args):
        raise error

    input_fn = fail
    if source != "input":
        method = "steer_agent" if source == "steer" else "run_check_preset"
        command = "/steer root inspect" if source == "steer" else "/preset pytest"
        monkeypatch.setattr(client, method, fail)
        input_fn = lambda _: command
    assert chat_repl.run_chat_repl(
        cfg, deps, client=client, input_fn=input_fn, out_fn=output.append, blocking_turn=True
    ) == 0
    assert output[-1].strip() == message
    assert not any("отправлен" in line or "queued" in line for line in output)


def test_server_chat_detach_tolerates_thread_not_started_yet():
    """EOF/Ctrl-C may call detach() while attach() has constructed but not yet started the watcher."""
    import threading

    chat = chat_repl.ServerChat.__new__(chat_repl.ServerChat)
    chat._stop = threading.Event()
    chat._thread = threading.Thread(target=lambda: None, daemon=True)
    chat._lifecycle_lock = threading.RLock()
    chat.detach()
    assert chat._thread is None and chat._stop.is_set()


def test_server_chat_attach_detach_from_many_threads_never_raises():
    """attach()/detach() serialize the watcher lifecycle: no join of an unstarted thread, no lost watcher."""
    import threading

    chat = chat_repl.ServerChat.__new__(chat_repl.ServerChat)
    chat._stop = threading.Event()
    chat._thread = None
    chat._lifecycle_lock = threading.RLock()
    chat.task_id = None
    chat.logical = chat.physical = ""
    chat.question = None
    chat._watch = lambda *args: None

    errors: list[BaseException] = []

    def cycle(index):
        for step in range(40):
            try:
                chat.attach(f"task-{index}-{step}")
                chat.detach()
            except BaseException as exc:  # noqa: BLE001 — collect every race failure, assert below
                errors.append(exc)

    workers = [threading.Thread(target=cycle, args=(i,)) for i in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(30)
        assert not worker.is_alive()
    assert errors == []
    assert chat._thread is None and chat._stop.is_set()


def test_resume_uses_the_current_approval_mode_and_asks_for_confirmation(cfg, monkeypatch):
    """`/mode` is not a label: a RESUMED turn gets the same mode and a real confirm callback as a new turn."""
    deps, _ = make_deps(FakeModel([]), FakeBridge())
    seen = []

    def resume(_cfg, turn_deps, sid):
        seen.append((turn_deps.approval_mode, turn_deps.confirm))
        seen.append(turn_deps.confirm("write run.sh", "опасное действие"))
        return report(sid, 1, 0.1)

    monkeypatch.setattr(chat_repl, "resume_task", resume)
    code, output = run_commands(cfg, deps, ["/mode always", "/resume one", "да", "/exit"])

    assert code == 0 and seen[0][0] == "always" and callable(seen[0][1]) and seen[1] is True
    assert any("требуется подтверждение: write run.sh" in line for line in output)
    # the mode travels with the deps, not with the mutable state only
    assert deps.approval_mode == "ultra" and deps.confirm is None


def test_server_chat_detach_right_after_attach_does_not_join_an_unstarted_thread(cfg):
    """Closing the chat may race the watcher start; detach must never raise `cannot join thread before it is started`."""
    chat = chat_repl.ServerChat(cfg, object(), lambda _line: None, key_resolver=None, known_hosts_lines=None, runner=None)
    chat._watch = lambda _task, stop: stop.wait(2)
    for _ in range(20):
        chat.attach("00000000-0000-0000-0000-000000000103")
        chat.detach()
    assert chat._thread is None
