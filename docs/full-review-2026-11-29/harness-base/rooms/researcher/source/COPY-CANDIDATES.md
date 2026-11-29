# Hermes: что можно скопировать / перенять

Источник: `/srv/work/hermes-review-20261030/source` (Nous Research Hermes Agent, MIT, Copyright (c) 2025 Nous Research). Код не запускался; это read-only инвентаризация. Reference-копии лежат в `reference/` с `LICENSE` и `SHA256SUMS`; в swarmdeck они пока **не встроены**.

## A. Уже скопировано в reference (можно читать и адаптировать)

| Файл | Что именно брать |
|---|---|
| `agent/provider_registry.py` | scoped registry провайдеров: global + per-scope override, generation для кэша, compare-and-restore при unload, горячая регистрация. |
| `agent/subagent_lifecycle.py` | versioned facade жизненного цикла субагента: PENDING/STARTING/RUNNING/SUCCEEDED/FAILED/INTERRUPTED/CANCEL_REQUESTED/CANCELLED/UNKNOWN, HMAC-capability handle, bounded context/result, parent/child toolset fence. |
| `agent/skill_bundles.py` | YAML-наборы skills: discovery, slug, детерминированные конфликты, mtime-кэш, reload-diff, repeated disabled-filter на исполнении. |
| `gateway/delivery_ledger.py` | durable delivery obligation: pending/attempting/delivered/failed, видимые маркеры возможного дубля, flood-control, bounded attempts/retention. |
| `gateway/readiness.py` | bounded non-destructive readiness probes: state DB, config, disk, gateway, session store; `ok/degraded` + detail. |
| `gateway/control_socket.py` | локальный versioned JSON control socket: identify/status, один запрос на соединение, bounded request/response, liveness без PID-эвристик. |
| `gateway/stream_consumer.py` | sync agent callback → async delivery queue; final/new-segment/approval boundary signals. |
| `gateway/authz_mixin.py` | платформенные allowlists пользователей/чатов, group allowlists, bot-loop guard. |
| `gateway/hosted_room_execution_policy.py` | target-issued execution policy с digest, toolsets, approval mode, iteration cap. |
| `gateway/lifecycle_ledger.py` | durable termination evidence: sentinel, PID/start-time, exit diagnostics. |
| `gateway/platform_registry.py` | реестр платформ/адаптеров и их возможностей. |
| `gateway/profile_routing.py` | маршрутизация профилей и scoped defaults. |
| `tools/daemon_pool.py` | bounded in-process daemon pool для дочерних задач. |

## B. Копировать/адаптировать следующими (точные кандидаты)

- `agent/auxiliary_*` — fallback/health/key-rotation/structured-output для вспомогательных моделей; брать только после выбора конкретного сценария, не весь набор.
- `agent/context_compressor*.py`, `compaction_*` — сжатие контекста и телеметрия; концепции полезны, буквальный перенос завязан на `hermes_state`.
- `agent/chat_completion_*` — stream monitor, tool-call parsing, non-stream fallback; брать отдельные функции, не весь runtime.
- `tools/approval*.py` — approval gate/boundaries; в swarmdeck уже есть JEV/action judge, поэтому только концепции.
- `tools/checkpoint_manager*.py` — checkpoint/pruning; в swarmdeck уже есть `agent_checkpoints`.
- `gateway/delivery.py`, `gateway/mirror.py`, `gateway/media_policy.py`, `gateway/media_repair.py` — delivery/media repair concepts.
- `gateway/session_*`, `run_heartbeat_*`, `turn_lease.py` — session/lease/heartbeat state machines; сравнить с `leases.py`, не переносить вторую модель.
- `gateway/systemd_notify.py`, `cgroup_cleanup.py`, `scale_to_zero.py` — service lifecycle; в swarmdeck уже есть systemd/cleanup.
- `skills/*/SKILL.md` и `optional-skills/*` — наборы инструкций/плейбуков; можно брать как контент, не как runtime.
- `providers/*` — описания провайдеров; полезны для provider registry, но не как замена `/etc/swarmdeck/models.json`.

## C. Не копировать целиком

- `hermes_state*.py`, SQLite `state.db`, `HERMES_HOME`, pidns/WAL/search: у swarmdeck PostgreSQL, свои leases/recovery/receipts.
- `gateway/platforms/*` (Telegram/WhatsApp/Slack/Discord/Signal/WeChat и др.): другие адаптеры и контракты; в swarmdeck свой Telegram-бот.
- `gateway/relay/*`, `hosted_room*`, `tui_gateway`, `web`, `ui-tui`, `apps`: другой продукт/топология.
- `tests/`, `evals/`, `docker/`, `.github/`, `nix/`, `scripts/`: инфраструктура Hermes, не библиотека для переноса.
- `hermes_cli/` (675 py) и `plugins/` (224 py): CLI/плагинная система Hermes; брать идеи, не код.
- Секреты, `.env`, `.hermes`, кэши и сгенерированные артефакты: не копировались и не должны копироваться.

## D. Порядок безопасного заимствования

1. Delivery obligation в существующий PostgreSQL outbox swarmdeck (самый полезный и независимый инкремент).
2. Readiness detail в `/healthz` и панель (маленький, проверяемый).
3. Provider registry concept для `/etc/swarmdeck/models.json` + gateway sources (не второй реестр).
4. Subagent contract — только если понадобится новый orchestrator; иначе использовать текущие task/run/lease.
5. Stream consumer boundaries — после authenticated/visual acceptance chat.

## Лицензия

MIT разрешает копирование, изменение и распространение при сохранении copyright/license notice. `LICENSE` включён в `reference/`; при переносе фрагментов в swarmdeck нужно сохранить notice и указать «based on Nous Research Hermes Agent (MIT)». Это не «упрек»: условие выполнено, копировать можно.

## Ограничения

Reference-копии не импортированы и не запускались; их зависимости (`hermes_constants`, `hermes_state`, `utils`, plugin helpers) не входят. Полный upstream не проверялся по сети. `gateway/` содержит 183 py-файла; список выше — приоритетный, не полный построчный аудит.
