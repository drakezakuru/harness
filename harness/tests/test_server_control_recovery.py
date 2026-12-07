"""B3 control: указания владельца (apply-ACK после чекпоинта), события журнала с стабильным seq, остановка и курсор клиента.

Транспорт указаний — in-memory имитация сервера; файлы и чекпоинты настоящие (tmp_path).
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from sqwidix.loop import SteerItem
from sqwidix.owner_client import HttpSwarmdeckClient, OwnerClientError
from sqwidix.server_model import ServerChatReply
from sqwidix.server_runtime import run_server_task


def act(name, **params):
    return json.dumps({"action": name, "params": params}, ensure_ascii=False)


class Chat:
    def __init__(self, items):
        self.items, self.calls = list(items), []

    def __call__(self, messages):
        self.calls.append([dict(m) for m in messages])
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return ServerChatReply(item, 1, 1)


class Steer:
    """Имитация сервера: `fetch` доставляет не применённые, `applied` ставит ACK; можно ронять по сценарию."""

    def __init__(self, items=(), *, fail_ack=0):
        self.pending = list(items)
        self.applied_ids: list[str] = []
        self.fetches = 0
        self.fail_ack = fail_ack
        self.ack_calls = 0

    def fetch(self):
        self.fetches += 1
        return tuple(i for i in self.pending if i.override_id not in self.applied_ids)

    def applied(self, ids):
        self.ack_calls += 1
        if self.fail_ack:
            self.fail_ack -= 1
            raise RuntimeError("сеть пропала")
        self.applied_ids.extend(i for i in ids if i not in self.applied_ids)


def run(tmp_path, chat, **kw):
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    kw.setdefault("allow_write", True)
    kw.setdefault("confirm", lambda *_: True)
    return run_server_task(goal="цель", role="coder", workdir=work, session_dir=tmp_path / "sessions", session_id="s1",
                           chat=chat, **kw)


def checkpoint(tmp_path):
    return json.loads((tmp_path / "sessions" / "s1" / "checkpoint.json").read_text(encoding="utf-8"))


S1, S2 = "00000000-0000-0000-0000-0000000000a1", "00000000-0000-0000-0000-0000000000a2"


def test_steer_enters_messages_once_and_ack_follows_checkpoint(tmp_path):
    steer = Steer([SteerItem(S1, "steer", "не трогай README")])
    chat = Chat([act("write", path="a.txt", content="1"), act("finish", summary="ok")])
    report = run(tmp_path, chat, steer=steer)
    assert report.stop_reason == "finish"
    first = json.dumps(chat.calls[0], ensure_ascii=False)
    assert "[УКАЗАНИЯ ВЛАДЕЛЬЦА]" in first and "не трогай README" in first
    assert json.dumps(chat.calls[1], ensure_ascii=False).count("не трогай README") == 1  # повторная выдача не дублирует
    assert steer.applied_ids == [S1]
    assert S1 in checkpoint(tmp_path)["applied_steers"]


def test_goal_override_replaces_goal_in_checkpoint(tmp_path):
    steer = Steer([SteerItem(S1, "goal", "новая цель")])
    run(tmp_path, Chat([act("finish", summary="ok")]), steer=steer)
    assert checkpoint(tmp_path)["goal"] == "новая цель"


def test_ack_is_sent_only_after_the_checkpoint_holds_the_application(tmp_path):
    seen = {}

    class Probe(Steer):
        def applied(self, ids):
            seen["cp"] = checkpoint(tmp_path)["applied_steers"]  # в момент ACK чекпоинт уже записан
            super().applied(ids)

    steer = Probe([SteerItem(S1, "steer", "a")])
    run(tmp_path, Chat([act("finish", summary="ok")]), steer=steer)
    assert seen["cp"] == [S1]


def test_crash_after_application_before_ack_does_not_reapply_and_repeats_ack(tmp_path):
    steer = Steer([SteerItem(S1, "steer", "делай X")], fail_ack=1000)
    crash = RuntimeError("процесс упал")
    chat = Chat([act("write", path="a.txt", content="1"), crash])
    report = run(tmp_path, chat, steer=steer)  # падение chat → отчёт crash/partial, чекпоинт есть
    assert report.partial and steer.applied_ids == []
    cp = checkpoint(tmp_path)
    assert cp["applied_steers"] == [S1] and cp["unacked_steers"] == [S1]
    steer2 = Steer([SteerItem(S1, "steer", "делай X")])  # новая попытка: сервер указание не считает применённым
    chat2 = Chat([act("finish", summary="ok")])
    report2 = run(tmp_path, chat2, steer=steer2, resume=True)
    assert report2.stop_reason == "finish"
    assert json.dumps(chat2.calls[0], ensure_ascii=False).count("делай X") == 1  # из чекпоинта; второй вставки нет
    assert steer2.applied_ids == [S1]  # ACK повторён ровно для того же указания, текст не вставлен второй раз


def test_application_never_checkpointed_means_the_steer_is_delivered_and_applied_again(tmp_path):
    """Новая сессия без чекпоинта прежней попытки: сервер указание не считал применённым и отдаёт его снова."""
    steer = Steer([SteerItem(S1, "steer", "один")])
    chat = Chat([act("finish", summary="ok")])
    run(tmp_path / "fresh", chat, steer=steer)
    assert "один" in json.dumps(chat.calls[0], ensure_ascii=False) and steer.applied_ids == [S1]


def test_fetch_failure_does_not_break_the_step_and_is_retried(tmp_path):
    class Flaky(Steer):
        def fetch(self):
            self.fetches += 1
            if self.fetches == 1:
                raise OSError("сеть")
            return tuple(self.pending)

    steer = Flaky([SteerItem(S1, "steer", "потом")])
    chat = Chat([act("write", path="a.txt", content="1"), act("finish", summary="ok")])
    report = run(tmp_path, chat, steer=steer)
    assert report.stop_reason == "finish" and steer.applied_ids == [S1]
    assert "потом" not in json.dumps(chat.calls[0], ensure_ascii=False)
    assert "потом" in json.dumps(chat.calls[1], ensure_ascii=False)


def test_no_steer_transport_is_the_old_behaviour(tmp_path):
    chat = Chat([act("finish", summary="ok")])
    assert run(tmp_path, chat).stop_reason == "finish"
    assert "[УКАЗАНИЯ ВЛАДЕЛЬЦА]" not in json.dumps(chat.calls[0], ensure_ascii=False)
    assert "applied_steers" in checkpoint(tmp_path)


def test_observer_gets_stable_increasing_seq_and_resume_continues_numbering(tmp_path):
    first: list[tuple[int, str, str]] = []
    run(tmp_path, Chat([act("write", path="a.txt", content="1"), RuntimeError("упал")]), observer=lambda *a: first.append(a))
    seqs = [s for s, _, _ in first]
    assert seqs == list(range(1, len(seqs) + 1)) and {k for _, k, _ in first} >= {"run_start", "step_done"}
    second: list[tuple[int, str, str]] = []
    run(tmp_path, Chat([act("finish", summary="ok")]), observer=lambda *a: second.append(a), resume=True)
    assert second[0][0] == seqs[-1] + 1  # продолжение, а не новая нумерация: ключ (run, source, seq) не коллидирует
    assert all(len(text) <= 1000 for _, _, text in first + second)


def test_observer_failure_never_breaks_the_run(tmp_path):
    def boom(*a):
        raise RuntimeError("журнал недоступен")

    assert run(tmp_path, Chat([act("finish", summary="ok")]), observer=boom).stop_reason == "finish"


def test_stop_between_model_calls_prevents_the_next_call_and_keeps_checkpoint(tmp_path):
    stop = threading.Event()
    chat = Chat([act("write", path="a.txt", content="1"), act("finish", summary="ok")])
    orig = chat.__call__

    def counting(messages):
        r = orig(messages)
        stop.set()
        return r

    report = run(tmp_path, counting, should_stop=stop.is_set)
    assert report.stop_reason == "stopped" and len(chat.calls) == 1
    assert checkpoint(tmp_path)["stop_reason"] == "stopped" and checkpoint(tmp_path)["finished"] is False


def test_steer_text_with_secret_is_redacted_in_checkpoint(tmp_path):
    steer = Steer([SteerItem(S1, "steer", "используй api_key=sk-abcdefghijklmnopqrstuvwx0123456789")])
    run(tmp_path, Chat([act("finish", summary="ok")]), steer=steer)
    assert "sk-abcdefghijklmnopqrstuvwx0123456789" not in (tmp_path / "sessions" / "s1" / "checkpoint.json").read_text(encoding="utf-8")


# ---- клиент владельца: метки, курсор, неизвестный исход ------------------------------------------------------------------

ROOT = "00000000-0000-0000-0000-000000000103"
CHILD = "00000000-0000-0000-0000-000000000104"


def client_with(responses):
    client = HttpSwarmdeckClient("https://127.0.0.1:8000")
    client._csrf = "csrf"
    calls = []

    def req(method, path, body=None, *, authenticated=True):
        calls.append((method, path, body))
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    client._req = req
    return client, calls


def test_label_resolves_only_through_installed_mapping_and_uuid_passes_through():
    client, calls = client_with([{"override_id": S1, "kind": "steer", "pending": True}])
    with pytest.raises(ValueError, match="child label"):
        client.steer_agent(ROOT, "root.1", "x")
    client.set_child_labels(ROOT, {"root.1": CHILD})
    client.steer_agent(ROOT, "root.1", "x")
    assert calls[-1][1] == f"/api/v1/royal/tasks/{CHILD}/steer"
    assert client.resolve_task(CHILD) == CHILD


def test_events_cursor_advances_survives_reconnect_and_expiry_is_explicit():
    page = {"items": [], "next_cursor": "7", "last_cursor": "7", "low_watermark": "0", "has_more": False}
    expired = OwnerClientError(status=410, code="cursor_expired")
    client, calls = client_with([page, page, expired, page])
    client.events(ROOT)
    assert client.cursor(ROOT) == "7" and "cursor=" not in calls[0][1]
    client.close()  # потеря входа не стирает курсор
    client.events(ROOT)
    assert calls[1][1].endswith("&cursor=7")
    with pytest.raises(OwnerClientError) as caught:
        client.events(ROOT)
    assert caught.value.code == "cursor_expired" and client.cursor(ROOT) == "7"  # молчаливого сброса нет
    client.reset_cursor(ROOT)
    client.events(ROOT)
    assert "cursor=" not in calls[-1][1]


def test_lost_cancel_response_is_unknown_and_not_retried():
    unknown = OwnerClientError(status=None, code="network_error", outcome_unknown=True)
    client, calls = client_with([unknown, {"status": "completed"}])
    with pytest.raises(OwnerClientError) as caught:
        client.cancel_task(ROOT, "00000000-0000-0000-0000-0000000000c1", "3")
    assert caught.value.outcome_unknown and len(calls) == 1
    client.cancel_task(ROOT, "00000000-0000-0000-0000-0000000000c1", "3")  # тот же command_id — решение вызывающего
    assert calls[0][2]["command_id"] == calls[1][2]["command_id"]


def test_steer_with_override_id_sends_it_and_rejects_foreign_receipt():
    client, calls = client_with([{"override_id": S2, "kind": "steer", "pending": False}])
    with pytest.raises(OwnerClientError) as caught:
        client.steer(ROOT, "x", override_id=S1)
    assert caught.value.code == "invalid_steer_receipt" and calls[0][2]["override_id"] == S1
    client2, calls2 = client_with([{"override_id": CHILD, "kind": "steer", "pending": True}])
    client2.steer(ROOT, "x")
    assert "override_id" not in calls2[0][2]  # старый wire без изменений
