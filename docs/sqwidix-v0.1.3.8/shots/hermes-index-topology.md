<!-- Источник: hermes-reverse/README.md (строки 26,53). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Архитектура в одном экране и десять главных выводов (индекс reverse-разбора) -->

## Архитектура в одном экране

```text
CLI / Ink TUI ─────────────┐
Telegram/Discord/Slack/… ──┤
ACP (Zed/VS Code/JetBrains)┼──► GatewayRunner / AIAgent ──► transport ──► provider
HTTP API (OpenAI/Responses)┤          │
Cron / batch / library ────┘          ├──► tool registry ──► terminal/file/browser/MCP/delegate
                                      ├──► SessionDB (SQLite + FTS5)
                                      ├──► memory providers / MEMORY.md / USER.md
                                      ├──► skills (SKILL.md)
                                      └──► plugins / hooks / platform adapters
```

Один и тот же `AIAgent` обслуживает CLI, gateway, ACP, API, cron и subagents. Отличаются только ingress-адаптер, политика авторизации и способ доставки.

## Десять главных выводов

1. **Один агент, много поверхностей.** `AIAgent` — фасад; реальный цикл — `agent/conversation_loop.py`, разбитый на десятки phase-модулей (`turn_*.py`), которые обмениваются verdict-датаклассами. Это не «один большой while», а конвейер с явными точками restart/continue/break.
2. **Три протокола, один внутренний формат.** Chat Completions, Anthropic Messages и Codex Responses сведены к `NormalizedResponse`/`ToolCall` в `agent/transports/`. Цикл не знает, какой провод использовался.
3. **Промпт байт-стабилен.** Системный промпт собирается один раз из трёх tier'ов (stable/context/volatile), кэшируется и повторяется дословно; Anthropic cache breakpoints накладываются в последний момент. Это главный инвариант стоимости и кэша.
4. **Tool-call строка пишется до выполнения инструмента.** Ассистентский `tool_calls`-ряд фиксируется в БД, затем выполняются side effects. Падение записи результата уже не откатывает выполненное.
5. **Registry — это import-time self-registration.** Каждый `tools/*.py` вызывает `registry.register()` при импорте; discovery идёт AST-сканом, а доступность каждого инструмента решает `check_fn`, а не отдельный список.
6. **SQLite — не «лог», а движок состояния.** WAL, `BEGIN IMMEDIATE`, read-only pool, FTS5 (включая trigram и CJK), leases, lineage, watermark-компакция и deferred rebuild. Схема версии 32, но колонки сверяются декларативно при каждом открытии.
7. **Сжатие контекста — транзакция состояния.** Есть in-place compaction с watermark и клонированием конкурентного хвоста, либо ротация в child-session с `end_reason='compression'`. Оба варианта идут под lease.
8. **У gateway один владелец и одна FIFO на разговор.** Session key → resolved session id → durable admission; turn lease сериализует загрузку истории, run и flush. Busy-политики: interrupt / queue / steer, причём interrupt понижается до queue, если работают subagents.
9. **Безопасность многослойная, но это не sandbox.** Approvals, path guards, allowlists и redaction — defense-in-depth. `terminal`, `execute_code`, `browser_exec` и subagents работают от того же OS-пользователя и с теми же credentials.
10. **Расширения — это контракты, а не monkey-patching.** Toolsets, platform adapters, memory/context engines, plugins с capability-гейтами, skills как процедурная память, cron как отдельный scheduler.
