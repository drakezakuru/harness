<!-- Источник: hermes-reverse/STATE_AND_MEMORY.md (строки 5,30). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- SQLite как движок состояния: SCHEMA_VERSION 32, таблицы, leases -->

## 1. SQLite как движок состояния

`hermes_state.py` — фасад. Каноническая DDL — строка `SCHEMA_SQL` в `hermes_state_common.py:451`. `SCHEMA_VERSION = 32` (`hermes_state_common.py:289`).

Важно: версия схемы **не** является авторитетом формы. При каждом writable open выполняется `executescript(SCHEMA_SQL)` плюс декларативный `_reconcile_columns` (`hermes_state_schema.py`). Version gates только data migrations. Поэтому старый файл не может «пропустить» новую колонку.

### Основные таблицы

| Таблица | Назначение |
| --- | --- |
| `schema_version` | версия data migrations |
| `system_prompts` | content-addressed system prompts (`hash` PK) |
| `sessions` | 60+ колонок: identity, routing, model/config, lineage, counters, usage, title, profile, archive/pin, compression state |
| `messages` | transcript: role, content, tool calls/results, reasoning, `api_content`, display metadata, active/compacted |
| `session_model_usage` | usage по `(session, model, billing_provider, base_url, mode, task)` |
| `runtime_epoch` | singleton epoch |
| `session_admissions` | durable FIFO admissions (`queue/steer/redirect`, status) |
| `worker_executions` / `worker_receipts` | worker ledger |
| `state_meta` | key/value: FTS layout, receipts, retired media |
| `gateway_routing` | scope/session_key → entry |
| `gateway_heartbeats` | liveness |
| `conversation_generations` | generation per source/session_key, never GC'd |
| `compression_locks` | lease на компрессию |
| `session_turn_leases` | lease на turn, ключ — compression chain root |
| `async_delegations` | background delegation ledger |

