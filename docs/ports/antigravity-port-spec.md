# Antigravity App Port Specification (`docs/ports/antigravity-port-spec.md`)

Источник: `/home/deck/Desktop/reversea/antigravity-re/` (`REPORT.md`, `PROTO-AUDIT-REPORT.md`, `UI-SWARM-REPORT.md`).

## 1. Изученные механизмы Antigravity
1. **Трёхуровневый Native Swarm (`swarm_monitor` + `swarm_narrator`):**
   - `swarm_monitor`: отслеживает `state` (`waiting | working | stopped | killed`), `last_read_seq`, `last_post_seq`, `last_nudged_seq`, детектирует зависших воркеров (`working` без прогресса > threshold), неотвеченные `@mention` (nudge -> escalate на координатора), непрочитанные посты координатора, с анти-спам backoff (3 тика, макс 3 алерта на один застой).
   - `swarm_narrator`: атомарная запись `view.json` (<= 64 KiB, через `.tmp` + `os.replace`) со структурированными полями `version`, `as_of_seq`, `headline`, `running_summary`, `goal`, `phase`, `workstreams`, `attention`, `milestones`, `risks`, `now`.
2. **Границы безопасности локального моста:**
   - Секреты (CSRF, Bearer, пароли) не передаются в `argv` (только `env` или `stdin`).
   - Loopback-only биндинг, проверка `Host`, constant-time сравнение токенов.

## 2. Реализовано в ядре (`harness/src/harness/`)
- [`swarm_monitor.py`](../../harness/src/harness/swarm_monitor.py):
  - `MemberState`, `BoardPost`, `StallAlert`, `SwarmMonitor` (детектор застоя по seq/таймстампу, nudge/restart/escalate, anti-spam backoff).
  - `SwarmNarrator.build_view(...)` и `SwarmNarrator.write_view_atomic(...)` (атомарная запись `view.json` с лимитом 64 KiB).

## 3. Тесты
- `harness/tests/test_swarm_monitor.py`: проверка детектора зависших воркеров, эскалации после повторного пинга, backoff и атомарной генерации `view.json`.
