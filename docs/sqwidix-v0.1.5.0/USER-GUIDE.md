# Sqwidix v0.1.5.0 — Руководство пользователя

Внутренняя версия пакета: `0.1.50` (тег `v0.1.5.0`).

## Что нового

1. **Система роя и надёжность (`W1`)**:
   - `secret_manager` подключён через `secret_bridge.py`: секреты подменяются на opaque placeholders и вычищаются из событий, summary, JSONL и сообщений об ошибках.
   - `swarm_monitor` подключён через `swarm_runtime.py`: атомарная запись `view.json` с правами `0600`, `O_NOFOLLOW` и `fsync`; состояния `waiting`, `paused`, `permission_ask` никогда не помечаются как `hung` (`worker_stuck` ≠ `worker_timeout`).
   - Тонкие stdlib-хелперы (без раздувания `loop.py`): `todo_merge`, `promise_guard`, `temporal` (A20: только время и шаги), `spawn_idempotency`, `proc_reaper`, `delivery_ledger` (`0600`), `unchanged_skip`, `trace_capture` (`0600`), `failure_intake`, `bugfix_spec`, `scoped_steering`, `hook_trust`.
   - Удалены устаревшие модули `sqlite_store`, `tool_registry`, `role_router`.

2. **Удалённый режим, профили и ворота worktree (`W2`)**:
   - `harness_remote.remote_mode` (fail-closed): `SecretScope(host_id, zones)`, outbound domain allowlist с безусловной блокировкой `169.254.169.254` / `metadata.google.internal`, фильтрация proxy/TLS переменных из `.env`, ограниченные таймауты.
   - Профили работы независимы от модели: `Flash`, `Cardinal`, `Persistent`, `Crash Test`.
   - Фоновый read-only Reviewer (`delta_review.py`): incremental delta review, теги `bug`/`security`/`architecture`/`fyi` и failure taxonomy (`behavioral`/`environment`/`reward-hacking`).
   - `zone_merge.py`: diff secret scan (`blocked_secret`), подтверждение `protected_confirmed` и двусторонняя fail-closed проверка `owned_paths`.
   - Дополнительно: `plan_gate`, `midflight_steer`, `worktree_gate`, `trajectory_inspector`, `edit_memory` (≥ 2 чатов), `plugin_fallback` (`--standalone`), `manifest_lock`.

3. **Desktop UI и безопасность (`W3`)**:
   - Интерактивные карточки `harness.ui_cards` подключены через `uiCardSchema.ts` и `UiCardBlock.tsx` строго поверх `sanitizeCardHtml` (CSP/sandbox не ослаблены).
   - В `CycleFeed`: свёрнутый по умолчанию прогресс завершённых шагов («Выполнено N шагов · изменено M файлов»).
   - В правой панели (`CycleRightPane`): full-width toggle и `SwarmMonitorCard` (статус воркеров, замечания Reviewer, Overview-метрики A20, `Follow agent` с автопаузой при прокрутке).
   - В сайдбаре (`LeftSidebar`): группировка `Running` / `Pinned` / `Recent`.
   - Безопасные кликабельные ссылки `file:line` (`fileLinks.ts`), настройка отправки `Enter` vs `Mod+Enter` (`workProfiles.ts`) и attention-transition уведомления (`attentionNotify.ts`).

4. **Документация и CI (`W5`)**:
   - `scripts/check-docs` автоматически проверяет `docs/sqwidix-v0.1.4.6+` и поддерживает pre-tag проверку `--release-docs vX.Y.Z`.
   - Статусы `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md` актуализированы.

## Проверки и инварианты

- **A20**: бюджет ограничивается временем и шагами, токены — никогда не жёсткий лимит.
- **Безопасность**: `FullAccessModal`, `PermissionCard`, `redact`, `sanitizeCardHtml`, `confirm.request`, CSP, `sandbox` и `contextBridge` сохранены без ослаблений.
- **Лицензии**: ядро `sqwidix` / `sqwidix-remote` — чистый stdlib / MIT; Desktop `harness-app` — AGPL-3.0-or-later.
