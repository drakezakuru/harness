"""Расход из БД opencode: точные токены, дедуп по id сообщения, устойчивость к сбоям."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from swarmdeck.services import roy_usage_opencode as reader

SCHEMA = """
CREATE TABLE message (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    time_created INTEGER NOT NULL,
    time_updated INTEGER NOT NULL,
    data TEXT NOT NULL
)
"""


def _make_db(agent_dir: Path, messages: list[dict]) -> Path:
    path = reader.database_path(agent_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(SCHEMA)
    for item in messages:
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (
                item["id"],
                "ses_1",
                item.get("time", 1_700_000_000_000),
                item.get("time", 1_700_000_000_000),
                json.dumps(item["data"], ensure_ascii=False),
            ),
        )
    conn.commit()
    conn.close()
    return path


def _user(model: str) -> dict:
    return {"id": "msg_user", "data": {"role": "user", "model": {"providerID": "ds", "modelID": model}}}


def _assistant(tokens: dict, message_id: str, *, model: str | None = None) -> dict:
    data = {"role": "assistant", "tokens": tokens}
    if model:
        data["model"] = {"modelID": model}
    return {"id": message_id, "data": data}


def test_reads_tokens_and_takes_model_from_user_message(tmp_path):
    _make_db(
        tmp_path / "agent",
        [
            _user("deepseek-v4.1-flash-1017"),
            _assistant({"input": 1000, "output": 200, "cache": {"read": 5000}}, "msg_1"),
            _assistant({"input": 500, "output": 50, "cache": {"read": 0}}, "msg_2"),
        ],
    )
    records = reader.records_from_opencode_db(tmp_path / "agent", agent="a14-x")

    assert len(records) == 2
    assert records[0].tokens_in == 1000
    assert records[0].tokens_out == 200
    assert records[0].cache_read == 5000
    # модель из user-сообщения: в assistant её нет
    assert records[0].model == "deepseek-v4.1-flash-1017"
    assert records[0].source == "opencode"
    assert records[0].cost_usd is None  # цену ставит roy_budget


def test_event_key_is_message_id_so_repeat_read_does_not_duplicate(tmp_path):
    _make_db(tmp_path / "agent", [_assistant({"input": 10, "output": 1}, "msg_same")])
    first = reader.records_from_opencode_db(tmp_path / "agent")
    second = reader.records_from_opencode_db(tmp_path / "agent")
    assert [r.event_key for r in first] == ["msg_same"]
    assert [r.event_key for r in second] == ["msg_same"]


def test_skips_messages_without_tokens_and_zero_usage(tmp_path):
    _make_db(
        tmp_path / "agent",
        [
            {"id": "msg_empty", "data": {"role": "assistant", "tokens": {"input": 0, "output": 0}}},
            {"id": "msg_text", "data": {"role": "assistant", "text": "без токенов"}},
            _assistant({"input": 7, "output": 3}, "msg_ok"),
        ],
    )
    records = reader.records_from_opencode_db(tmp_path / "agent")
    assert [r.event_key for r in records] == ["msg_ok"]


def test_missing_database_returns_empty_not_error(tmp_path):
    assert reader.records_from_opencode_db(tmp_path / "нет-такой") == []


def test_broken_database_returns_empty_not_error(tmp_path):
    path = reader.database_path(tmp_path / "agent")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a sqlite file")
    assert reader.records_from_opencode_db(tmp_path / "agent") == []


def test_explicit_model_wins_over_detected(tmp_path):
    _make_db(
        tmp_path / "agent",
        [_user("kimi-k3"), _assistant({"input": 5, "output": 1}, "msg_1")],
    )
    records = reader.records_from_opencode_db(tmp_path / "agent", model="override-model")
    assert records[0].model == "override-model"


def test_job_and_wave_ids_are_carried_through(tmp_path):
    job_id = uuid.uuid4()
    wave_id = uuid.uuid4()
    owner_id = uuid.uuid4()
    _make_db(tmp_path / "agent", [_assistant({"input": 1, "output": 1}, "msg_1")])
    record = reader.records_from_opencode_db(
        tmp_path / "agent", job_id=job_id, wave_id=wave_id, owner_id=owner_id
    )[0]
    assert (record.job_id, record.wave_id, record.owner_id) == (job_id, wave_id, owner_id)


def test_usage_totals_sums_records(tmp_path):
    _make_db(
        tmp_path / "agent",
        [
            _assistant({"input": 10, "output": 2, "cache": {"read": 100}}, "m1"),
            _assistant({"input": 5, "output": 3, "cache": {"read": 50}}, "m2"),
        ],
    )
    records = reader.records_from_opencode_db(tmp_path / "agent")
    assert reader.usage_totals(records) == {
        "calls": 2,
        "tokens_in": 15,
        "tokens_out": 5,
        "cache_read": 150,
    }


# ---- режим «мышления» из БД opencode ---------------------------------------------------------

SESSION_SCHEMA = """
CREATE TABLE session (
    id TEXT PRIMARY KEY,
    model TEXT
)
"""


def _add_sessions(agent_dir: Path, models: list[dict]) -> None:
    """opencode хранит вариант сессии в `session.model`, а не в сообщениях."""
    path = reader.database_path(agent_dir)
    conn = sqlite3.connect(path)
    conn.execute(SESSION_SCHEMA)
    for index, model in enumerate(models):
        conn.execute("INSERT INTO session VALUES (?, ?)", (f"ses_{index}", json.dumps(model)))
    conn.commit()
    conn.close()


def _tokens(agent_dir: Path) -> None:
    _make_db(agent_dir, [_assistant({"input": 10, "output": 2}, "msg_1")])


def test_reasoning_comes_from_session_variant(tmp_path):
    _tokens(tmp_path / "agent")
    _add_sessions(tmp_path / "agent", [{"id": "kimi-k3", "providerID": "ds", "variant": "high"}])
    record = reader.records_from_opencode_db(tmp_path / "agent")[0]
    assert record.reasoning == "high"


def test_explicit_reasoning_argument_wins_over_session(tmp_path):
    _tokens(tmp_path / "agent")
    _add_sessions(tmp_path / "agent", [{"id": "kimi-k3", "variant": "minimal"}])
    record = reader.records_from_opencode_db(tmp_path / "agent", reasoning="max")[0]
    assert record.reasoning == "max"


def test_variant_default_means_opencode_did_not_set_it(tmp_path):
    """`"variant": "default"` — это отсутствие режима, а не режим: подставляется настройка роли."""
    _tokens(tmp_path / "agent")
    _add_sessions(tmp_path / "agent", [{"id": "kimi-k3", "variant": "default"}])
    assert reader.records_from_opencode_db(tmp_path / "agent")[0].reasoning is None


def test_old_database_without_session_table_keeps_reasoning_none(tmp_path):
    """Старая схема opencode не должна ронять разбор расхода."""
    _tokens(tmp_path / "agent")
    records = reader.records_from_opencode_db(tmp_path / "agent")
    assert len(records) == 1 and records[0].reasoning is None


def test_usage_totals_is_not_affected_by_reasoning(tmp_path):
    _tokens(tmp_path / "agent")
    _add_sessions(tmp_path / "agent", [{"id": "kimi-k3", "variant": "max"}])
    totals = reader.usage_totals(reader.records_from_opencode_db(tmp_path / "agent"))
    assert totals == {"calls": 1, "tokens_in": 10, "tokens_out": 2, "cache_read": 0}
