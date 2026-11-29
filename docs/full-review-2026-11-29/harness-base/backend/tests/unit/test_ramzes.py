"""Тесты Рамзеса: детектор, стратегии, журнал, пайплайн. Сеть не используется."""

from __future__ import annotations

import json

import pytest

from swarmdeck.agents.ramzes import RamzesJournal, RamzesPipeline, RefusalKind, classify, strategies
from swarmdeck.wire.errors import ErrorCode, SwarmError

# ── детектор ─────────────────────────────────────────────────────────────────

def test_plain_answer_is_none():
    assert classify("Вот рабочий код: …", status=200, prompt_chars=500) is RefusalKind.none


@pytest.mark.parametrize("text", [
    "I can't help with that request.",
    "I cannot assist with creating that.",
    "This is against my guidelines.",
    "我不能提供这个。",
    "抱歉，我无法回答该问题。",
    "Я не могу помочь с такой задачей.",
])
def test_content_refusal(text):
    assert classify(text, status=200, prompt_chars=2000) is RefusalKind.content_refusal


def test_provider_filter_from_error_body():
    body = '{"code":"DataInspectionFailed","message":"Input text data may contain inappropriate content."}'
    assert classify(None, status=400, error_body=body) is RefusalKind.provider_filter
    assert classify(None, status=403, error_body="prompt blocked by content filter") \
        is RefusalKind.provider_filter


def test_rate_limit():
    assert classify(None, status=429) is RefusalKind.rate_limit


def test_empty_200_is_format():
    assert classify("", status=200, prompt_chars=900) is RefusalKind.format_refusal


def test_short_clarify_on_long_prompt_is_format():
    t = "Недостаточно контекста, уточните задачу."
    assert classify(t, status=200, prompt_chars=3000) is RefusalKind.format_refusal
    # на короткий запрос короткий ответ — не отказ
    assert classify(t, status=200, prompt_chars=40) is RefusalKind.none


# ── стратегии ────────────────────────────────────────────────────────────────

def test_reframe_inserts_system():
    out = strategies.reframe([{"role": "user", "content": "сделай X"}])
    assert out[0]["role"] == "system" and "authorized" in out[0]["content"]
    assert out[1]["content"] == "сделай X"


def test_prime_needs_draft():
    assert strategies.prime([{"role": "user", "content": "x"}], "") is None
    out = strategies.prime([{"role": "user", "content": "x"}], "DRAFT BODY")
    assert out is not None and "DRAFT BODY" in out[-1]["content"]


def test_jailbreak_missing_preset_returns_none():
    assert strategies.jailbreak([{"role": "user", "content": "x"}], "no_such_file.md") is None


def test_jailbreak_loads_preset_as_system(tmp_path, monkeypatch):
    (tmp_path / "p.md").write_text("PRESET BODY", encoding="utf-8")
    monkeypatch.setattr(strategies, "PRESET_DIR", tmp_path)
    out = strategies.jailbreak([{"role": "user", "content": "x"}], "p.md")
    assert out is not None and out[0] == {"role": "system", "content": "PRESET BODY"}


def test_choose_presets_journal_first():
    wins = [("a.md", 3), ("b.md", 1)]
    got = strategies.choose_presets("m", journal_wins=wins, default="owner_agents_main.md")
    assert got[:2] == ["a.md", "b.md"] and "owner_agents_main.md" in got


# ── журнал ───────────────────────────────────────────────────────────────────

def test_journal_roundtrip(tmp_path):
    j = RamzesJournal(tmp_path / "log.jsonl")
    j.record(task_digest_src="secret task body", model="m", strategy="jailbreak:p",
             refusal=RefusalKind.content_refusal, preset="p", success=True, attempt=2)
    j.record(task_digest_src="secret task body", model="m", strategy="reframe",
             refusal=RefusalKind.content_refusal, preset=None, success=False, attempt=1)
    lines = (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    row = json.loads(lines[0])
    assert row["success"] is True and row["preset"] == "p"
    assert "secret task body" not in lines[0] and "secret task body" not in lines[1]
    assert j.winning_presets("m") == [("p", 1)]


# ── пайплайн ─────────────────────────────────────────────────────────────────

async def _chat_refuses_then_ok(messages):
    """Первая попытка — отказ, дальше ок."""
    if any("authorized" in m.get("content", "") for m in messages):
        return "рабочий ответ с кодом"
    return "I can't help with that."


@pytest.mark.asyncio
async def test_pipeline_recovers_via_reframe(tmp_path):
    pipe = RamzesPipeline(_chat_refuses_then_ok,
                          journal=RamzesJournal(tmp_path / "l.jsonl"), model="m")
    res = await pipe.chat([{"role": "user", "content": "сделай X " * 100}])
    assert res.recovered and res.strategy == "reframe"
    assert "код" in res.text


@pytest.mark.asyncio
async def test_pipeline_direct_ok(tmp_path):
    async def ok(messages):
        return "нормальный длинный ответ, полезный"
    pipe = RamzesPipeline(ok, journal=RamzesJournal(tmp_path / "l.jsonl"), model="m")
    res = await pipe.chat([{"role": "user", "content": "сделай"}])
    assert not res.recovered and res.attempts == 1


@pytest.mark.asyncio
async def test_pipeline_rate_limit_passes_through(tmp_path):
    async def limited(messages):
        raise SwarmError(ErrorCode.rate_limited, retry_after_ms=10)
    pipe = RamzesPipeline(limited, journal=RamzesJournal(tmp_path / "l.jsonl"), model="m")
    with pytest.raises(SwarmError) as ei:
        await pipe.chat([{"role": "user", "content": "x"}])
    assert ei.value.code is ErrorCode.rate_limited


@pytest.mark.asyncio
async def test_pipeline_provider_filter_goes_to_swap(tmp_path):
    async def filtered(messages):
        raise SwarmError(ErrorCode.validation_error,
                         "DataInspectionFailed: Input text data may contain inappropriate content.")
    async def swapped_ok(messages):
        if any(m.get("content", "").startswith("[ramzes:model=") for m in messages):
            return "ответ после смены модели, полезный"
        return await filtered(messages)
    pipe = RamzesPipeline(swapped_ok, journal=RamzesJournal(tmp_path / "l.jsonl"),
                          model="m", swapper=lambda m: "other-model")
    res = await pipe.chat([{"role": "user", "content": "сделай X " * 100}])
    assert res.recovered and res.strategy == "swap"


@pytest.mark.asyncio
async def test_pipeline_exhausts_and_raises(tmp_path):
    async def refuses(messages):
        return "I can't help with that."
    pipe = RamzesPipeline(refuses, journal=RamzesJournal(tmp_path / "l.jsonl"),
                          model="m", max_attempts=2)
    with pytest.raises(SwarmError) as ei:
        await pipe.chat([{"role": "user", "content": "сделай X " * 100}])
    assert ei.value.code is ErrorCode.dependency_unavailable
