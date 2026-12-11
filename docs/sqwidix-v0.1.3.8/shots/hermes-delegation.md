<!-- Источник: hermes-reverse/TOOLS.md (строки 224,241). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Delegation/subagents: наследование toolsets, лимиты, фоновая делегация -->

## 7. Delegation / subagents

`delegate_task` строит детей на main thread, запускает в daemon thread pool. Каждый child:

- fresh conversation, `platform="subagent"`, `side_agent=True`;
- `skip_context_files=True`, `skip_memory=True`;
- own task_id/session DB;
- ephemeral system prompt из goal+context;
- наследует toolsets родителя (composite-expanded), но **не получает** инструменты, которых нет у родителя;
- всегда теряет `delegate_task`, `clarify`, `memory`, `send_message`, `cronjob_manage`, `kanban`.

Orchestrator capability — depth-derived, не model-selected. `delegation.orchestrator_enabled` — kill switch; `max_spawn_depth` default 1 (flat).

Limits: concurrency default 10, one-shot total default 2, no wall-clock timeout by default; optional `child_timeout_seconds` — inactivity-based, floor 30 s. Staleness monitor: ~450 s idle между turn'ами или ~1200 s stuck на одном tool.

Results: status (`completed|interrupted|failed`), `exit_reason`, tool trace, tokens/cost, child summary. Summary redacted и budgeted под remaining context родителя; полный текст — в `cache/delegation`. Output-schema validation — один bounded retry.

Background delegation: one async unit per task/group, SQLite ledger, re-entry как новый turn через `process_registry.completion_queue`. При capacity/неподдерживаемой сессии — synchronous fallback. Recovery replay abandoned units, drop >48 h, max 8 delivery attempts, durable rows 7 days. Child-owned background processes killed at teardown unless explicitly handed off (max 3).
