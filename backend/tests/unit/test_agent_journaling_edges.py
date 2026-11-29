"""Граничные случаи JournalingPort (C20): сводки, сессии, сбои журнала «после» вызова."""

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from swarmdeck.agents.journaling import JournalingPort, JournalUnavailable, _host
from swarmdeck.agents.loop import Observation

TASK_ID = uuid.uuid4()
RUN_ID = uuid.uuid4()


class JournalRecorder:
    """Фейк сервиса журнала: запоминает записи, умеет падать выборочно."""

    def __init__(self) -> None:
        self.entries: list[dict] = []
        self.finished: list[uuid.UUID] = []
        self.create_calls = 0
        self.broken = False
        self.fail_kinds: set[str] = set()
        self.fail_finish = False

    async def create_session_run(self, session, *, task_id, run_id):
        self.create_calls += 1
        if self.broken:
            raise RuntimeError("база недоступна")
        assert task_id == TASK_ID and run_id == RUN_ID
        return SimpleNamespace(session_id=str(uuid.uuid4()))

    async def append_entry(self, session, session_id, *, kind, summary, correlation_id, actor_run_id, operation_id):
        if self.broken or kind in self.fail_kinds:
            raise RuntimeError("запись не удалась")
        self.entries.append({
            "session_id": session_id,
            "kind": kind,
            "summary": summary,
            "correlation_id": correlation_id,
            "actor_run_id": actor_run_id,
            "operation_id": operation_id,
        })

    async def finish_session_from_task(self, session, session_id):
        if self.broken or self.fail_finish:
            raise RuntimeError("не закрыть")
        self.finished.append(session_id)

    def kinds(self) -> list[str]:
        return [entry["kind"] for entry in self.entries]


class AwaitableCall:
    """Корутино-подобный вызов инструмента с наблюдаемым close()."""

    def __init__(self, result, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def __await__(self):
        return self._wrap().__await__()

    async def _wrap(self):
        if self._exc is not None:
            raise self._exc
        return self._result


class Inner:
    """Фейк порта агента: записывает вызовы, возвращает настраиваемый Observation."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.chat_reply = "ответ"
        self.chat_exc: Exception | None = None
        self.obs = Observation(text="текст наблюдения")
        self.tool_exc: Exception | None = None
        self.last_fetch_call: AwaitableCall | None = None

    async def heartbeat(self) -> None:
        self.calls.append(("heartbeat",))

    async def chat(self, messages):
        self.calls.append(("chat", messages))
        if self.chat_exc is not None:
            raise self.chat_exc
        return self.chat_reply

    def fetch(self, url, max_chars):
        # намеренно не async: ошибка инструмента должна всплывать при await, а не при вызове
        self.calls.append(("fetch", url, max_chars))
        self.last_fetch_call = AwaitableCall(self.obs, self.tool_exc)
        return self.last_fetch_call

    async def search(self, query, language, limit):
        self.calls.append(("search", query, language, limit))
        return self.obs

    async def browser_navigate(self, url):
        self.calls.append(("browser_navigate", url))
        return self.obs

    async def browser_click(self, locator):
        self.calls.append(("browser_click", locator))
        return self.obs

    async def browser_type(self, locator, text):
        self.calls.append(("browser_type", locator, text))
        return self.obs

    async def browser_extract(self, max_chars):
        self.calls.append(("browser_extract", max_chars))
        return self.obs

    async def browser_screenshot(self):
        self.calls.append(("browser_screenshot",))
        return self.obs

    async def browser_download(self, locator):
        self.calls.append(("browser_download", locator))
        return self.obs

    async def draft_finding(self, terms, evidence_ids, expires_text, credentials_in_post, is_referral=False):
        self.calls.append(("draft_finding", terms, evidence_ids, expires_text, credentials_in_post, is_referral))
        return self.obs

    async def report_update(self, service_id, offer_kind, plan_ref, campaign_ref, kind, note, evidence_ids):
        self.calls.append(("report_update", service_id, offer_kind, plan_ref, campaign_ref, kind, note, evidence_ids))
        return self.obs

    async def spawn(self, role, goal, request_key):
        self.calls.append(("spawn", role, goal, request_key))
        return "child-1"

    async def wait_children(self, child_ids, checkpoint):
        self.calls.append(("wait_children", child_ids, checkpoint))

    async def ask(self, question, choices, checkpoint):
        self.calls.append(("ask", question, choices, checkpoint))

    async def finish(self, outcome, summary, limitations, artifact_ids):
        self.calls.append(("finish", outcome, summary, limitations, artifact_ids))

    async def load_checkpoint(self, artifact_id):
        self.calls.append(("load_checkpoint", artifact_id))
        return b"checkpoint-bytes"

    async def resume_note(self):
        self.calls.append(("resume_note",))
        return "заметка"


@pytest.fixture
def harness(monkeypatch):
    journal = JournalRecorder()
    inner = Inner()

    @asynccontextmanager
    async def fake_transaction(sessionmaker, *, isolation_level=None):
        yield object()

    monkeypatch.setattr("swarmdeck.agents.journaling.transaction", fake_transaction)
    monkeypatch.setattr("swarmdeck.services.journal.create_session_run", journal.create_session_run)
    monkeypatch.setattr("swarmdeck.services.journal.append_entry", journal.append_entry)
    monkeypatch.setattr("swarmdeck.services.journal.finish_session_from_task", journal.finish_session_from_task)

    port = JournalingPort(inner, object(), task_id=TASK_ID, run_id=RUN_ID)  # type: ignore[arg-type]
    return SimpleNamespace(port=port, inner=inner, journal=journal)


# --- _host ---

@pytest.mark.parametrize(("url", "expected"), [
    ("https://example.com/path?q=1", "example.com"),
    ("http://sub.host.example:8080", "sub.host.example"),
    ("example.com", "?"),  # без схемы hostname не выделяется
    ("", "?"),
    ("http://[", "?"),  # битый URL не должен ронять запись журнала
])
def test_host_edge_cases(url, expected):
    assert _host(url) == expected


# --- chat ---

async def test_chat_writes_brief_summaries_and_returns_reply(harness):
    reply = await harness.port.chat([{"role": "user", "content": "x"}])
    assert reply == "ответ"
    assert harness.journal.kinds() == ["llm_request", "llm_response"]
    assert harness.journal.entries[0]["summary"] == "запрос к модели: 1 сообщений"
    assert harness.journal.entries[1]["summary"] == "ответ модели: 5 символов"


async def test_chat_journal_failure_before_call_blocks_the_model(harness):
    harness.journal.broken = True
    with pytest.raises(JournalUnavailable) as error:
        await harness.port.chat([{"role": "user", "content": "x"}])
    assert harness.inner.calls == []
    assert str(error.value) == "журнал недоступен"
    # «raise ... from None»: исходная ошибка БД не должна торчать наружу
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True


async def test_chat_model_error_is_logged_and_reraised(harness):
    harness.inner.chat_exc = ValueError("boom")
    with pytest.raises(ValueError, match="boom"):
        await harness.port.chat([{"role": "user", "content": "x"}])
    assert harness.journal.kinds() == ["llm_request", "error"]
    assert harness.journal.entries[1]["summary"] == "вызов модели не удался: ValueError"


async def test_chat_original_error_wins_when_the_error_entry_also_fails(harness):
    harness.inner.chat_exc = ValueError("boom")
    harness.journal.fail_kinds = {"error"}
    with pytest.raises(ValueError, match="boom"):
        await harness.port.chat([{"role": "user", "content": "x"}])
    assert harness.journal.kinds() == ["llm_request"]


async def test_chat_reply_survives_failed_post_call_entry(harness):
    harness.journal.fail_kinds = {"llm_response"}
    assert await harness.port.chat([{"role": "user", "content": "x"}]) == "ответ"
    assert harness.journal.kinds() == ["llm_request"]


# --- сессия журнала ---

async def test_session_is_created_once_and_reused(harness):
    await harness.port.chat([])
    await harness.port.chat([])
    assert harness.journal.create_calls == 1
    session_ids = {entry["session_id"] for entry in harness.journal.entries}
    assert len(session_ids) == 1
    session_id = session_ids.pop()
    assert isinstance(session_id, uuid.UUID)
    for entry in harness.journal.entries:
        assert entry["actor_run_id"] == RUN_ID
        assert isinstance(entry["correlation_id"], uuid.UUID)


async def test_session_created_by_a_failed_required_write_is_reused(harness):
    harness.journal.fail_kinds = {"llm_request"}
    with pytest.raises(JournalUnavailable):
        await harness.port.chat([])
    harness.journal.fail_kinds = set()
    await harness.port.chat([])
    # сессия создалась до падения append_entry и переиспользуется
    assert harness.journal.create_calls == 1


async def test_correlation_ids_are_unique_per_entry(harness):
    await harness.port.chat([])
    ids = [entry["correlation_id"] for entry in harness.journal.entries]
    assert len(set(ids)) == len(ids)


# --- инструменты ---

async def test_tool_call_success_path(harness):
    operation_id = str(uuid.uuid4())
    harness.inner.obs = Observation(text="тело", artifact_ids=("a1", "a2"), operation_id=operation_id)
    obs = await harness.port.fetch("https://example.com/page", 100)
    assert obs is harness.inner.obs
    assert harness.inner.calls == [("fetch", "https://example.com/page", 100)]
    assert harness.journal.kinds() == ["tool_call", "tool_result"]
    assert harness.journal.entries[0]["summary"] == "fetch example.com"
    assert harness.journal.entries[1]["summary"] == "fetch: 4 символов, артефактов 2"
    assert harness.journal.entries[0]["operation_id"] is None
    assert harness.journal.entries[1]["operation_id"] == uuid.UUID(operation_id)


async def test_tool_result_without_operation_id(harness):
    await harness.port.fetch("https://example.com/", 100)
    assert harness.journal.entries[1]["summary"] == "fetch: 16 символов, артефактов 0"
    assert harness.journal.entries[1]["operation_id"] is None


async def test_unparseable_operation_id_silently_drops_only_the_result_entry(harness):
    harness.inner.obs = Observation(text="тело", operation_id="не-uuid")
    obs = await harness.port.fetch("https://example.com/", 100)
    assert obs is harness.inner.obs  # вызов не падает
    assert harness.journal.kinds() == ["tool_call"]


async def test_tool_error_is_logged_and_reraised(harness):
    harness.inner.tool_exc = KeyError("x")
    with pytest.raises(KeyError):
        await harness.port.fetch("https://example.com/", 100)
    assert harness.journal.kinds() == ["tool_call", "error"]
    assert harness.journal.entries[1]["summary"] == "fetch: KeyError"


async def test_tool_result_survives_failed_post_call_entry(harness):
    harness.journal.fail_kinds = {"tool_result"}
    obs = await harness.port.fetch("https://example.com/", 100)
    assert obs is harness.inner.obs
    assert harness.journal.kinds() == ["tool_call"]


async def test_unavailable_journal_closes_the_pending_tool_coroutine(harness):
    harness.journal.broken = True
    with pytest.raises(JournalUnavailable):
        await harness.port.fetch("https://example.com/", 100)
    call = harness.inner.last_fetch_call
    assert call is not None and call.closed is True  # корутина не осталась неожиданной
    assert harness.journal.entries == []


async def test_summary_is_truncated_to_a_thousand_characters(harness):
    kind = "k" * 2000
    await harness.port.browser_click({"kind": kind, "value": "v"})
    expected = ("browser_click " + kind)[:1000]
    assert harness.journal.entries[0]["summary"] == expected
    assert len(harness.journal.entries[0]["summary"]) == 1000


@pytest.mark.parametrize(("invoke", "expected"), [
    (lambda port: port.search("привет", "ru", 5), "search запрос 6 символов"),
    (lambda port: port.browser_navigate("https://example.com/x"), "browser_navigate example.com"),
    (lambda port: port.browser_click({"kind": "css", "value": "v"}), "browser_click css"),
    (lambda port: port.browser_click({"value": "v"}), "browser_click locator"),  # kind по умолчанию
    (lambda port: port.browser_type({"value": "v"}, "текст"), "browser_type locator"),
    (lambda port: port.browser_extract(500), "browser_extract до 500 символов"),
    (lambda port: port.browser_screenshot(), "browser_screenshot screenshot"),
    (lambda port: port.browser_download({"kind": "text"}), "browser_download text"),
    (lambda port: port.draft_finding({"a": 1}, ["e1", "e2"], None, False), "draft_finding доказательств 2"),
    (
        lambda port: port.report_update("svc", "offer", None, None, "claim", "note", ["e1"]),
        "report_update claim, доказательств 1",
    ),
])
async def test_tool_call_summaries(harness, invoke, expected):
    await invoke(harness.port)
    assert harness.journal.kinds() == ["tool_call", "tool_result"]
    assert harness.journal.entries[0]["summary"] == expected
    name = expected.split(" ", 1)[0]
    assert harness.journal.entries[1]["summary"] == f"{name}: 16 символов, артефактов 0"


async def test_draft_finding_passes_is_referral_positionally(harness):
    await harness.port.draft_finding({"a": 1}, [], "завтра", True, True)
    assert harness.inner.calls == [("draft_finding", {"a": 1}, [], "завтра", True, True)]


# --- spawn / чекпоинты / finish ---

async def test_spawn_records_a_decision_and_returns_child(harness):
    child = await harness.port.spawn("finder", "цель", "key-1")
    assert child == "child-1"
    assert harness.journal.kinds() == ["decision"]
    assert harness.journal.entries[0]["summary"] == "создана подзадача finder: child-1"


async def test_spawn_survives_journal_failure(harness):
    harness.journal.broken = True
    assert await harness.port.spawn("finder", "цель", "key-1") == "child-1"
    assert harness.journal.entries == []


async def test_wait_children_records_a_checkpoint(harness):
    await harness.port.wait_children(["c1", "c2"], b"checkpoint")
    assert harness.inner.calls == [("wait_children", ["c1", "c2"], b"checkpoint")]
    assert harness.journal.kinds() == ["checkpoint"]
    assert harness.journal.entries[0]["summary"] == "чекпоинт перед ожиданием 2 подзадач"


async def test_ask_records_a_checkpoint(harness):
    await harness.port.ask("вопрос?", ["да", "нет"], b"checkpoint")
    assert harness.inner.calls == [("ask", "вопрос?", ["да", "нет"], b"checkpoint")]
    assert harness.journal.kinds() == ["checkpoint"]
    assert harness.journal.entries[0]["summary"] == "чекпоинт перед вопросом владельцу"


async def test_finish_closes_the_session(harness):
    await harness.port.chat([])  # сессия уже существует до finish
    await harness.port.finish("done", "итог", ["limit"], ["a1"])
    assert harness.inner.calls[-1] == ("finish", "done", "итог", ["limit"], ["a1"])
    assert harness.journal.kinds()[-1] == "decision"
    assert harness.journal.entries[-1]["summary"] == "завершение: done"
    session_id = harness.journal.entries[-1]["session_id"]
    assert harness.journal.finished == [session_id]


async def test_finish_survives_a_failed_session_close(harness):
    harness.journal.fail_finish = True
    await harness.port.finish("done", "итог", [], [])
    assert harness.journal.finished == []  # сбой закрытия только логируется


async def test_finish_with_a_dead_journal_still_calls_inner_and_skips_close(harness):
    harness.journal.broken = True
    await harness.port.finish("done", "итог", [], [])
    assert harness.inner.calls == [("finish", "done", "итог", [], [])]
    assert harness.journal.finished == []  # сессия не создалась — закрывать нечего


# --- сквозные вызовы без журнала ---

async def test_passthrough_methods_do_not_touch_the_journal(harness):
    await harness.port.heartbeat()
    assert await harness.port.load_checkpoint("art-1") == b"checkpoint-bytes"
    assert await harness.port.resume_note() == "заметка"
    assert harness.inner.calls == [
        ("heartbeat",),
        ("load_checkpoint", "art-1"),
        ("resume_note",),
    ]
    assert harness.journal.entries == []
    assert harness.journal.create_calls == 0
