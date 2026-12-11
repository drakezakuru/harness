<!-- Источник: hermes-reverse/AGENT_LOOP.md (строки 76,107). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Компрессия контекста: триггеры, пороги, in-place/rotation, anti-thrash -->

## 6. Компрессия контекста

Контракт — `ContextEngine` (`agent/context_engine.py:48`), дефолт — `ContextCompressor` (`agent/context_compressor.py`).

Триггеры:

- turn start: idle-gap compaction (opt-in), threshold preflight;
- перед каждым API-вызовом: `run_preflight_compression`;
- после tool results: `compress_after_tool_results`;
- provider overflow/413/long-context recovery;
- вручную `/compress`.

`should_compress_info` срабатывает при `tokens >= threshold_tokens`, с cooldown после неудачной суммаризации, structural no-op backoff и anti-thrash. Порог: `(context_length - max_tokens) * threshold_percent`, floor 64K, cap 85% для маленьких окон. Дефолты: threshold 0.50, protect_first_n 3, protect_last_n 20, target_ratio 0.20, max_attempts 3.

Алгоритм `compress`:

1. prune старых tool results без изменения tool-call arguments;
2. выбрать head + token-budget tail;
3. суммаризировать середину aux-LLM или deterministic fallback;
4. собрать head + summary + tail;
5. санитизировать tool pairs, убрать media, записать telemetry.

Pruning: одинаковые старые tool results становятся back-reference; длинные тела — однострочными stubs; изображения retire'ятся; если protected tail превышает soft ceiling, tail tool results pressure-demote'ятся, кроме незавершённого tool round. Tool-call arguments не переписываются никогда.

Сохраняются: system prompt, `protect_first_n` (после первой компрессии decay'ится до 0), token-budget tail, реальные user turns, последний assistant reply, skill safety rule, pending tool round. Summary помечается `SUMMARY_PREFIX` («REFERENCE ONLY… latest user message WINS») и `_SUMMARY_END_MARKER`.

Режимы состояния:

- **in-place compaction** — soft-archive summarized rows (`active=0, compacted=1`), вставить summary carrier + verbatim tail, клонировать конкурентный хвост после watermark;
- **rotation** — закрыть parent (`end_reason='compression'`), создать child session с `_compressed_from`, перенести routing/model/tools и хвост.

Оба варианта идут под compression lease; публикация проверяет lease в той же транзакции. Anti-thrash: 2-strike probation 300 s, summary cooldown 600 s, structural no-op backoff. После compaction `awaiting_real_usage_after_compression` подавляет дальнейшую локальную компрессию, пока провайдер не вернёт реальный prompt usage.
