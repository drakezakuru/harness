# 0.1.4.4 — план версии (сквозная интеграция 0.1.4.1–0.1.4.3, запас Electron-бандла и боевая обкатка)

Интеграционная версия после серии `0.1.4.1`–`0.1.4.3` (93 реализованных пункта): подключает все новые автономные модули в живые CLI-команды, `AgentLoop`, `LocalPort` и Electron sidecar/UI, освобождает запас главного renderer-чанка (`index.js`, сейчас `498.58 kB` при лимите `500 kB`) и добавляет сквозные E2E-тесты без новых внешних зависимостей (`dependencies = []`).

Машинный источник: [decisions.json](./decisions.json). Всего пунктов: **14**.

## Блок 1 — Сквозная связка в CLI и `sqwidix chat` (4)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-01` | cli/trust | Подключить в `sqwidix trust allow` фазу discovery (`discover_workspace_trust_risks` + `format_trust_discovery_summary`) с терминальной санитизацией (`terminal_sanitize`), выбор глубины доверия `--scope folder\|parent\|session` и явные неинтерактивные флаги `--approve`/`--no-approve`. | low | MIT / Apache-2.0 | не трогать 9 core-команд в `cli_parser.py` — `trust` в `cli_extras.py` |
| `W044-02` | cli/doctor | Подключить в `sqwidix doctor` флаг `--verify-sandbox` (`verify_sandbox_boundaries` + `SandboxCompleteness`), диагностику конфликтов хоткеев `/keys` (`diagnose_keymap_conflicts`) и zero-cost проверку доступности эндпоинтов (`build_doctor_endpoints_section`), с поддержкой `--json`. | low | MIT / Apache-2.0 | без платных генераций (zero-cost) |
| `W044-03` | cli/plugins | Подключить `McpLedger` в жизненный цикл `sqwidix plugins install`/`uninstall` (приоритет пользовательских MCP-серверов, чистка только записей удаляемого плагина, проверка хешей расширений на старте) и флаг `--deep` в `sqwidix plugins inspect` (AST-подсказки). | medium | MIT / Apache-2.0 | сохранить полную обратную совместимость `plugins_store` |
| `W044-04` | chat | Подключить в `sqwidix chat` команды `/memory inbox` (`list`/`show`/`dry-run`/`approve`/`reject`, opt-in off по умолчанию), `/memory export\|import` (`MEMORY.md` + FTS5), единый `/rewind` (`conversation_and_files`/`conversation_only`/`files_only`, `/resume save <tag>`, `fork`) и не-мутирующую подсказку раскладки `EN <-> RU` (`layout_recovery`). | low | Apache-2.0 / Clean-room | `layout_recovery` не изменяет исходный промпт пользователя |

## Блок 2 — Сквозная связка в `AgentLoop`, `LocalPort` и `mcp_stdio` (5)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-05` | loop/preflight | Подключить детерминированный `Zero-Step Preflight` (`preflight.detect`, `<150ms`, `0` шагов LLM по A20) перед 1-м ходом `AgentLoop` и адаптацию edit-подсказок под семейство активной модели (`edit_hints`) без перезаписи системного промпта с диска внутри tool-цикла (`PromptPrefixPin`). | low | Clean-room | строго read-only preflight |
| `W044-06` | loop/sprint | Подключить опциональный `Sprint`-режим (`--sprint-seconds` в CLI и `Deps.sprint_pacer` в `AgentLoop`) с аннотацией шагов `[time: elapsed, left]` строго по времени/шагам A20 и сохранением состояния в чекпоинте. | low | Clean-room | без токен-лимитов (A20) |
| `W044-07` | security/mcp | Подключить `SecretManager` / destination-bound `SecretMasker` (`secret_tags`) на границе хоста и локальных MCP-серверов (`mcp_stdio`), чтобы модель видела только плейсхолдеры/HMAC-теги, а сырые секреты подставлялись только локально с обязательной очисткой вывода. | medium | Apache-2.0 / Clean-room | ключи не персистятся; fail-closed при отсутствии approval |
| `W044-08` | tools/claims | Подключить `FileClaimStore` и `git_guard` в `LocalPort`: мягкое предупреждение при правке файла с активным чужим claim и жёсткий отказ мутирующих Git-команд (`commit`/`stash`/`restore`/`checkout`/`switch`/`reset`/`rebase`/`merge`/`cherry-pick`/`clean`) при активном чужом шаге в той же папке. | medium | Clean-room | сигнатуры абстрактных методов `ToolPort` не менять (`test_port_surface.py`) |
| `W044-09` | tools/edit | Подключить `shell_hints` (`shell-mismatch-hint` + подсказки нативных действий вместо `cat`/`grep`/`find`) в наблюдения `LocalPort` и опциональный `hashline`-режим в `edit` с отказом при рассинхроне хэша строки. | low | MIT / Apache-2.0 | opt-in флаги, полная обратная совместимость `edit` |

## Блок 3 — Electron UI: запас бандла, sidecar IPC и E2E (3)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-10` | desktop/bundle | Разгрузить главный renderer-чанк `harness-app/dist/renderer/assets/index-*.js` (сейчас `498.58 kB` при жёстком лимите `500 kB`) через `React.lazy` для `CommandPalette`, панелей инспектора и вспомогательных диалогов, доведя размер `index-*.js` ниже `420 kB` с сохранением `build-verify: ok`. | low | MIT | без изменения UX и фокуса |
| `W044-11` | desktop/sidecar | Пробросить в Electron ↔ sidecar реальные `FileClaimInfo[]` (для `FileClaimBadge`), реальные события шагов (для `CheckpointRail`) и живой `/btw` из `BtwPopover` в `btw.py` (`_DenyAllToolset`, max 2 steps A20). | medium | MIT / Apache-2.0 | сохранить Electron-only контракт и `contextBridge` изоляцию |
| `W044-12` | desktop/e2e | Добавить Playwright / Electron E2E-тесты для сквозных пользовательских потоков `0.1.4.2`–`0.1.4.3`: `/btw` popover + Escape-стек, «Цитировать в ввод», `SuggestionChips`, `CheckpointRail` (с проверкой порядка Tab к «К последним») и `FileClaimBadge`. | low | MIT | зелёные в `desktop-renderer` и `desktop-native` |

## Блок 4 — Сквозная приёмка и гигиена репозитория (2)

| id | область | изменение | риск | лицензия | примечание |
|---|---|---|---|---|---|
| `W044-13` | tests/e2e | Написать сквозной интеграционный набор (`harness/tests/test_v0144_e2e_wiring.py`), проверяющий реальные цепочки `CLI → AgentLoop → LocalPort → Session → sidecar` для всех связок Блоков 1–2, плюс прогон `nightly.yml` (в live-режиме при обновлённом ключе или `http-502` fallback). | low | MIT | все числа строго из машинных источников |
| `W044-14` | hygiene | Добавить скрипт/процедуру уборки устаревших worktree (`/home/deck/.cache/sqwidix-v0140/w-*`) и локальных `impl/*`-веток после слияния, а также почистить локальный gitignored кэш `harness-app/src-tauri/target/` на рабочем хосте. | low | MIT | не удалять активные/неслитые ветки без проверки |

## Вне автоприёмки (только по отдельному запросу владельца)

- `S136-08` (внешний SWE-bench-адаптер) — не включается в `0.1.4.4` без отдельного решения владельца.
- Удаление старых Draft-релизов `v0.1.0`–`v0.1.4.0.2` в GitHub — только по отдельному решению владельца.

## Правила серии

- A20: бюджеты — только время (`seconds`) и шаги (`steps`/`cycles`), токен-лимитов нет.
- Лицензии: код только MIT/Apache-2.0/BSD; все `UX-only` пункты пишутся чистой комнатой с нуля.
- Ядро `harness/pyproject.toml` сохраняет `dependencies = []`.
- Десктопный стек: Electron-only (`harness-app/`); матрица 8/8 (`scripts/run-bench-matrix.sh --print-plan`); Draft Release Electron-only (8 вложений, внутренняя версия `0.1.15`, тег `v0.1.4.4`).
- Перед тегом: `PHASES.md`, волны до 3 параллельных субагентов в `impl/0.1.4.4-<зона>`, последовательный merge, локальный + CI-гейт (`acceptance.yml` 5/5 + `nightly.yml`), `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md` + `WORK.md`, независимая проверка Draft Release; публикация — отдельно.
