<!-- Источник: hermes-reverse/CLI_CONFIG_PLUGINS_CRON.md (строки 228,298). Локальная reverse-копия NousResearch/hermes-agent; в README копии закреплён commit f301e86, фактический HEAD sparse-checkout repo/ = e385ca1e7f2f013197f23c7e7bae3e724df7e4b6 (2026-11-09). Лицензия MIT, Copyright (c) 2025 Nous Research. -->
<!-- Cron: jobs.json, parse_schedule, tick 60s, at-most-once, catch_up, delivery -->

## 6. Cron

### Store/schema

Per-profile `$HERMES_HOME/cron/jobs.json`; output `$HERMES_HOME/cron/output/<job_id>/<timestamp>.md`; audit ledger `$HERMES_HOME/cron/executions.db`.

`create_job` persists:

- `id`, `name`, `prompt`;
- `skills`/`skill`, `model`/`provider`/`base_url`;
- `script`, `no_agent`, `monitor_script`/`monitor_url`/`monitor_state`;
- `context_from`;
- `schedule{kind,expr|minutes|run_at,display}`, `schedule_display`;
- `repeat{times,completed}`;
- `enabled`, `state`, `paused_at`/`paused_reason`;
- timestamps `created_at`, `next_run_at`, `last_run_at`;
- `last_status`, `last_error`, `last_delivery_error`, `last_delivery_unverified`, `last_failure`, `failure_streak`;
- `deliver`, `origin`, `enabled_toolsets`, `workdir`;
- optional `attach_to_session`, `reasoning_effort`, `failure_deliver`, `interpreter`, `timezone`, `grace_minutes`, `catch_up`.

`enabled` authoritative; display state derived.

### Schedules

`parse_schedule`:

- natural phrases (`every monday 9am`, `weekdays at 9am`) → cron via croniter;
- `every 30m`/bare duration → recurring interval;
- 5–6 field cron → cron;
- ISO timestamp → once;
- `in 30m` → once.

Naive timestamps interpret'ятся в configured Hermes timezone, не server local. Missing croniter → clear install message; malformed input lists accepted forms.

### Scheduler loop

Gateway calls `tick()` from background thread every 60 s. `tick`:

1. checks retirement admission;
2. `_tick_admitted`: stale-code skew yields to fresher gateway **before** lock;
3. acquires `.tick.lock` (degrade to "store unwritable" marker if cannot create);
4. honors `hermes pause` and drain gates;
5. admission reconcile, legacy drain, dead-owner reap, worktree GC;
6. scans due jobs;
7. advances recurring `next_run_at` under lock **before** execution (at-most-once);
8. submits to persistent thread pool.

Already-running jobs skipped. `sync=False` optimistic; `sync=True` joins futures. Heartbeat files distinguish dead ticker thread from dead gateway process.

### Claims/concurrency/missed runs

- One-shot jobs get durable `run_claim` for whole run.
- `claim_job_for_fire` takes CAS fire claim and advances recurring jobs.
- Two dedupe layers: per-process `running` set + cross-process claim TTLs.
- Parallelism: `HERMES_CRON_MAX_PARALLEL` > `cron.max_parallel_jobs` > unbounded.
- `_submit_with_guard` creates executions row **before** dispatch, skips cleanly during interpreter shutdown, clears one-shot claim on dispatch failure.
- Missed work: per-job `catch_up` wins; otherwise recurring follow `cron.catch_up_missed` (default true), one-shots keep 120 s grace then retire unless opted in. Skipped/collapsed slots booked as one `missed ×N` ledger row (cap 1000).
- Ledger statuses: `claimed/running/completed/failed/unknown/cancelled/missed`; terminal rows immutable; 1000 retained.

### Delivery/state

`deliver` — comma-separated tokens; default `origin` if origin exists, else `local`. Tokens:

- `local` — write-only md, no send;
- `origin`;
- platform home channel;
- explicit `platform:chat_id[:thread]`;
- `all` — platforms with configured home chat;
- `bot-chat[:profile]` — real inbound turn into a profile's Bot Chat, local machine only.

`failure_deliver` overrides lane for failures. Delivery deduped by `(platform, chat_id, thread_id)`; agent failure and delivery failure recorded separately (`last_status="delivery_failed"` while `failure_streak` unchanged).
