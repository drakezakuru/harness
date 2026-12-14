# 0.1.4.2 — план версии (отложенные пункты повторного аудита 50 харнессов)

Источник — решения владельца 2026-12-14 по опросу 109 `take`-пунктов (`12` пунктов отложено в единый бакет `0.1.4.2`).
Машинный источник: [decisions.json](./decisions.json). Сводный план предыдущей версии: [PLAN.md](../sqwidix-v0.1.4.1/PLAN.md).

## Отложенные пункты из #8 (12)

| id | область | изменение | риск | лицензия | заметка владельца |
|---|---|---|---|---|---|
| `H08-S03-06` | checkpoints | Consolidate `simple`/`advanced` snapshot storage into a single shared bare-ish shadow git store (`objects/` deduplicated across projects and worktrees via isolated `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` with sanitized inherited `GIT_*` env vars) plus automatic orphan ref pruning. | medium | MIT | виджет: отложить |
| `H08-S04-08` | context/ux | Clean-room UX adoption: add a deterministic Zero-Step Preflight (<150ms, 0 LLM steps per A20) to detect project toolchain/check commands before turn 1, plus optional non-mutating broken keyboard-layout recovery (`EN <-> RU`) as a side hint while preserving verbatim user prompts, without copying any AGPL-3.0 code. | low | AGPL-3.0 | виджет: отложить |
| `H08-S04-09` | ui/worker | Clean-room UX adoption: extend Sqwidix summary cards with `sandbox='allow-scripts'` (no `allow-same-origin`) human-gesture-verified action buttons and add an optional `Sprint` Worker pacing mode (`seconds` countdown with `[time: elapsed, left]` step annotation per A20), without copying any AGPL-3.0 code. | medium | AGPL-3.0 | виджет: «в версию 0141.1» (единый deferred-бакет 0.1.4.2) |
| `H08-S04-10` | security/tools | Clean-room UX adoption: add optional destination-bound provider secret masking using ephemeral per-runtime HMAC-SHA256 tags restored locally before tool execution (with mandatory human approval for sensitive actions) and adapt edit tool hints/schemas to the active model family, without copying any AGPL-3.0 code. | medium | AGPL-3.0 | виджет: отложить |
| `H08-S05-05` | tools/edit | Добавить опциональный hashline-режим в `edit` (якоря по короткому хэшу содержимого строк с отказом при несовпадении хэша) для снижения промахов `search/replace` и лишних повторов. | medium | MIT | виджет: отложить |
| `H08-S05-07` | hooks/loop | Внедрить облегчённый TTSR (Time-Traveling Stream Rules) на детерминированных regex/AST-условиях: при нарушении правила в потоке ответа прерывать шаг, инжектировать правило-напоминание и повторять генерацию. | medium | MIT | виджет: отложить |
| `H08-S06-02` | ui/keymap | Добавить в `sqwidix chat` и `sqwidix doctor` детектор конфликтов горячих клавиш `/keys` (сверка биндингов с системными хоткеями ОС и настройками терминала, кэшированный снимок и однократное уведомление с дебаунсом по сигнатуре набора конфликтов). | low | MIT | виджет: «в 1402» (deferred-бакет 0.1.4.2) |
| `H08-S07-08` | loop | Добавить в `loop.py`/`plan_run` учёт стагнации по SHA-256 отпечатку открытых дефектов `AcceptanceBoard` (`reviewFingerprint` + `stagnantCycles` в рамках лимита циклов A20), а в `sqwidix plugins` — опциональную Ed25519-подпись пакетов и неизменяемый потолок `capabilities`. | medium | MIT | виджет: отложить |
| `H08-S07-09` | cron | Добавить идемпотентный учёт шага по `turn_id` при ретраях, режим `focus_wait` в `sqwidix cron` (пропуск тика без расхода шагов и секунд A20 при отсутствии новых сигналов/изменений), а также безопасные L1-пресеты (`report_only`, `draft_only`, `watch_only`) и `public_safe_text` фильтр чекпоинтов. | medium | Apache-2.0 | виджет: отложить |
| `H08-S08-10` | sandbox | Добавить в `LocalPort` / `tools.py` для Linux-запуска сетево-изолированных подпроцессов опциональный чистый stdlib BPF `seccomp`-фильтр (`no_network`: разрешение только `AF_UNIX`, запрет `AF_INET`/`AF_INET6`/`io_uring`/`ptrace`/`process_vm_readv`/`pidfd_getfd`, самопроверка `--check` и fail-closed код `126`). | medium | Apache-2.0 | виджет: владелец уточнял версию deferred; единый deferred-бакет 0.1.4.2 |
| `H08-S10-13` | sandbox | Усилить запуск проверочных команд в копиях/worktree fail-closed раннером по модели `exec_sandbox`: `unshare`+`Landlock` / `sandbox-exec`, проверка `O_NOFOLLOW` + `(st_dev, st_ino)` корней, запрет `st_nlink > 1` (hardlink-побеги) и отказ `SandboxUnavailable` при отсутствии изоляции. | high | MIT | виджет: отложить |
| `H08-S10-14` | acceptance | Добавить безмодельную структурную проверку цитат-доказательств (`EvidenceSpan`: `path:start-end` + `quote` в окне ±3 строки), 4-паттерновый детектор стагнации, `watchdog` бюджета времени A20 от исходного `created_at` (без сброса на паузе) и ровно-1 ретрай при `unknown_timeout`/`unknown_no_handle` по `idempotency_key`. | medium | MIT | виджет: отложить |

## Прочий бэклог (вне автоприёмки)

- `S136-08` (исследовательский внешний SWE-bench-адаптер из [PLAN.md](../sqwidix-v0.1.4.0.1/PLAN.md#оставлено-в-очереди-1), при отдельном запросе владельца).
- Пункты из [REVIEW-97.md](../sqwidix-v0.1.4.1/REVIEW-97.md), если владелец решит перенести часть не-срочных фич `0.1.4.1` в `0.1.4.2`.

## Правила серии

- Старт строго после закрытия `0.1.4.1` в `done` в [PLAN-QUEUE.md](../PLAN-QUEUE.md).
- A20: бюджет — только `seconds` и `steps`/`cycles`; код только MIT/Apache-2.0/BSD (AGPL/FSL/GPL/Proprietary — строго `UX-only`).
- Перед стартом — `PHASES.md`, параллельные субагенты в `impl/0.1.4.2-*`, полный гейт, Electron-only Draft Release.
