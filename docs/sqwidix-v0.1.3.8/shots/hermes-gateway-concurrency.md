<!-- Источник: hermes-reverse/GATEWAY.md (строки 164,193). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Конкурентность gateway: adapter/runner/durable authority, busy policy, crash recovery -->

## 6. Concurrency

Три слоя:

### Adapter layer

`_active_sessions` events и `_pending_messages` per session; одна task на session; busy dispatch. Bypass-команды (`/stop`, `/new`, `/reset`) и clarify/approval replies идут inline, чтобы не было deadlock.

### Runner layer

`_running_agents` slot с sentinel; run generations, чтобы displaced finalizer не очистил successor; per-turn lease, ключ — session id.

### Durable authority layer

`SessionAuthority` (`gateway/session_authority.py`) владеет durable FIFO admissions и live sessions. `LiveSession` держит subscribers, event stream, mutation/claim gates, rescan. `admit_native` коммитит row, `_route_turn` упорядочивает, `_drain` claim/execute/settle, `interrupt`, `steer_agent`.

### Busy policy

- default — interrupt;
- `queue` — merge/replace;
- `steer` — `agent.steer()` + fold event;
- interrupt предпочитает `agent.redirect()` для текста, иначе `agent.interrupt()`;
- subagent activity или in-flight compression **понижают interrupt до queue**;
- Telegram follow-ups в коротком grace window queue'ятся, а не interrupt'ят.

FIFO queue имеет depth cap и orphan rescue. Steering text сохраняет sender origin. Long runs watcher'ятся по inactivity и могут быть abandoned/reaped; tool subprocess ownership публикуется для API runs.

### Crash recovery

Turn ставит `active_turn_token` после acquire lease. На unclean boot `_recover_unclean_sessions` резюмирует только marked turns; `_ledger_crash_left_replies` превращает уже persisted final в ledger obligation вместо повторной inference. Delivery ledger rows от dead owners claim'ятся атомарно `sweep_recoverable`; `resume_pending` pre-marked before drain.
