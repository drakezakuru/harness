"""P016: cancellation is a request until this attempt's actual workers have exited."""

import json
import threading

import pytest

from conftest import FakeBridge, FakeModel, act, make_config, make_deps
from sqwidix.background import BackgroundTasks
from sqwidix.execution import ToolExecutor, ToolTimeoutError
from sqwidix.loop import run_task
from sqwidix.stop import CancelToken
from sqwidix.tools import LocalPort


def test_stopped_receipt_waits_for_cancelled_background_to_exit(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    token = CancelToken()
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    workers, reports, errors = [], [], []
    read = LocalPort.read

    def slow_read(self, path, *args, **kwargs):
        if path != "slow.txt":
            return read(self, path, *args, **kwargs)
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return "discarded late result"

    monkeypatch.setattr(LocalPort, "read", slow_read)

    def second_turn(_messages):
        assert entered.wait(3)
        token.request("graceful")
        token.request("graceful")
        return act("finish", summary="must not finish")

    calls = [0]

    def script(messages):
        calls[0] += 1
        if calls[0] == 1:
            return json.dumps({"action": "run_background", "params": {"action": "read", "params": {"path": "slow.txt"}}})
        return second_turn(messages)

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), cancel=token, stop_after_model=True)

    def run():
        try:
            reports.append(run_task(cfg, deps, "read safely", "stop-background"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            returned.set()

    runner = threading.Thread(target=run)
    runner.start()
    try:
        assert entered.wait(3)
        assert not returned.wait(0.15), "terminal receipt was returned before background exit"
    finally:
        release.set()
        runner.join(5)
    assert not runner.is_alive() and not errors
    assert reports[0].stop_reason == "stopped" and reports[0].partial
    assert workers and all(not worker.is_alive() for worker in workers)
    rows = [json.loads(line) for line in (tmp_path / "sessions/stop-background/session.jsonl").read_text().splitlines()]
    completion = next(i for i, row in enumerate(rows) if row.get("kind") == "background_complete")
    terminal = next(i for i, row in enumerate(rows) if row.get("kind") == "report")
    assert completion < terminal
    assert not any(row.get("kind") == "background_stopped" for row in rows)
    assert "discarded late result" not in json.dumps(rows)


def test_stopped_receipt_waits_for_background_child_without_spawning_pending_work(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    token = CancelToken()
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    workers, reports, errors = [], [], []
    read = LocalPort.read

    def slow_read(self, path, *args, **kwargs):
        if path != "child-slow.txt":
            return read(self, path, *args, **kwargs)
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return "child tool exited"

    monkeypatch.setattr(LocalPort, "read", slow_read)

    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            workers.append(threading.current_thread())
            return act("read", path="child-slow.txt")
        if not entered.is_set():
            return act("spawn", role="researcher", goal="child fixture", background=True)
        token.request("graceful")
        token.request("graceful")
        return act("finish", summary="parent must wait")

    def after_spawn(event):
        if event["phase"] == "done" and event["action"] == "spawn":
            assert entered.wait(3)

    model = FakeModel(script)
    deps, _ = make_deps(model, FakeBridge(), cancel=token, stop_after_model=True, action_observer=after_spawn)

    def run():
        try:
            reports.append(run_task(cfg, deps, "parent fixture", "stop-child"))
        except BaseException as exc:
            errors.append(exc)
        finally:
            returned.set()

    runner = threading.Thread(target=run)
    runner.start()
    try:
        assert entered.wait(3)
        assert not returned.wait(0.15), "parent reported terminal while its child was still running"
    finally:
        release.set()
        runner.join(5)
    assert not errors and not runner.is_alive()
    assert reports[0].stop_reason == "stopped"
    assert workers and all(not worker.is_alive() for worker in workers)


@pytest.mark.parametrize("death", [SystemExit, KeyboardInterrupt])
def test_death_receipt_waits_for_this_attempt_background_worker(tmp_path, monkeypatch, death):
    cfg = make_config(tmp_path)
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    workers, errors = [], []
    read = LocalPort.read

    def slow_read(self, path, *args, **kwargs):
        if path != "death-slow.txt":
            return read(self, path, *args, **kwargs)
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return "discard this result"

    monkeypatch.setattr(LocalPort, "read", slow_read)
    calls = [0]

    def script(_messages):
        calls[0] += 1
        if calls[0] == 1:
            return json.dumps({"action": "run_background", "params": {
                "action": "read", "params": {"path": "death-slow.txt"},
            }})
        assert entered.wait(3)
        raise death("synthetic death")

    deps, _ = make_deps(FakeModel(script), FakeBridge())

    def run():
        try:
            run_task(cfg, deps, "death fixture", "death")
        except BaseException as exc:
            errors.append(exc)
        finally:
            returned.set()

    runner = threading.Thread(target=run)
    runner.start()
    try:
        assert entered.wait(3)
        assert not returned.wait(0.15), "death path acknowledged before owned worker exit"
        journal = tmp_path / "sessions/death/session.jsonl"
        rows = [json.loads(line) for line in journal.read_text().splitlines()]
        assert not any(row.get("kind") == "report" and row.get("stop_reason") == "died" for row in rows)
    finally:
        release.set()
        runner.join(5)
    assert not runner.is_alive() and len(errors) == 1 and isinstance(errors[0], death)
    assert workers and all(not worker.is_alive() for worker in workers)
    rows = [json.loads(line) for line in journal.read_text().splitlines()]
    assert any(row.get("kind") == "report" and row.get("stop_reason") == "died" for row in rows)
    assert "discard this result" not in json.dumps(rows)


@pytest.mark.parametrize("stop", [False, True])
def test_terminal_join_does_not_start_a_real_pending_child(tmp_path, stop):
    cfg = make_config(tmp_path)
    token = CancelToken()
    child_calls = []

    def script(messages):
        if "ролью researcher" in messages[0]["content"]:
            child_calls.append(messages)
            return act("finish", summary="must not start pending child")
        if not any(message.get("role") == "assistant" for message in messages):
            return act("spawn", role="researcher", goal="pending child", background=False)
        if stop:
            token.request("graceful")
        return act("finish", summary="parent finished")

    deps, _ = make_deps(FakeModel(script), FakeBridge(), cancel=token, stop_after_model=True)
    report = run_task(cfg, deps, "pending child fixture", "pending-child")
    assert report.stop_reason == ("stopped" if stop else "finish")
    assert child_calls == []
    saved = json.loads((tmp_path / "sessions/pending-child/checkpoint.json").read_text())
    assert saved["children"]["queue"], "the fixture must really have an unstarted queued assignment"


def test_terminal_drain_never_holds_the_shared_model_turn_lock(tmp_path):
    from sqwidix.loop import _build
    from sqwidix.model import ModelError
    from sqwidix.session import Session

    cfg = make_config(tmp_path)
    session = Session(tmp_path / "sessions", "drain-lock").create()
    deps, _ = make_deps(FakeModel([ModelError("synthetic provider refusal")]), FakeBridge())
    loop = _build(cfg, deps, session)
    loop.goal = "model lock fixture"
    observed = []
    close = loop._tools.close

    def checked_close():
        observed.append(loop.s.budget.model_turn.locked())
        close()

    loop._tools.close = checked_close
    assert loop.run().stop_reason == "model_error"
    assert observed == [False], "terminal joins can deadlock children waiting for the model lock"


def test_background_task_identity_is_scoped_to_its_owner():
    release = threading.Event()
    owners = [BackgroundTasks(), BackgroundTasks()]
    try:
        old = owners[0].start("read", {}, lambda: release.wait(3) or "old")
        current = owners[1].start("read", {}, lambda: release.wait(3) or "current")
        assert old != current
        assert owners[1].stop(old) == "missing"
        assert owners[1].running() == [current]
    finally:
        release.set()
        for owner in owners:
            owner.drain(join_s=3)


def test_tool_executor_close_waits_for_abandoned_call_and_reaps_idle_lane():
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    workers, errors = [], []
    executor = ToolExecutor()

    def slow():
        workers.append(threading.current_thread())
        entered.set()
        assert release.wait(5)
        return "late"

    with pytest.raises(ToolTimeoutError):
        executor.call(slow, action="browser_open", timeout_s=0.03)
    assert entered.is_set()

    def close():
        try:
            executor.close()
        except BaseException as exc:
            errors.append(exc)
        finally:
            closed.set()

    closer = threading.Thread(target=close)
    closer.start()
    try:
        assert not closed.wait(0.1)
    finally:
        release.set()
        closer.join(3)
    assert not errors and closed.is_set()
    assert workers and all(not worker.is_alive() for worker in workers)
    executor.close()
    with pytest.raises(RuntimeError, match="closed"):
        executor.call(lambda: "must not start", action="read", timeout_s=1)
