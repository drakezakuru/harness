"""Серверный worker-адаптер (этап C плана 04): claim -> harness runtime -> heartbeat -> результат/отмена.

Очередь — фейковая (FakeQueue), но говорит по контракту backend: fencing по run/lease, expiry, отзыв,
идемпотентные complete/cancel_ack. Исполнение — настоящий harness.server_runtime.run_server_task с
детерминированным chat-мостом и настоящие subprocess-пресеты проверок; без сети, ключей и денег.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

import pytest

from dontdo.guards.base import GuardViolation
from sqwidix.check_presets import CheckResult, plan_for, run_preset
from sqwidix.server_model import ServerChatReply
from sqwidix.server_runtime import tree_manifest
from sqwidix.worker_adapter import (
    LeaseLost,
    ServerWorker,
    TaskResult,
    WorkerAssignment,
    WorkerError,
)
from sqwidix.workspace_manifest import canonical_bytes, digest_of_bytes

OWNER = "00000000-0000-0000-0000-000000000001"
SERVER = "00000000-0000-0000-0000-000000000002"


def write_action(path: str = "out.txt", content: str = "готово") -> str:
    return json.dumps({"action": "write", "params": {"path": path, "content": content}}, ensure_ascii=False)


def finish_action(summary: str = "задача выполнена") -> str:
    return json.dumps({"action": "finish", "params": {"summary": summary}}, ensure_ascii=False)


class GatedChat:
    """Детерминированный chat-мост: сценарий ответов; вызов `block_on` ждёт снятия гейта тестом."""

    def __init__(self, actions: list[str], block_on: int = 0) -> None:
        self.actions, self.block_on = actions, block_on
        self.calls = 0
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self, messages: list[dict[str, str]]) -> ServerChatReply:
        self.calls += 1
        if self.calls == self.block_on:
            self.entered.set()
            if not self.release.wait(10):
                raise AssertionError("гейт модели не снят")
        if self.calls > len(self.actions):
            raise AssertionError("лишний вызов модели")
        return ServerChatReply(self.actions[self.calls - 1], 10, 20)


class FakeQueue:
    """Фейковая очередь с контрактом backend: lease/expiry/отзыв, дубли, идемпотентные итоги."""

    def __init__(self, assignments=(), *, lease_ttl: float = 60.0, clock=time.monotonic) -> None:
        self.pending = list(assignments)
        self.clock, self.lease_ttl = clock, lease_ttl
        self.active: dict[str, float] = {}
        self.revoked: set[str] = set()
        self.cancel: set[str] = set()
        self.beats: list[str] = []
        self.events: list[dict] = []
        self.completions: dict[str, object] = {}
        self.acks: list[str] = []
        self.on_beat = None

    def claim(self):
        if not self.pending:
            return None
        a = self.pending.pop(0)
        self.active[a.run_id] = a.expires_at
        return a

    def _live(self, a):
        expires = self.active.get(a.run_id)
        if expires is None or a.run_id in self.revoked:
            raise LeaseLost("stale_run")
        if expires <= self.clock():
            del self.active[a.run_id]
            raise LeaseLost("expired")

    def heartbeat(self, a):
        self._live(a)
        self.beats.append(a.run_id)
        if self.on_beat is not None:
            self.on_beat(self, a)
        self._live(a)
        self.active[a.run_id] = self.clock() + self.lease_ttl
        return self.active[a.run_id]

    def cancel_requested(self, a):
        self._live(a)
        return a.run_id in self.cancel

    def publish_events(self, a, records):
        self._live(a)
        self.events.extend(records)

    def complete(self, a, result):
        self._live(a)
        if a.run_id in self.completions:
            return
        self.completions[a.run_id] = result
        del self.active[a.run_id]

    def cancel_ack(self, a):
        self._live(a)
        if a.run_id in self.acks:
            return
        self.acks.append(a.run_id)
        del self.active[a.run_id]


def make_assignment(**kw) -> WorkerAssignment:
    base = dict(owner_id=OWNER, server_id=SERVER, task_id=str(uuid.uuid4()), run_id=str(uuid.uuid4()),
                session_id=str(uuid.uuid4()), lease_id=str(uuid.uuid4()), attempt_no=1, run_epoch=1,
                expires_at=time.monotonic() + 60.0, goal="синтетическая задача", role="coder")
    base.update(kw)
    return WorkerAssignment(**base)


def published_input(tmp_path: Path, files: dict[str, str]):
    root = tmp_path / "published"
    root.mkdir(parents=True)
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    manifest = tree_manifest(root)
    return str(root), manifest, digest_of_bytes(canonical_bytes(manifest))


def make_worker(tmp_path: Path, queue: FakeQueue, chat=None, **kw) -> ServerWorker:
    kw.setdefault("allow_write", True)
    kw.setdefault("confirm", lambda *_: True)
    return ServerWorker(queue, owner_id=OWNER, server_id=SERVER, runs_root=tmp_path / "runs", chat=chat, **kw)


def run_threaded(worker: ServerWorker):
    box: dict = {}

    def target():
        try:
            box["view"] = worker.run_once()
        except BaseException as exc:  # noqa: BLE001 — тест забирает исход потока
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, box


def wait_for(predicate, timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("условие не выполнено за отведённое время")


def join(thread, box):
    thread.join(15)
    assert not thread.is_alive(), "worker не завершился"
    if "error" in box:
        raise box["error"]
    return box["view"]


# ---- назначение: валидация и fencing ---------------------------------------------------------------------------------


def test_assignment_validation_fail_closed():
    with pytest.raises(WorkerError):
        make_assignment(owner_id="not-a-uuid")
    with pytest.raises(WorkerError):
        make_assignment(attempt_no=0)
    with pytest.raises(WorkerError):
        make_assignment(run_epoch=-1)
    with pytest.raises(WorkerError):
        make_assignment(expires_at=float("inf"))
    with pytest.raises(WorkerError):
        make_assignment(goal="   ")
    with pytest.raises(WorkerError):
        make_assignment(role="lead")
    with pytest.raises(WorkerError):
        make_assignment(kind="deploy")
    with pytest.raises(WorkerError):
        make_assignment(input_root="/srv/published")  # без манифеста и digest
    with pytest.raises(GuardViolation):
        make_assignment(kind="check", preset="rm -rf")
    with pytest.raises(GuardViolation):
        make_assignment(kind="check", preset="pytest", deadline_s=0)


def test_empty_queue_returns_none(tmp_path):
    worker = make_worker(tmp_path, FakeQueue())
    assert worker.run_once() is None
    assert worker.drain() == []


def test_owner_or_server_mismatch_rejected_before_files(tmp_path):
    for field in ("owner_id", "server_id"):
        a = make_assignment(**{field: "00000000-0000-0000-0000-000000000099"})
        worker = make_worker(tmp_path, FakeQueue([a]), chat=GatedChat([]))
        with pytest.raises(WorkerError, match="owner or server mismatch"):
            worker.run_once()
        assert not (tmp_path / "runs").exists()


def test_expired_assignment_never_executes(tmp_path):
    a = make_assignment(expires_at=time.monotonic() - 1)
    chat = GatedChat([write_action(), finish_action()])
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat)
    with pytest.raises(WorkerError, match="expired assignment"):
        worker.run_once()
    assert chat.calls == 0 and not queue.completions
    assert not (tmp_path / "runs").exists()


def test_existing_attempt_directory_rejected(tmp_path):
    a = make_assignment()
    run_dir = tmp_path / "runs" / a.task_id / f"attempt-{a.attempt_no}"
    run_dir.mkdir(parents=True)
    worker = make_worker(tmp_path, FakeQueue([a]), chat=GatedChat([]))
    with pytest.raises(WorkerError, match="attempt directory already exists"):
        worker.run_once()


# ---- полный цикл задачи ----------------------------------------------------------------------------------------------


def test_claim_execute_complete_roundtrip_with_input_revision(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(input_root=root, input_manifest=manifest, input_digest=digest)
    chat = GatedChat([write_action(), finish_action()])
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat)
    view = worker.run_once()
    assert view["state"] == "completed"
    result = queue.completions[a.run_id]
    assert isinstance(result, TaskResult)
    assert result.outcome == "completed" and result.stop_reason == "finish"
    assert result.summary == "задача выполнена" and result.steps >= 2
    assert result.model_calls == 2 and result.unknown_usage_calls == 0
    assert [e.path for e in result.files] == ["out.txt"]
    assert result.deleted == ()
    run_dir = tmp_path / "runs" / a.task_id / "attempt-1"
    published = run_dir / "result" / "out.txt"
    assert published.read_text(encoding="utf-8") == "готово"
    assert result.digest == digest_of_bytes(canonical_bytes(tree_manifest(run_dir / "result")))
    assert (run_dir / "work" / "a.txt").read_text(encoding="utf-8") == "вход\n"
    assert (run_dir / "session" / a.session_id / "session.jsonl").is_file()
    kinds = [e["kind"] for e in queue.events]
    assert "agent_started" in kinds and "report" in kinds


def test_task_without_input_binding_publishes_report_only(tmp_path):
    a = make_assignment()
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    view = worker.run_once()
    assert view["state"] == "completed"
    result = queue.completions[a.run_id]
    assert result.files == () and result.digest == ""
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


def test_lifecycle_events_carry_no_tool_bodies_or_goals(tmp_path):
    a = make_assignment(goal="секретная цель задачи")
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    worker.run_once()
    assert queue.events
    allowed = {"kind", "agent", "parent", "role", "depth", "partial", "stop_reason"}
    for event in queue.events:
        assert event["kind"] in ("agent_started", "report")
        assert set(event) <= allowed
        assert "секретная цель" not in json.dumps(event, ensure_ascii=False)


def test_duplicate_assignment_returns_receipt_without_second_execution(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()])
    queue = FakeQueue([a, a])
    worker = make_worker(tmp_path, queue, chat=chat)
    views = worker.drain()
    assert len(views) == 2 and views[0] == views[1]
    assert chat.calls == 2  # ровно один прогон: write + finish
    assert len(queue.completions) == 1


def test_same_run_with_different_body_is_conflict(tmp_path):
    a = make_assignment()
    queue = FakeQueue([a, make_assignment(run_id=a.run_id, goal="другая цель")])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    worker.run_once()
    with pytest.raises(WorkerError, match="conflicting assignment"):
        worker.run_once()


def test_input_digest_mismatch_fails_before_model_call(tmp_path):
    root, manifest, _ = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(input_root=root, input_manifest=manifest, input_digest="0" * 64)
    chat = GatedChat([write_action(), finish_action()])
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat)
    view = worker.run_once()
    assert view["state"] == "failed"
    assert chat.calls == 0
    result = queue.completions[a.run_id]
    assert result.outcome == "failed" and result.stop_reason == "not_started"
    assert not (tmp_path / "runs" / a.task_id / "attempt-1").exists()


def test_model_error_is_failed_not_completed(tmp_path):
    a = make_assignment()
    queue = FakeQueue([a])

    def broken_chat(messages):
        raise RuntimeError("шлюз недоступен")

    worker = make_worker(tmp_path, queue, chat=broken_chat)
    view = worker.run_once()
    assert view["state"] == "failed"
    assert queue.completions[a.run_id].outcome == "failed"


# ---- heartbeat -------------------------------------------------------------------------------------------------------


def test_heartbeat_extends_lease_during_long_execution(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    queue = FakeQueue([a], lease_ttl=0.2)
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        wait_for(lambda: len(queue.beats) >= 3)
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "completed"
    assert len(queue.beats) >= 3
    assert a.run_id in queue.completions


def test_lease_expiry_gives_lost_not_cancel_ack(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    # Пока модель не вызвана, аренда длинная: иначе гонка старта executor-потока
    # (heartbeat_every > lease_ttl) истекает lease до первого вызова модели.
    queue = FakeQueue([a], lease_ttl=60.0)
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        queue.lease_ttl = 0.005  # истечение после входа в модель, через настоящий heartbeat/_live
        wait_for(lambda: a.run_id not in queue.active)
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions and not queue.acks


def test_revoked_lease_stops_without_complete_or_ack(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    queue = FakeQueue([a])
    lease_revoked = threading.Event()

    def revoke_on_beat(q, assignment):
        # Первый beat может опередить вход чата в блокировку (heartbeat_every=0.02):
        # до entered не отзываем; после entered фиксируем отзыв до снятия гейта,
        # иначе исполнитель успеет завершиться без отказа lease.
        if not chat.entered.is_set():
            return
        q.revoked.add(assignment.run_id)
        lease_revoked.set()

    queue.on_beat = revoke_on_beat
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        assert lease_revoked.wait(10), "отзыв lease не доставлен после входа в модель"
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions and not queue.acks
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


def test_complete_rejected_after_exit_cleans_published_result(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(input_root=root, input_manifest=manifest, input_digest=digest)

    class RejectComplete(FakeQueue):
        def complete(self, assignment, result):
            raise LeaseLost("stale_run")

    queue = RejectComplete([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    view = worker.run_once()
    assert view["state"] == "lost"
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


# ---- отмена ----------------------------------------------------------------------------------------------------------


def test_cancel_acks_only_after_executor_exit_and_never_completes(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action()], block_on=1)  # второго вызова быть не должно: цикл остановится
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        beats_before = len(queue.beats)
        queue.cancel.add(a.run_id)
        wait_for(lambda: len(queue.beats) >= beats_before + 2)
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "cancelled"
    assert queue.acks == [a.run_id]
    assert not queue.completions
    assert chat.calls == 1


def test_late_success_after_cancel_is_not_published(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=2)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        queue.cancel.add(a.run_id)
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "cancelled"
    assert queue.acks == [a.run_id] and not queue.completions


# ---- пресеты проверок ------------------------------------------------------------------------------------------------


def test_check_preset_pytest_completed_and_failed(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"test_ok.py": "def test_ok():\n    assert True\n"})
    a = make_assignment(kind="check", preset="pytest", input_root=root, input_manifest=manifest, input_digest=digest)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue)
    view = worker.run_once()
    assert view["state"] == "completed"
    result = queue.completions[a.run_id]
    assert isinstance(result, CheckResult)
    assert result.status == "completed" and result.exit_status == 0 and result.error_code is None

    root2, manifest2, digest2 = published_input(tmp_path / "bad", {"test_bad.py": "def test_bad():\n    assert False\n"})
    b = make_assignment(kind="check", preset="pytest", input_root=root2, input_manifest=manifest2, input_digest=digest2)
    queue2 = FakeQueue([b])
    view2 = make_worker(tmp_path / "bad", queue2).run_once()
    assert view2["state"] == "failed"
    result2 = queue2.completions[b.run_id]
    assert result2.status == "failed" and result2.error_code == "exit_nonzero" and result2.exit_status != 0


def test_check_preset_deadline_exceeded_kills_process_group(tmp_path):
    root, manifest, digest = published_input(
        tmp_path, {"test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"})
    a = make_assignment(kind="check", preset="pytest", deadline_s=1,
                        input_root=root, input_manifest=manifest, input_digest=digest)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue)
    started = time.monotonic()
    view = worker.run_once()
    assert time.monotonic() - started < 30
    assert view["state"] == "failed"
    result = queue.completions[a.run_id]
    assert result.error_code == "deadline_exceeded" and result.timed_out


def test_check_preset_cancel_acks_after_process_exit(tmp_path):
    root, manifest, digest = published_input(
        tmp_path, {"test_slow.py": "import time\n\ndef test_slow():\n    time.sleep(60)\n"})
    a = make_assignment(kind="check", preset="pytest", deadline_s=60,
                        input_root=root, input_manifest=manifest, input_digest=digest)
    queue = FakeQueue([a])
    worker = make_worker(tmp_path, queue, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    wait_for(lambda: len(queue.beats) >= 2)
    queue.cancel.add(a.run_id)
    view = join(thread, box)
    assert view["state"] == "cancelled"
    assert queue.acks == [a.run_id] and not queue.completions


def test_check_preset_git_status_on_input_copy(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(kind="check", preset="git-status", input_root=root, input_manifest=manifest, input_digest=digest)
    queue = FakeQueue([a])
    view = make_worker(tmp_path, queue).run_once()
    assert view["state"] == "completed"
    assert queue.completions[a.run_id].exit_status == 0


def test_check_unavailable_without_tests(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(kind="check", preset="pytest", input_root=root, input_manifest=manifest, input_digest=digest)
    queue = FakeQueue([a])
    view = make_worker(tmp_path, queue).run_once()
    assert view["state"] == "unavailable"
    assert queue.completions[a.run_id].error_code == "no_tests"


def test_plan_for_rejects_unknown_preset_and_inline_code(tmp_path):
    with pytest.raises(GuardViolation):
        plan_for("shell", tmp_path)
    assert plan_for("git-status", tmp_path).argv[:2] == ["git", "status"]
    result = run_preset("pytest", tmp_path, deadline_s=5)
    assert result.status == "unavailable" and result.error_code == "no_tests"
