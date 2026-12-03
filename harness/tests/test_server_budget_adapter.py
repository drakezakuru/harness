"""ServerModel: счётчики, неизвестный расход, отказ сервера и отсутствие локального учёта денег.

Все `chat` ниже — детерминированные фикстуры (скрипт ответов), а не настоящий шлюз.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from conftest import FakeModel, act, make_config, make_deps
from harness.loop import run_task
from harness.model import ModelError, ModelReply, cost_usd
from harness.server_model import ServerChatReply, ServerModel, ServerModelRefused


class ScriptChat:
    """Детерминированная фикстура: отдаёт ответы по очереди, запоминает вызовы."""

    def __init__(self, script):
        self.script = list(script)
        self.calls: list[list[dict[str, str]]] = []
        self._lock = threading.Lock()

    def __call__(self, messages):
        with self._lock:
            self.calls.append([dict(m) for m in messages])
            if not self.script:
                raise AssertionError("лишний вызов chat")
            item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def priced_cfg(tmp_path: Path):
    return make_config(tmp_path, model={"input_usd_per_mtok": 1000.0, "output_usd_per_mtok": 2000.0})


def test_counts_and_tokens_for_known_usage():
    chat = ScriptChat([ServerChatReply("a", 10, 5), ServerChatReply("b", 1, 2)])
    model = ServerModel(chat)
    first = model.complete([{"role": "user", "content": "x"}])
    model.complete([])
    assert (first.text, first.input_tokens, first.output_tokens, first.usage_known) == ("a", 10, 5, True)
    assert (model.calls, model.refused, model.failed) == (2, 0, 0)
    assert (model.tokens_in_total, model.tokens_out_total, model.unknown_usage_calls) == (11, 7, 0)
    assert model.check() is True and ServerModel.accounted_by_server is True


@pytest.mark.parametrize("reply", [ServerChatReply("t", None, None), ServerChatReply("t", 5, None),
                                   ServerChatReply("t", None, 5), ServerChatReply("t", -1, 3), ServerChatReply("t", True, 3)])
def test_unknown_usage_is_counted_and_never_presented_as_known_zero(reply):
    model = ServerModel(ScriptChat([reply]))
    out = model.complete([])
    assert out.usage_known is False
    assert model.unknown_usage_calls == 1 and model.calls == 1


def test_known_tokens_are_summed_even_when_other_side_unknown():
    model = ServerModel(ScriptChat([ServerChatReply("t", 7, None), ServerChatReply("t", 3, 4)]))
    model.complete([])
    model.complete([])
    assert (model.tokens_in_total, model.tokens_out_total, model.unknown_usage_calls) == (10, 4, 1)


def test_modelreply_positional_constructor_stays_compatible():
    reply = ModelReply("t", 3, 4)
    assert (reply.input_tokens, reply.output_tokens, reply.usage_known) == (3, 4, True)
    assert ModelReply("t").usage_known is True


def test_refusal_becomes_model_error_without_reason_text():
    model = ServerModel(ScriptChat([ServerModelRefused("budget_exhausted_SECRET")]))
    with pytest.raises(ModelError) as info:
        model.complete([])
    assert "SECRET" not in str(info.value) and "budget" not in str(info.value)
    assert (model.refused, model.failed, model.calls) == (1, 0, 0)
    assert ServerModelRefused("paused").reason == "paused"


def test_arbitrary_exception_does_not_leak_payload():
    leaked = "LEAKED-payload-text"
    model = ServerModel(ScriptChat([ValueError(leaked)]))
    with pytest.raises(ModelError) as info:
        model.complete([{"role": "user", "content": leaked}])
    assert leaked not in str(info.value) and "ValueError" in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
    assert (model.failed, model.refused, model.calls) == (1, 0, 0)


def test_non_reply_object_is_a_failed_call():
    model = ServerModel(lambda messages: "plain string")  # type: ignore[arg-type,return-value]
    with pytest.raises(ModelError):
        model.complete([])
    assert model.failed == 1 and model.calls == 0


def test_loop_finishes_model_error_on_refusal_with_no_further_calls(tmp_path):
    cfg = make_config(tmp_path)
    chat = ScriptChat([ServerChatReply(act("write", path="a.txt", content="1"), 1, 1), ServerModelRefused("budget")])
    model = ServerModel(chat)
    deps, _ = make_deps(model, confirm=lambda *_: True)  # type: ignore[arg-type]
    report = run_task(cfg, deps, "задача", "s1")
    assert (report.stop_reason, report.partial) == ("model_error", True)
    assert len(chat.calls) == 2 and model.refused == 1 and model.calls == 1
    assert (Path(cfg.workspace.root) / "a.txt").read_text() == "1"


def test_loop_with_server_model_does_not_add_local_cost(tmp_path):
    cfg = priced_cfg(tmp_path)
    assert cfg.model.input_usd_per_mtok > 0
    replies = [ServerChatReply(act("write", path="a.txt", content="1"), 500_000, 100_000),
               ServerChatReply(act("finish", summary="ok"), 500_000, 100_000)]
    model = ServerModel(ScriptChat(replies))
    deps, _ = make_deps(model, confirm=lambda *_: True)  # type: ignore[arg-type]
    report = run_task(cfg, deps, "задача", "s1")
    assert report.stop_reason == "finish" and report.usd == 0.0
    assert model.tokens_in_total == 1_000_000
    # Тот же расход при локальном учёте дал бы ненулевую сумму.
    assert cost_usd(cfg.model, ModelReply("x", 1_000_000, 200_000)) > 0


def test_loop_with_server_model_and_unknown_usage_keeps_budget_zero(tmp_path):
    cfg = priced_cfg(tmp_path)
    model = ServerModel(ScriptChat([ServerChatReply(act("finish", summary="ok"), None, None)]))
    deps, _ = make_deps(model, confirm=lambda *_: True)  # type: ignore[arg-type]
    report = run_task(cfg, deps, "задача", "s1")
    assert report.usd == 0.0 and model.unknown_usage_calls == 1


def test_offline_default_path_still_adds_local_cost(tmp_path):
    cfg = priced_cfg(tmp_path)
    fake = FakeModel([act("finish", summary="ok")], tokens=(1_000_000, 500_000))
    assert not getattr(fake, "accounted_by_server", False)
    deps, _ = make_deps(fake, confirm=lambda *_: True)
    report = run_task(cfg, deps, "задача", "s1")
    assert report.usd == pytest.approx(1000.0 + 1000.0)


def test_http_model_has_no_server_accounting_marker():
    from harness.model import HttpModel
    assert not getattr(HttpModel, "accounted_by_server", False)


def test_counters_are_thread_safe():
    threads_n, per_thread = 8, 250

    def chat(messages):
        return ServerChatReply("t", 2, 3) if len(messages) % 2 == 0 else ServerChatReply("t", None, None)

    model = ServerModel(chat)
    barrier = threading.Barrier(threads_n)

    def work(i):
        barrier.wait()
        for n in range(per_thread):
            try:
                model.complete([{}] * (n % 2))
            except ModelError:
                pass

    threads = [threading.Thread(target=work, args=(i,)) for i in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total = threads_n * per_thread
    assert model.calls == total
    assert model.unknown_usage_calls == total // 2
    assert model.tokens_in_total == 2 * (total // 2) and model.tokens_out_total == 3 * (total // 2)


def test_failures_counted_under_concurrency():
    def chat(messages):
        raise RuntimeError("boom")

    model = ServerModel(chat)
    threads = [threading.Thread(target=lambda: [_swallow(model) for _ in range(100)]) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert model.failed == 600 and model.calls == 0


def _swallow(model):
    try:
        model.complete([])
    except ModelError:
        pass
