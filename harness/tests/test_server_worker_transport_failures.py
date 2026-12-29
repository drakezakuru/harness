"""Отказы транспорта очереди, кроме LeaseLost, тоже fail-closed: попытка уходит в сверку (lost).

Сеть/БД/таймаут при heartbeat, опросе отмены или `complete` не доказывают активность lease. Worker обязан
остановить исполнителя, не отправлять фиктивный complete/cancel ack и не оставлять опубликованный результат
на диске. Очередь — та же фейковая, что и в `test_server_worker.py`; исполнение — настоящий
`harness.server_runtime.run_server_task` с детерминированным chat-мостом.
"""

from __future__ import annotations

import threading

from test_server_worker import (
    FakeQueue,
    GatedChat,
    finish_action,
    join,
    make_assignment,
    make_worker,
    published_input,
    run_threaded,
    wait_for,
    write_action,
)


def test_heartbeat_transport_failure_stops_as_lost(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)
    queue = FakeQueue([a])
    heartbeat_failed = threading.Event()

    def fail_beat(q, assignment):
        # Первый beat может опередить вход чата в блокировку (heartbeat_every=0.02):
        # до entered beat остаётся здоровым; после entered фиксируем отказ и
        # поднимаем его до снятия гейта, иначе исполнитель успеет завершиться
        # без heartbeat-отказа (wait на len(beats)>=1 пропускал pre-entry beat).
        if not chat.entered.is_set():
            return
        heartbeat_failed.set()
        raise RuntimeError("транспорт очереди недоступен")

    queue.on_beat = fail_beat
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        assert chat.entered.wait(10)
        assert heartbeat_failed.wait(10), "отказ heartbeat не доставлен после входа в чат"
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions and not queue.acks
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


def test_cancel_poll_transport_failure_stops_as_lost(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action(), finish_action()], block_on=1)

    class BrokenCancel(FakeQueue):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.cancel_polls = 0

        def cancel_requested(self, assignment):
            self.cancel_polls += 1
            raise RuntimeError("опрос отмены недоступен")

    queue = BrokenCancel([a])
    worker = make_worker(tmp_path, queue, chat=chat, heartbeat_every=0.02)
    thread, box = run_threaded(worker)
    try:
        # Опрос отмены может отказать раньше, чем исполнитель дойдёт до модели: ждём именно опрос.
        wait_for(lambda: queue.cancel_polls >= 1)
    finally:
        chat.release.set()
    view = join(thread, box)
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions and not queue.acks


def test_complete_transport_failure_is_lost_and_cleans_result(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(input_root=root, input_manifest=manifest, input_digest=digest)

    class BrokenComplete(FakeQueue):
        def complete(self, assignment, result):
            raise OSError("транспорт очереди недоступен")

    queue = BrokenComplete([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    view = worker.run_once()
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


def test_publish_events_transport_failure_is_lost_and_cleans_result(tmp_path):
    root, manifest, digest = published_input(tmp_path, {"a.txt": "вход\n"})
    a = make_assignment(input_root=root, input_manifest=manifest, input_digest=digest)

    class BrokenEvents(FakeQueue):
        def publish_events(self, assignment, records):
            raise RuntimeError("поток событий недоступен")

    queue = BrokenEvents([a])
    worker = make_worker(tmp_path, queue, chat=GatedChat([write_action(), finish_action()]))
    view = worker.run_once()
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions
    assert not (tmp_path / "runs" / a.task_id / "attempt-1" / "result").exists()


def test_cancel_ack_transport_failure_is_lost(tmp_path):
    a = make_assignment()
    chat = GatedChat([write_action()], block_on=1)  # второго вызова быть не должно: цикл остановится

    class BrokenAck(FakeQueue):
        def cancel_ack(self, assignment):
            raise OSError("транспорт очереди недоступен")

    queue = BrokenAck([a])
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
    assert view["state"] == "lost" and view["result"] is None
    assert not queue.completions and not queue.acks
    assert chat.calls == 1