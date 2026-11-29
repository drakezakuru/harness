"""DeliveryWorker: тихие часы, границы дайджеста, слишком длинные сообщения, выбор кнопок — без БД и сети."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from swarmdeck.bot.delivery import TELEGRAM_LIMIT, DeliveryWorker, Rendered


class Api:
    def __init__(self):
        self.sent = []

    async def send(self, chat, text, rows=None, *, plain=False):
        self.sent.append((chat, text, rows, plain))
        return "ref"


def worker(app=None):
    return DeliveryWorker(None, Api(), chat_id=5, owner_id=uuid.UUID(int=1), app=app)


def settings(start, end):
    return SimpleNamespace(quiet_start_utc_minute=start, quiet_end_utc_minute=end)


def at(hour, minute=0, second=0):
    return datetime(2026, 10, 12, hour, minute, second, tzinfo=UTC)


@pytest.mark.parametrize(
    ("start", "end", "now", "quiet"),
    [
        (22 * 60, 23 * 60, at(21, 59), False), (22 * 60, 23 * 60, at(22, 0), True),
        (22 * 60, 23 * 60, at(22, 59), True), (22 * 60, 23 * 60, at(23, 0), False),
        (22 * 60, 7 * 60, at(23, 30), True), (22 * 60, 7 * 60, at(0, 0), True),
        (22 * 60, 7 * 60, at(6, 59), True), (22 * 60, 7 * 60, at(7, 0), False), (22 * 60, 7 * 60, at(12, 0), False),
        (None, 7 * 60, at(3), False), (22 * 60, None, at(23), False), (60, 60, at(1), False),
    ],
)
def test_quiet_window_includes_start_excludes_end_and_wraps_midnight(start, end, now, quiet):
    assert DeliveryWorker._quiet(settings(start, end), now) is quiet


@pytest.mark.parametrize(
    ("now", "minute", "expected"),
    [
        (at(21, 30, 45), 22 * 60, at(22, 0)),  # сегодня позже
        (at(23, 0), 7 * 60, datetime(2026, 10, 13, 7, 0, tzinfo=UTC)),  # завтра утром
        (at(7, 0, 10), 7 * 60, datetime(2026, 10, 13, 7, 0, tzinfo=UTC)),  # ровно сейчас — через сутки, не мгновенно
    ],
)
def test_quiet_end_is_the_next_occurrence_of_the_minute(now, minute, expected):
    assert DeliveryWorker._quiet_end(now, minute) == expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [(at(10, 0, 0), at(10, 15)), (at(10, 14, 59), at(10, 15)), (at(10, 15, 0), at(10, 30)), (at(23, 50), datetime(2026, 10, 13, 0, 0, tzinfo=UTC))],
)
def test_next_digest_is_the_next_quarter_hour_strictly_after_now(now, expected):
    assert DeliveryWorker._next_digest(now) == expected


async def test_short_text_is_sent_as_is_with_buttons():
    w = worker()
    await w._send_fitting("<b>коротко</b>", [["кнопка"]])
    assert w._api.sent == [(5, "<b>коротко</b>", [["кнопка"]], False)]


async def test_overlong_text_goes_plain_stripped_of_markup_and_truncated():
    w = worker()
    long_text = "<b>Заголовок</b> &lt;тег&gt; " + "я" * (TELEGRAM_LIMIT + 50)
    await w._send_fitting(long_text, [["кнопка"]])
    chat, sent, rows, plain = w._api.sent[0]
    assert plain is True and len(sent) == TELEGRAM_LIMIT and sent.endswith("…")
    assert sent.startswith("Заголовок <тег> ") and "<b>" not in sent and rows == [["кнопка"]]


def test_rows_for_a_plain_message_are_none():
    assert worker(app=SimpleNamespace())._rows(Rendered("текст")) is None
    assert worker(app=None)._rows(Rendered("текст")) is None


def test_question_rows_come_from_the_app_and_need_it():
    task = uuid.uuid4()
    app = SimpleNamespace(question_rows=lambda chat, task_id, revision, question: ("вопрос", chat, task_id, revision, question["question_id"]))
    rendered = Rendered("т", question={"task_id": str(task), "revision": "4", "question_id": "q1"})
    assert worker(app)._rows(rendered) == ("вопрос", 5, task, 4, "q1")
    assert worker(None)._rows(rendered) is None


def test_finding_rows_add_official_rows_only_when_there_are_new_official_sites():
    finding = uuid.uuid4()
    calls = []
    app = SimpleNamespace(
        finding_rows=lambda chat, fid, revision, *, status, favorite: calls.append((fid, revision, status, favorite)) or [["карточка"]],
        official_rows=lambda chat, items: [["официальные", *items]],
    )
    card = {"finding_id": str(finding), "revision": "2", "status": "new", "favorite": 0}
    assert worker(app)._rows(Rendered("т", finding=card)) == [["карточка"]]
    assert calls == [(finding, 2, "new", False)]
    with_official = Rendered("т", finding=card, official_new=("a.example",))
    assert worker(app)._rows(with_official) == [["карточка"], ["официальные", "a.example"]]


class Recording(DeliveryWorker):
    """Подменяет обращения к БД: что завершено, отложено, повторено."""

    def __init__(self, api):
        super().__init__(None, api, chat_id=5, owner_id=uuid.UUID(int=1))
        self.finished, self.deferred, self.retried = [], [], []

    async def _finish(self, claim, *, ref):
        self.finished.append((claim, ref))

    async def _defer(self, claim, *, when, reason):
        self.deferred.append((claim, when, reason))

    async def _retry(self, claim, error):
        self.retried.append((claim, error.code))


def item(name, text="событие", key=None):
    return name, Rendered(text, dedupe_key=key)


async def test_digest_sends_one_message_and_finishes_every_included_item_with_the_same_ref():
    api = Api()
    w = Recording(api)
    sent, dropped = await w._send_digest([item("a", "первое"), item("b", "второе")])
    assert (sent, dropped) == (2, 0) and len(api.sent) == 1
    text = api.sent[0][1]
    assert text.startswith("<b>Дайджест уведомлений</b>") and "• первое" in text and "• второе" in text
    assert w.finished == [("a", "5:ref"), ("b", "5:ref")] and w.deferred == []


async def test_digest_skips_repeats_inside_the_batch_and_already_sent_keys():
    api = Api()
    w = Recording(api)
    w._sent_keys["old"] = None
    sent, dropped = await w._send_digest([item("a", key="k"), item("b", key="k"), item("c", key="old"), item("d")])
    assert (sent, dropped) == (2, 2)
    assert [claim for claim, ref in w.finished if ref == "skipped"] == ["b", "c"]
    assert "k" in w._sent_keys and len(api.sent) == 1 and "• событие" in api.sent[0][1]


async def test_digest_with_only_repeats_sends_nothing():
    api = Api()
    w = Recording(api)
    w._sent_keys["k"] = None
    assert await w._send_digest([item("a", key="k")]) == (0, 1)
    assert api.sent == []


async def test_digest_defers_what_does_not_fit_instead_of_losing_it():
    api = Api()
    w = Recording(api)
    batch = [item(str(n), "я" * 300) for n in range(40)]
    sent, not_sent = await w._send_digest(batch)
    assert 0 < sent < 40 and sent + not_sent == 40
    assert len(api.sent[0][1]) <= 3900
    assert len(w.deferred) == not_sent and {reason for _, _, reason in w.deferred} == {"digest_wait"}
    assert {claim for claim, _ in w.finished}.isdisjoint({claim for claim, _, _ in w.deferred})


async def test_digest_send_failure_retries_everything_and_marks_nothing_sent():
    from swarmdeck.bot.transport import TelegramError

    class Failing(Api):
        async def send(self, *args, **kwargs):
            raise TelegramError("rate_limited", retry_after=3)

    w = Recording(Failing())
    w._sent_keys["x"] = None
    assert await w._send_digest([item("a", key="k1"), item("b")]) == (0, 0)
    assert [claim for claim, _ in w.retried] == ["a", "b"] and w.finished == [] and "k1" not in w._sent_keys


async def test_digest_remembers_at_most_500_dedupe_keys():
    w = Recording(Api())
    await w._send_digest([item(str(n), "x", key=f"k{n}") for n in range(30)])
    for number in range(600):
        w._sent_keys[f"old{number}"] = None
    await w._send_digest([item("z", key="fresh")])
    assert len(w._sent_keys) <= 500 and "fresh" in w._sent_keys


async def test_retry_maps_rate_limit_and_other_failures_to_error_codes(monkeypatch):
    from swarmdeck.bot import delivery
    from swarmdeck.bot.transport import TelegramError
    from swarmdeck.wire.errors import ErrorCode

    calls = []

    async def fake_fail(session, claim, *, error_code, retry_after_seconds=None):
        calls.append((claim, error_code, retry_after_seconds))

    class Tx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(delivery, "transaction", lambda sm: Tx())
    monkeypatch.setattr(delivery.outbox, "fail", fake_fail)
    w = worker()
    await w._retry("c1", TelegramError("rate_limited", retry_after=7.9))
    await w._retry("c2", TelegramError("rate_limited"))
    await w._retry("c3", TelegramError("server_error"))
    assert calls == [("c1", ErrorCode.rate_limited, 7), ("c2", ErrorCode.rate_limited, None), ("c3", ErrorCode.dependency_unavailable, None)]
