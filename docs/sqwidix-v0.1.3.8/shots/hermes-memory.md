<!-- Источник: hermes-reverse/STATE_AND_MEMORY.md (строки 136,173). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Память: MemoryProvider ABC, MEMORY.md/USER.md, external provider, redaction egress -->

## 4. Memory subsystem

### Provider contract

`MemoryProvider` ABC (`agent/memory_provider.py`):

- required: `name`, `is_available`, `initialize(session_id, hermes_home, platform, agent_context, ...)`, `get_tool_schemas`;
- optional: `system_prompt_block`, `prefetch`/`queue_prefetch`/`recall_status`, `sync_turn`, `handle_tool_call`, `on_turn_start`, `on_session_end`, `on_session_switch`, `on_pre_compress`, `on_delegation`, `on_memory_write`, `backup_paths`.

`initialize` получает profile-scoped paths. Один provider instance на agent/profile; shared instance rebind запрещён. `pre_compress_checkpoint_api_version=2` — fail-closed checkpoint перед compression.

`MemoryManager` держит built-in store + максимум один external provider. Tool-name shadowing отклоняется. Все fan-out hooks fail-soft per provider. External prefetch — daemon thread с timeout и process-wide stuck-call gate; зависший provider пропускается в следующих turn'ах. Background sync — single-worker executor, FIFO drain at shutdown. Hooks проверяют `caller_scope`: только профиль, инициализировавший manager.

### Built-in memory

Файлы, не SQLite:

- `$HERMES_HOME/memories/MEMORY.md` — environment/notes;
- `$HERMES_HOME/memories/USER.md` — профиль пользователя.

Записи разделены `\n§\n`, char budgets (default 2200/1375). Каждая мутация:

1. берёт отдельный `.lock` (flock/msvcrt);
2. перечитывает файл;
3. мутирует;
4. пишет через `atomic_write_text` (temp + fsync + rename).

Drift guard: если одна запись превышает весь лимит (free-form без delimiter'ов), запись, которая её потеряет, отклоняется и пишется `.bak`. Threat scan на write и load; snapshot заменяет poisoned entries на `[BLOCKED: ...]`, live state хранит raw text, чтобы пользователь мог удалить. System-prompt block — frozen load-time snapshot, поэтому mid-session writes не ломают prefix cache.

Memory tool schema: `user` = кто пользователь; `memory` = среда/конвенции/quirks; процедуры — skills; task logs — `session_search`. Batch operations atomic, лимит проверяется на финальном результате.

### External memory / Honcho

Honcho в этом checkout — не core provider, а external catalog plugin; конфиг в `~/.honcho/config.json`. Bundled examples: `plugins/memory/byterover` (CLI knowledge tree), `plugins/memory/retaindb` (cloud hybrid vector+BM25). Discovery order: bundled > user > project > entry points.

Extraction/consolidation — background review: forked agent replays transcript и маршрутизирует факты ровно в один из USER.md/MEMORY.md, сохраняет только grounded facts, не выводит traits из одного запроса, не превращает one-off requests в standing preferences. Main conversation и prompt cache не трогаются.

Privacy: каждый payload внешнему provider'у (prefetch query, synced turns, session-end/pre-compress transcripts, memory-write mirrors, delegation results, tool args) проходит `_redact_for_provider` → `redact_for_egress`, независимо от `security.redact_secrets`; выученные masked tokens ре-маскируются; dict/list/tuple обходятся; `data:` URLs проходят намеренно. Recall context фенсится `<memory-context>` и вычищается из model output/streaming deltas.
