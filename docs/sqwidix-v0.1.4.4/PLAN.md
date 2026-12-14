# 0.1.4.4 — план версии (исправления аудита P0/P1, сквозная интеграция 0.1.4.1–0.1.4.3, Electron-запас и E2E)

Интеграционно-укрепляющая версия после серии `0.1.4.1`–`0.1.4.3` (93 реализованных пункта) и независимого двойного код-ревью [REVIEW.md](./REVIEW.md): закрывает все **7 P0** и **8 P1** находок безопасности/изоляции/A20/UI, подключает автономные модули `0.1.4.1`–`0.1.4.3` в живые CLI, `AgentLoop`, `LocalPort` и Electron sidecar, разгружает главный renderer-чанк `index-*.js` с `498.58 kB` до `< 320 kB` и добавляет сквозные E2E-тесты при сохранении чистого stdlib-ядра (`dependencies = []`).

Машинный источник: [decisions.json](./decisions.json). Всего пунктов: **22** (`W044-01`–`W044-22`).

## Блок 1 — Критические исправления безопасности, изоляции и A20 из аудита (5)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-15` | sandbox/p0 | Исправить P0-1, P0-2, P1-4 в `linux_sandbox.py`: реальная ФС-изоляция в Linux `ExecSandboxRunner` (Landlock pre-exec трамплин или `bwrap`+`seccomp`), запрет escaping-симлинков и `O_NOFOLLOW`-запись в `commit_overlay_changes`, `dir_fd`-обход в `verify_sandbox_root`, корректное маскирование symlink-каталогов в `collect_credential_mask_args`. | high | MIT | закрывает B10/B14 и TOCTOU |
| `W044-16` | security/p0 | Исправить P0-3, P0-4: в `plugin_package.py` (`preflight_git_plugin_source`) запретить `ext::`/`fd::`, передать `-c core.hooksPath=/dev/null -c protocol.ext.allow=never -c core.symlinks=false -c submodule.recurse=false` и `sanitize_git_env`; в `network_gate.py` (`fetch_pinned_public_bytes`) сравнивать `parse_origin()` до `gate.authorize()` и срезать `Authorization`/`Proxy-Authorization`/`Cookie` при cross-origin редиректе. | medium | Apache-2.0 / MIT | закрывает B2/A16 и RCE на git preflight |
| `W044-17` | safety/loop/p1 | Исправить P0-5, P1-1, P1-2, P1-3: в `safety.py` расширить `outside_workspace` на `edit`/`delete`, сделать `REFUSAL_DENY` жёстким non-bypassable блоком + подключить stateful `DestructiveRefusalGuard` в `AgentLoop`; в `loop.py` перевести `RepeatGuard` из log-only в реальное предупреждение + остановку/эскалацию; в `cron_runner.py` делегировать L1 read-only в fail-closed `safety.classify_shell_access()`. | medium | MIT / Apache-2.0 | реальное исполнение гардов в рантайме |
| `W044-18` | a20/memory/p1 | Исправить P1-5, P1-6: убрать ограничение `max_tokens` из `harness-remote/src/harness_remote/parity_client.py` и `server_runtime.py` (строгое соблюдение A20 — только шаги и время); в `memory_mirror.py` отклонять symlink `MEMORY.md` fail-closed и использовать `atomic_write.atomic_write_text`. | low | MIT / Apache-2.0 | A20 + symlink safety |
| `W044-19` | dedup/p2 | Устранить дубли P2-1, P2-2, P2-3: объединить `secret_manager.py` и `secret_tags.py` в единый движок маскирования (destination-bound + approval + `scrub_text`/`wipe`), добавить BiDi-фильтрацию в `tui/ansi_sanitize.py` (выравнивание с `terminal_sanitize.py`), объединить `StagnationDetector4` и `AcceptanceBoard` стагнацию в единый детектор. | low | MIT / Apache-2.0 | без поломки существующих импортов |

## Блок 2 — Сквозная связка в CLI и `sqwidix chat` (4)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-01` | cli/trust | Подключить в `sqwidix trust allow` фазу discovery (`discover_workspace_trust_risks` + `format_trust_discovery_summary`) с санитизацией (`terminal_sanitize`), выбор глубины `--scope folder\|parent\|session` и флаги `--approve`/`--no-approve`. | low | MIT / Apache-2.0 | не трогать 9 core-команд в `cli_parser.py` |
| `W044-02` | cli/doctor | Подключить в `sqwidix doctor` флаг `--verify-sandbox` (`verify_sandbox_boundaries` + `SandboxCompleteness`), диагностику конфликтов `/keys` (`diagnose_keymap_conflicts`) и zero-cost проверку доступности эндпоинтов (`build_doctor_endpoints_section`), с `--json`. | low | MIT / Apache-2.0 | строго zero-cost |
| `W044-03` | cli/plugins | Подключить `McpLedger` в `sqwidix plugins install`/`uninstall` (приоритет пользовательских MCP-серверов, чистка только своих записей, проверка хешей на старте), `--deep` в `plugins inspect` и опциональные `require_signature`/`CapabilityCeiling`. | medium | MIT / Apache-2.0 | полная обратная совместимость `plugins_store` |
| `W044-04` | chat | Подключить в `sqwidix chat` `/memory inbox` (opt-in off по умолчанию), `/memory export\|import` (`MEMORY.md` + FTS5), единый `/rewind` (3 режима + `/resume save <tag>` + `fork`), подсказку `layout_recovery` (`EN <-> RU`), стартовый вызов `maybe_notify_keymap_conflicts`, подсказки `format_suggestion_hints` и честный `cache_prefix_preserved` в `btw.py` (P1-8). | low | Apache-2.0 / Clean-room | `layout_recovery` не мутирует промпт |

## Блок 3 — Сквозная связка в `AgentLoop`, `LocalPort` и `mcp_stdio` (5)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-05` | loop/preflight | Подключить `Zero-Step Preflight` (`preflight.detect`, `<150ms`, `0` LLM steps A20) перед 1-м ходом `AgentLoop` и адаптацию edit-подсказок под семейство модели (`edit_hints`) без нарушения `PromptPrefixPin`. | low | Clean-room | строго read-only preflight |
| `W044-06` | loop/sprint | Подключить опциональный `Sprint`-режим (`--sprint-seconds` и `Deps.sprint_pacer`) с аннотацией шагов `[time: elapsed, left]` по A20 и сохранением в чекпоинте. | low | Clean-room | без токен-лимитов (A20) |
| `W044-07` | security/mcp | Подключить объединённый `SecretManager`/`SecretMasker` на границе хоста и локальных MCP-серверов (`mcp_stdio`), с локальной подстановкой и очисткой вывода. | medium | Apache-2.0 / Clean-room | fail-closed без approval |
| `W044-08` | tools/claims | Подключить `FileClaimStore` и `git_guard` в `LocalPort`: мягкое предупреждение при чужом claim и жёсткий блок мутирующего Git при чужом активном шаге. | medium | Clean-room | абстрактные сигнатуры `ToolPort` неизменны |
| `W044-09` | tools/edit | Подключить `shell_hints` (`shell-mismatch-hint` + нативные подсказки) в наблюдения `LocalPort` и опциональный `hashline`-режим в `edit`. | low | MIT / Apache-2.0 | полная обратная совместимость `edit` |

## Блок 4 — Electron UI: безопасность карточек P0, запас бандла, sidecar IPC и E2E (5)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-20` | desktop/xss/p0 | Исправить P0-6 в `InteractiveReplyCard.tsx` и `LocalReplyCard.tsx`: заменить regex `sanitizeCardHtml` на DOM `<template>` allowlist, убрать `script-src 'unsafe-inline'`, ужесточить `if (!frameWin \|\| ev.source !== frameWin) return;`, перевести `LocalReplyCard` iframe строго в `sandbox=""` (кнопки снаружи iframe). | high | MIT | закрывает XSS и подмену `postMessage` |
| `W044-10` | desktop/bundle | Разгрузить `index-*.js` (сейчас `498.58 kB` / лимит `500 kB`) ниже `320 kB`: `manualChunks` (`vendor-react`, `vendor-icons`) в `vite.config.ts` + `React.lazy` для `RightTabbedPane`, `ShiftPanel`, `CommandPalette` и динамический импорт `FakeCycleTransport` (`build-verify: ok`). | low | MIT | запас > 180 kB до лимита |
| `W044-11` | desktop/sidecar | Исправить P0-7 и P1-7: парсить `/btw` до `if (realTarget)` в `Composer.tsx`, добавить `btw` RPC в `sidecar.py` + `bridge-contract.json` + `StudioShell.tsx`; пробросить реальные `FileClaimInfo[]`, `summary_card.suggestions`, `WorkerIdleClassifier` (`status.idle` / `stalled`) и `checkpoint`/`rolledBackAfterId` через `sidecar.py`. | medium | MIT / Apache-2.0 | сохранить Electron-only `contextBridge` контракт |
| `W044-21` | desktop/perf | Исправить P1-7 и P2-4 в renderer: фильтрация истёкших claims (`expiresAt <= now`) в `fileClaims.ts`, убрать двойной вызов `buildCheckpoints()` в `ConversationPane`/`CheckpointRail`, добавить deps в `keydown` `useEffect` (`StudioShell.tsx:123`), вынести единый `selectionchange` в `ThreadLog` (`ConversationPane.tsx:48`). | low | MIT | устраняет лишние подписки и перерисовки |
| `W044-12` | desktop/e2e | Добавить Playwright / Electron E2E-тесты на сквозные потоки: `/btw` во время реального цикла + Escape-стек, «Цитировать в ввод», `SuggestionChips`, `CheckpointRail` (с `rolledback` и порядком Tab), `FileClaimBadge`, `stalled` статус и XSS-защиту карточек. | low | MIT | зелёные в `desktop-renderer` и `desktop-native` |

## Блок 5 — Сквозная приёмка, Crash Recovery и гигиена репозитория (3)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-22` | recovery/wiring | Подключить `crash_recovery.py` (`recover_interrupted_session` / `unknown_outcome`, запрет слепого авто-реплея B30) в `cli.py` `resume` / `AgentLoop` и `shadow_git.py` опционально в `snapshot.py`/`rewind.py`. | medium | MIT | без авто-реплея in-flight вызовов |
| `W044-13` | tests/e2e | Написать сквозной интеграционный набор (`harness/tests/test_v0144_e2e_wiring.py`), проверяющий реальные цепочки `CLI → AgentLoop → LocalPort → Session → sidecar`, плюс прогон `nightly.yml` (live при обновлённом ключе или `http-502`). | low | MIT | числа строго из машинных источников |
| `W044-14` | hygiene | Добавить безопасный скрипт `scripts/cleanup-worktrees.sh` для уборки слитых worktree (`/home/deck/.cache/sqwidix-v0140/w-*`) и старых `impl/*`-веток, а также очистить локальный gitignored кэш `harness-app/src-tauri/target/`. | low | MIT | только слитые ветки, без удаления чужой работы |

## Вне автоприёмки (только по отдельному запросу владельца)

- `S136-08` (внешний SWE-bench-адаптер) — не включается без отдельного решения владельца.
- Удаление старых Draft-релизов `v0.1.0`–`v0.1.4.0.2` в GitHub — только по отдельному решению владельца.

## Правила серии

- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только MIT/Apache-2.0/BSD; все `UX-only` пункты пишутся чистой комнатой с нуля.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []`.
- Десктопный стек: Electron-only (`harness-app/`); матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений, внутренняя версия `0.1.15`, тег `v0.1.4.4`).
- Перед тегом: волны до 3 параллельных субагентов в `impl/0.1.4.4-<зона>`, последовательный merge, локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, независимая проверка Draft Release; публикация — отдельно.
