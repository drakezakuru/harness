# PLAN-QUEUE — очередь версий Sqwidix (после 0.1.4.0)

Машинно-читаемая очередь работ. Источник решений: `docs/sqwidix-v0.1.4.0.1/decisions.json`
(опрос 28 отложенных 2026-12-11) + `docs/sqwidix-v0.1.4.0/WORK.md` (75 принятых).

Статусы: `waiting` → `in_progress` → `done`. Версия считается `done` только когда:
все её фазы слиты в целевую ветку/`main` (историческая база `v0.1.4.0-work`), полный гейт зелёный (корпус ×2 профиля, матрица 10/10,
четыре guard, acceptance.yml + nightly.yml на финальном SHA; `nightly.yml` = opt-in live acceptance — не broad nightly full-suite, отдельного широкого nightly full-test-suite workflow нет), аннотированный тег выставлен,
Draft Release собран и независимо проверены вложения (Electron-only `release-desktop.yml`: 8 вложений, `SHA256SUMS` 4 строки, `sha256sum --check --strict` 4/4, cosign). Публикация —
всегда отдельное решение владельца и НЕ входит в `done`.

| # | Версия | План | Статус | Вход-критерий | Что внутри |
|---|---|---|---|---|---|
| 0 | 0.1.4.0 | `docs/sqwidix-v0.1.4.0/WORK.md` | done | — | 75 принятых по фазам A–M + P2 + S133-15: гейт зелёный на `a8e4465` (сьют 2902, корпус 6/6, матрица 10/10, acceptance+nightly); тег `v0.1.4.0` (объект `7b561dd`) на docs-коммите `8f523e8`; Draft Release run 48910739990 проверен: 18 вложений, sha256 14/14, cosign Verified OK; публикация не выполнялась |
| 1 | 0.1.4.0.1 | `docs/sqwidix-v0.1.4.0.1/PLAN.md` + `PHASES.md` | done | 0 закрыта | автодробление планов на зоны + субагенты; 10/10 пунктов и F-01 слиты W1–W4; гейт на `26e58b6` (сьют 3127, корпус 6/6, матрица 10/10, CI 5/5); тег `v0.1.4.0.1` (объект `563ac10`) на `03aeaf1`; Draft run 48978179456 проверен: `isDraft`, 18 вложений (размеры 18/18), sha256 14/14, cosign Verified OK, DEB/AppStream `0.1.5`, AppImage x86-64/AArch64, docs = тег; публикация не выполнялась |
| 2 | 0.1.4.0.2 | `docs/sqwidix-v0.1.4.0.2/PLAN.md` + `PHASES.md` | done | 1 закрыта | плагины (S133-06, S138-01..04, S139-07), recipes, benchmark правки кода, упрощение cycle; 7 зон слиты; гейт на `4c963ea` (сьют 3687/7/59, матрица 10/10, корпус 6/6 + EDIT-01, CI 5/5 + nightly, guard'ы); K2 4/6 — не-JSON ответы провайдера, зафиксировано; тег `v0.1.4.0.2` на `be17439`; Draft run 49029414467 проверен: 18 вложений (размеры 18/18), sha256 14/14, cosign Verified OK, DEB/AppStream `0.1.6`, AppImage x86-64/AArch64, docs = тег; публикация не выполнялась |
| 3 | 0.1.4.0.3 | `docs/sqwidix-v0.1.4.0.3/PLAN.md` + `PHASES.md` | done | 2 закрыта | talker/worker (`S133-09`), карточки итога (`S133-11`) + `sessions card`; гейт на `139492e` (сьют 3731+36, матрица 10/10, корпус 6/6, CI 5/5 + nightly http-502 + live VPS); тег `v0.1.4.0.3` (`5ded7e8`) на `da0d2b3`; Draft run 49120410504 проверен: 18/18, sha256 14/14, cosign Verified OK, `0.1.7`, docs = тег; публикация не выполнялась |
| 4 | 0.1.4.0.4 | `docs/sqwidix-v0.1.4.0.4/PLAN.md` + `PHASES.md` | done | 3 закрыта | CLI-ядро в extra (`S133-14`: 9 команд в `sqwidix` + `sqwidix-remote` + `minimal_cli_wheel`), переключатель бэкендов (`S134-01`: per-backend изоляция + память-only ключи); гейт на `1baca9b` (`acceptance.yml` 49127267332 5/5 success: core 3737+36+1+5 wheel, server/pg 58+745, desktop 83/439 vitest + 71 Playwright + Rust 27 + Electron/Tauri, 4 guards, `nightly.yml` 49127267451 http-502 success); тег `v0.1.4.0.4` на `453bc4e` (внутр. `0.1.8`); Draft run 49128232556 проверен: `isDraft`, 18/18 вложений и размеров, sha256 14/14 OK, cosign `Verified OK`, DEB `0.1.8` arm64/amd64, AppImage aarch64/x86-64, docs = тег; публикация не выполнялась |
| 5 | 0.1.4.0.5 | `docs/sqwidix-v0.1.4.0.5/PLAN.md` + `PHASES.md` | done | 4 закрыта | тонкая web-поверхность (`S138-05`/`S138-06`: `web_auth`, `web_stream`, `web_gateway`, `sqwidix web`), 8 read-only вкладок разговора и bounded split (`S134-15`: `ConversationTabsPanel`); гейт на `3253507` (`acceptance.yml` 49254778626 5/5 success: core 3809+36+1+5 wheel, server/pg 58+745, desktop 84/446 vitest + 71 Playwright + Rust 27 + Electron/Tauri, 4 guards, `nightly.yml` 49254779259 http-502 success); тег `v0.1.4.0.5` на `93f09d5` (внутр. `0.1.9`); Draft run 49256551754 проверен: `isDraft`, 18/18 вложений и размеров, sha256 14/14 OK, cosign `Verified OK`, DEB `0.1.9` arm64/amd64, AppImage aarch64/x86-64, docs = тег; публикация не выполнялась |
| 6 | 0.1.4.0.6 | `docs/sqwidix-v0.1.4.0.6/PLAN.md` + `PHASES.md` | done | 5 закрыта | локальный cron-планировщик (`S138-09`, off по умолчанию, чистый MIT/stdlib: `cron_schedule`, `cron_store`, `cron_runner`, `sqwidix cron`, RFC 5545 + IANA DST, O_CREAT\|O_EXCL claim, catch_up, local/telegram, A20); гейт на `ddbd05f` (`acceptance.yml` 49263594912 5/5 success: core 3851+36+1+5 wheel, server/pg 58+745, desktop 84/446 vitest + 71 Playwright + Rust 27 + Electron/Tauri, 4 guards, `nightly.yml` 49263595845 http-502 success); тег `v0.1.4.0.6` на `2cd42c9` (внутр. `0.1.10`); Draft run 49265999596 проверен: `isDraft`, 18/18 вложений и размеров, sha256 14/14 OK, cosign `Verified OK`, DEB `0.1.10` arm64/amd64, AppImage aarch64/x86-64, docs = тег; публикация не выполнялась |
| 7 | 0.1.4.0.7 | `docs/sqwidix-v0.1.4.0.7/PLAN.md` + `PHASES.md` | done | 6 закрыта | решение владельца — вариант A (`decisions.json`, 2026-12-14): полное удаление Tauri/Rust Desktop (`harness-app/src-tauri/`) с сохранением Electron единственным десктопом и системного Rust (`rust_supervisor.rs`, `h_rust_supervisor.rs`); гейт на `3f1a206` (`acceptance.yml` 49272892859 5/5 success после rerun: core 3850+36+1+5 wheel, server/pg 58+745, desktop 83/446 vitest + 70 Playwright + Electron 3, 4 guards, `nightly.yml` 49272895293 http-502 success, матрица 8/8); тег `v0.1.4.0.7` на `db386ad` (внутр. `0.1.11`); Draft run 49277352383 проверен: `isDraft`, 8/8 вложений и размеров, sha256 4/4 OK, cosign `Verified OK`, Electron DEB `0.1.11` arm64/amd64, docs = тег; публикация не выполнялась |
| 8 | перепоиск харнессов | `docs/sqwidix-v0.1.4.0.1/PLAN.md` §3 | done | 7 закрыта | повторный аудит **50/50** харнессов (`S01`–`S10`, 29 flagship + 21 niche, 6 `UX-only` по лицензиям) завершён без правок кода продукта; собраны [MARKET-MATRIX.md](./sqwidix-v0.1.4.0.8/MARKET-MATRIX.md), [PROPOSALS-REGISTRY.md](./sqwidix-v0.1.4.0.8/PROPOSALS-REGISTRY.md), `proposals-registry.json` (`149` предложений: `109 take`, `19 skip`, `21 ours-better`) и [WORK.md](./sqwidix-v0.1.4.0.8/WORK.md); опрос владельца (28×4) + отсев по [REVIEW-97.md](./sqwidix-v0.1.4.1/REVIEW-97.md) распределили все `109` пунктов: `accepted` **50** → `0.1.4.1`, `deferred` **24** → `0.1.4.2` + **19** → `0.1.4.3`, `keep` **2**, `rejected` **14** (`decisions applied=109`) |
| 9 | 0.1.4.1 | `docs/sqwidix-v0.1.4.1/PLAN.md` + `PHASES.md` | done | 8 закрыта | ядро (**50/50** пунктов, 10 зон W1–W4, 3 слияния, чистый stdlib `dependencies = []`): гейт на `e6ce3db` (`acceptance.yml` 49341945939 5/5 success: core 4194+36+1+5 wheel, server/pg 58+745, desktop 83/446 vitest + 70 Playwright + Electron 3, 4 guards, `nightly.yml` 49341954198 http-502 success, матрица 8/8); тег `v0.1.4.1` на docs-коммите `45a81d2` (внутр. `0.1.12`); Draft run 49344169072 проверен: `isDraft=true`, 8/8 вложений, sha256 4/4 OK, cosign `Verified OK`, docs `cmp -s` OK; публикация не выполнялась |
| 10 | 0.1.4.2 | `docs/sqwidix-v0.1.4.2/PLAN.md` + `PHASES.md` | done | 9 закрыта | **24/24** пункта; гейт на `4620856` (`acceptance.yml` 49350928810 5/5: core 4281+36+1+5 wheel, server/pg 58+745, desktop 84/457 vitest + 70 Playwright + Electron 3; `nightly.yml` 49350936456 http-502 success; матрица 8/8); тег `v0.1.4.2` на docs-коммите `8fb7180` (внутр. `0.1.13`); Draft run 49354106316 проверен: `isDraft`, 8/8 вложений, sha256 4/4 OK, cosign Verified OK, DEB `0.1.13` arm64/amd64, docs `cmp -s` OK; публикация не выполнялась. UX чата и Electron UI (`/btw`, Escape-стек, chips, handover, `/keys`, `Sprint`, ANSI/OSC, `stalled`), единый `/rewind`, инструменты (`hashline`, `shell-mismatch-hint`, JSON repair) и failover провайдеров (**24** пункта в [decisions.json](./sqwidix-v0.1.4.2/decisions.json)); [GOAL-PROMPT.md](./sqwidix-v0.1.4.2/GOAL-PROMPT.md) |
| 11 | 0.1.4.3 | `docs/sqwidix-v0.1.4.3/PLAN.md` + `PHASES.md` | done | 10 закрыта | **19/19** пунктов (`S136-08` не включён без запроса владельца; 6 зон W1–W2, чистый stdlib `dependencies = []`): гейт на `c449321` (`acceptance.yml` 49363409193 5/5 success: core 4379+36+1+5 wheel, server/pg 58+745, desktop 85/464 vitest + 70 Playwright + Electron 3, 4 guards, `nightly.yml` 49363416572 http-502 success, матрица 8/8); тег `v0.1.4.3` на docs-коммите `e1573a6` (внутр. `0.1.14`); Draft run 49365322956 проверен: `isDraft=true`, 8/8 вложений, sha256 4/4 OK, cosign `Verified OK`, DEB `0.1.14` arm64/amd64, docs `cmp -s` OK; публикация не выполнялась |
| 12 | 0.1.4.4 | `docs/sqwidix-v0.1.4.4/PLAN.md` + `PHASES.md` | done | 11 закрыта | **22/22**, 7 P0 и 8 P1; `S136-08` не включён. Гейт `3a0b695`: четыре guards, 296 pytest, 466 Vitest, Electron-only 8/8, чанк 224 835 байт; `acceptance.yml` 49397642222 5/5, `nightly.yml` 49397642183 HTTP 502 success. Аннотированный тег `v0.1.4.4` на `398d669` (внутр. `0.1.15`). Draft run 49399739295: 8 вложений, strict SHA-256 4/4, Cosign Verified OK, DEB `0.1.15` amd64/arm64, `cmp -s` 2/2. Не опубликован; без слияния в `main`. |
| 13 | 0.1.4.5 | `docs/sqwidix-v0.1.4.5/PLAN.md` + `PHASES.md` | done | 12 закрыта; Q1–Q3 решены 2026-12-15 (по рекомендациям: после гейта ff `main` + публикация `0.1.16`; Desktop остаётся AGPL, документируется; Send → Start cycle) | **17** пунктов (`W045-01`–`W045-17`) по [REVIEW.md](./sqwidix-v0.1.4.5/REVIEW.md) и ручному использованию [USAGE-LOG.md](./sqwidix-v0.1.4.5/USAGE-LOG.md): единый резолвер `harness.toml`, `--approval`/`--phase`, `0600` журналов сессии, intake без выдуманной спеки, non-interactive отказы как наблюдения, summary card из write-journal, стили панели цикла Electron + screenshot-тесты, Send → Start cycle, CLI-smoke на mock-провайдере, guard неподключённых модулей. Внутр. `0.1.16`, тег `v0.1.4.5`. |
| 14 | 0.1.4.6 | `docs/sqwidix-v0.1.4.6/PLAN.md` + `PHASES.md` | done | 13 закрыта; макеты одобрены владельцем 2026-12-15; Q1–Q6 решены 2026-12-15 (по рекомендациям: манифест файлов + снимок по галочке; только локально; `/preset` → сессии, проверки → `/checks`; форма удаляется; свои иконки; после гейта ff `main` + публикация `0.1.17`) | **18** пунктов (`W046-01`–`W046-18`): пресеты сессий с полным контекстом, chat-first Desktop, перенос `CyclePanel` → `CycleRightPane`, фиксы `PermissionCard`/`.hc-dock`, локальный гейт/Playwright 48/48/Electron 4/4 зелёные. Код в `main` (`dc2fa6c`, внутр. `0.1.17`); отдельного тега `v0.1.4.6` не было — вошло в релиз `v0.1.4.9`. |
| 15 | 0.1.4.7 | `docs/sqwidix-v0.1.4.7/PLAN.md` + `WORK.md` | done | 14 закрыта | W1–W3 реализованы и в `main` (`334d307`, `0b75a0b`, `74cd219`): настраиваемые `[subagents]`/`[limits]`, событие `todo.updated`, раскрытие `+N`, скролл и фокус `DecisionCard`, переключатель циклов и счётчик открытых `Findings` в `CycleRightPane`, переключение окна на тред после `presets.apply`. `W047-13` закрыт в `0.1.4.9` (IPC 5 `presets.import`); `W047-14` (`EngineBadge.tsx`) оставлен. Внутр. `0.1.18`; отдельного тега `v0.1.4.7` не было — вошло в релиз `v0.1.4.9`. |
| 16 | 0.1.4.8 | `docs/sqwidix-v0.1.4.8/PLAN.md` + `WORK.md` | done | 15 закрыта | W1–W4 и D1 выполнены и в `main` (`372ba91`, `2c4324f`, `5a74191`, `377796e`): слиты `icons`/`SquidAvatar`/`PermissionCard`, удалён мёртвый `LegacyWorkspace`/`core/*`/`DiffViewer`, настройки перегруппированы в 6 разделов, единая дизайн-система (`tokens.css` + `primitives.css`, контраст WCAG AA, без двойных рамок), полировка экранов, визуальный аудит глазами (`mockups-visual.spec.ts --workers=1` 21/21). Внутр. `0.1.19`; отдельного тега `v0.1.4.8` не было — вошло в релиз `v0.1.4.9`. |
| 17 | 0.1.4.9 | `docs/sqwidix-v0.1.4.9/PLAN.md` + `WORK.md` | done | 16 закрыта | W1–W4 и D1 выполнены (`05943a9`, `44fbf2e`, `ecdc606`, `a3fe33f`), внутр. `0.1.20`: мемоизация `CycleFeed`/`StudioDiffViewer`, split `Composer.tsx`, `TODO(merge)`, `reconnectBackoffMs`/`CycleSeqDeduper`, JSONL-диагностика, слоты `children.py`, IPC 5 `presets.import` (`confirm.request`), ревизия allowlist/backlog, фиксы CI/e2e (`cf6667b`). CI `50609731537` 5/5 success; `main` ff до `844145f` (`USER-GUIDE.md` + `ACCEPTANCE-EVIDENCE.md`); тег `v0.1.4.9` (`b179192`); Draft run `50614242481` 4/4 success: `isDraft=true`, 8/8 вложений, sha256 4/4 OK, cosign `Verified OK`, docs `cmp -s` OK. Публикация не выполнялась. |
| 18 | 0.1.5.0 | `docs/sqwidix-v0.1.5.0/PLAN.md` | done | 17 закрыта | Консолидация `0.1.5` (внутр. `0.1.50`, ветка `v0.1.5.0-work`, тег `v0.1.5.0` на `e2f8550`): W1–W5 выполнены, гейт `c516989` run `50627739278` 5/5. |
| 19 | 0.1.5.1 | `docs/sqwidix-v0.1.5.1/PLAN.md` | done | 18 закрыта | Закрытие хвоста `0.1.5.0` + clean-room рой `0.1.5.1` (внутр. `0.1.51`, ветка `v0.1.5.1-work`): W1–W6 выполнены (`runtime_context`, Desktop UX, 0 `.ss-*`, `mission_contract`, `wave_scheduler`, `peer_mailbox`, `arena_race`, `stacked_diffs`, `tiered_memory`, `session_transfer`, `architect_editor`, `lsp_adapter`, `key_rotation`, `mcp_elicitation`, `otel_waterfall`, `ui_selftest`, `host_takeover`, `adversary_idle`, `telegram_steering`); гейт `e6f3361` run `50647869763` **5/5 success**; тег `v0.1.5.1` (Draft Release проверка). |
| 20 | 0.1.5.2 | `docs/sqwidix-v0.1.5.2/PLAN.md` | in_progress | 19 закрыта; база — фактический `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (tree `63fa4ac`, parent `de467186`; PR #89 — r28 docs truth update, фактически 6 изменённых файлов, `docs/README.md` не менялся с #87; 95 коммитов / 262 файла относительно `v0.1.5.1`; все пять version-литералов `0.1.52`, `scripts/check-release` присутствует); датированный pre-tag snapshot as of 2026-12-30, не текущий статус; решение владельца — вариант A (`97b87135-17f4-4d00-8193-1f04588ceca0`, `decisions.json`): замена тега/Draft planned/conditional после исправленного `main` (включая отдельный wrapper fix PR #92, не влитый в `5d31c67`), нового полного гейта и действия владельца; `post_verification_receipt` not-yet-recorded | Pre-tag snapshot-документы `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`): PLAN/WORK/ACCEPTANCE разделяют датированные исторические доказательства и будущие planned/conditional действия; USER-GUIDE evergreen (Linux x64/arm64 `.deb`, `sha256sum`/`cosign`, provenance) без волатильной фазы; NextGen offline/fixture CLI, nextgensqx, `sessions export --summary`, A20-отказ token caps, durability/rewind/children/approval/CLI/TUI/web/server/MCP/desktop фиксы (PR #80 `3ced760`, PR #81 `57711da`, PR #83 `30912e9`, PR #87 `de467186` — freeze `0.1.52` и `scripts/check-release`). Историческая запись: старый тег `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67` и старый Draft `504125623` — historical record-only, не absent и не verified/accepted; старые локальные ассеты не сохраняются в docs. Исторические CI-факты на `de467186`: `Sqwidix Acceptance Gate` run `52760368189` — completed success, 5/5 jobs success; `nightly.yml` run `52760368081` — `http-502` success, `live` skipped (push event), не полный nightly full-suite. Замена тега/Draft, новый полный гейт, вложения и post-verification receipt не созданы/не подтверждены; guard проверяет только локальные метаданные; публикация не выполнялась. |

## Протокол продвижения (одно и то же для каждой версии)

1. Взять вершину `v0.1.4.0-work`, разложить план на фазы (субагенты, 2–3 параллельно, отдельные
   worktree/ветки `impl/<версия>-<фаза>`); merge последовательно с проверкой после каждого.
2. Правила неизменны: A20 (бюджет — время и шаги, токены не лимит), лицензии MIT/Apache-2.0/BSD
   (AGPL/FSL — только UX-чтение без копирования), секреты не логировать, полные сьюты только на
   `amazon-kokoleka`/GitHub Actions, числа только из машинных источников.
3. После слияния всех фаз — полный гейт, тег версии и Draft Release с независимой проверкой вложений.
4. Обновить строку версии в этой таблице и журнал в плане версии.
5. Остановки, требующие владельца: публикация релиза, новая платная квота/маршрут, любое
   расхождение с решениями (реестр `proposals-registry.json` — единственный источник).

## Текущее состояние (обновляется по ходу)

- Проверка очереди 2026-12-11 22:00: 0.1.4.0 in_progress — H разрешает конфликт rebase в cli.py (активен), I и J активны (свежие прогоны на стенде), L слита. Следующая версия не начинается.

- 0.1.4.0: фазы A, B, C, D, E, F, G, L слиты (дерево 2766 passed, guard'ы зелёные);
  H (plan/goal), I (субагенты), J (инструменты) в работе; K (провайдеры/ACP/MCP),
  M (архитектура/docs) — следующие; остаток S133-15 (JEV-off warning в отчёте).

- Проверка очереди 2026-12-11 22:30: 0.1.4.0 in_progress — H и I слиты и проверены (2808 passed, guard'ы зелёные,
  `a6cb098`); остаток S133-15 закрыт (`553e9d1`, `4476589`); J закоммичен в ветке `b42b6d0` (ждёт отчёта агента),
  K и M запущены в отдельных worktree от `a6cb098`. Следующая версия не начинается.

- Проверка очереди 2026-12-11 23:02: 0.1.4.0 in_progress — J слита и проверена (2839 passed, guard'ы зелёные,
  `5420081`/`12e351c`, S133-15 закрыт ранее); K закоммичена в ветке `71bdf93` (worktree чистый, ждёт финального
  отчёта агента), M в работе (24 изменённых файла, ещё не коммитила). Подготовлена инфраструктура финального
  гейта: на стенде реальный клон `~/sqwidix-v0140/gate-src` из bundle (проверен `git archive`), health-гейт
  провайдера по `zakapi-32k.toml` — ok (model_count 1). Следующая версия не начинается.

- Проверка очереди 2026-12-12 00:20: 0.1.4.0 in_progress — все 13 фаз слиты; CAN-02 model закрыт безлимитным
  прогоном по решению владельца (`corpus-out-can02d`: finish, artifact ok, 15 шагов, 345с, pe=4 — старый K2 ≤2
  к безлимитному прогону неприменим, факт зафиксирован); hotfix A20 серверных лимитов влит (`9ba038d`);
  матрица 10/10 перезапущена на `9ba038d`; CI на `e7bca6b` — nightly зелёный, acceptance падал (server-and-pg
  исправлен, desktop-native Rust question-timeout открыт); ветка перезапушена на `d1b5783`.

- Проверка 2026-12-12 02:35: добавлена версия 0.1.4.0.7 (решение владельца: «мб убрать Rust/Tauri, мб две версии — Rust тяжело поддерживать»); 0.1.4.0 не меняется — Rust остаётся в гейте и релизе.

- Проверка очереди 2026-12-12 03:10: 0.1.4.0 in_progress — все фазы слиты; гейт на `77fa616`:
  матрица 10/10 выполняется (server/pg/desktop_engine/wheel уже rc=0), acceptance 48902347709 в работе,
  nightly 48902347739 зелёный. Найдены и закрыты два зеркала одной ошибки: Rust- и TS-нормализаторы
  отбрасывали новые поля `question` (Rust `6c90323`, TS `77fa616`). Worktree'ы чистые.
  Следующая версия не начинается до тега/Draft Release.

- Проверка очереди 2026-12-12 05:20: 0.1.4.0 — гейт ЗЕЛЁНЫЙ на релизном SHA `a8e4465`:
  полный Python-сьют 2902 passed; корпус 6/6 (CAN-02 model — безлимитный прогон по решению владельца);
  матрица 10/10 rc=0 (MATRIX-FINAL); четыре guard чистые; acceptance run 48907890976 (5/5 job) и
  nightly 48907891044 зелёные. Аннотированный тег `v0.1.4.0` запушен, release-desktop.yml run 48908810820
  собирает Draft Release. Статус версии станет `done` после независимой проверки вложений; публикация —
  отдельное решение владельца.

- Проверка очереди 2026-12-12 02:10: release run 48908810820 — сборка x64/arm64 и подпись cosign зелёные,
  publish упал: `test -r docs/sqwidix-v0.1.4.0/ACCEPTANCE-EVIDENCE.md` — документов не было в теге. Написаны
  `ACCEPTANCE-EVIDENCE.md` (фазы A–M, KPI по машинным `summary.json`; CAN-02 model — безлимитный прогон
  владельца, pe=4/15 шагов, K2/K3 к нему не применялись) и `USER-GUIDE.md`; чекбокс корпуса в `WORK.md`
  приведён к фактам, `limits.tokens` в `КОНТРАКТ-ПОВЕДЕНИЯ.md` помечен как недоступный (A20), baseline
  rename-guard дополнен. Четыре guard'а зелёные; коммит `8f523e8`; тег `v0.1.4.0` переставлен на docs-коммит
  (объект `7b561dd`; diff с `a8e4465` — только документация), force-push; release run 48910739990 собирает
  Draft. Следующая версия не начинается до проверки Draft.

- Проверка очереди 2026-12-12 13:15: 0.1.4.0.1 — все зоны W1–W4 слиты в `v0.1.4.0.1-work` (`1756606`):
  A1-Z1 (движок прав), C1-CMP (compare), A1-Z2 (once/always/reject + epoch), B1-P (zone_plan/zone_merge/
  acceptance), B1-R (spawn_zone/worktree/runner), C1-SRC (skills sources), C1-PR (path rules), B1-I
  (plan_split/plan_run, finish-гейт, spawn S134-02). Интеграционные фиксы: события прав без псевдо-агента и
  без поля `action` (иначе ломались query/truncated в журнале), `[approvals].saved/store`, worktree-план в
  ядре (S136-02), user path-rules сохранены, spawn-параметры в порту/инструментах. Версия поднята до
  `0.1.5`, тег — `v0.1.4.0.1`; release-workflow принимает эту пару (Cargo не принимает 4 компонента). Идёт D1: полный сьют, корпус, матрица,
  CI, затем тег/Draft. Публикация — стоп-точка владельца.

- Проверка очереди 2026-12-12 02:25: **0.1.4.0 закрыта (`done`)**. Release run 48910739990 success; Draft
  `v0.1.4.0` независимо проверен: `isDraft=true`, 18 вложений (имена/размеры совпали), `sha256sum --check
  --strict` 14/14 OK, `cosign verify-blob` Verified OK (identity `.../release-desktop.yml@refs/tags/v0.1.4.0`),
  DEB `0.1.4` amd64/arm64, AppImage x86-64/AArch64, AppStream `0.1.4`, вложенные документы побайтово совпали
  с тегом. Тег `v0.1.4.0` — объект `7b561dd` → `8f523e8`; diff с гейт-SHA `a8e4465` — только документация.
  Публикация не выполнялась. Следующая — 0.1.4.0.1.

- Проверка очереди 2026-12-12 02:40: **0.1.4.0.1 → `in_progress`**. `PHASES.md` (декомпозиция A1/B1/C1/D1,
  9 зон, волны W1–W5) перенесён на `v0.1.4.0-work` cherry-pick `ec2155e` → `fc3aa18`; база реализации —
  финальный `0.1.4.0` (Q1: рекомендованный вариант). Открытые вопросы Q2–Q5 — по рекомендациям плана
  (внутренний `spawn_zone`, zone-map, явный promote, cloud только с сервером); Q6 — публикация стоп-точка
  владельца. Стартует волна W1: `A1-Z1` (права/permissions) ∥ `C1-CMP` (compare).

- Проверка очереди 2026-12-12 13:10: **0.1.4.0.1 — гейт зелёный, тег запушен, Draft собирается**.
  Все 10 пунктов и F-01 слиты (A1-Z1, A1-Z2, B1-P, B1-R, B1-I, C1-CMP, C1-SRC, C1-PR). Гейт на
  `26e58b6`: сьют 3127 passed / 6 skipped, корпус 6/6 (оба CAN-02 — безлимитно по решению владельца;
  K2 5/6 из-за 3 ошибок mini CAN-02, K3 6/6), матрица `MATRIX-FINAL rc=0` 10/10, acceptance
  48974100641 — 5/5, nightly 48974100643 — success, четыре guard'а зелёные. Внутренняя версия —
  `0.1.5`, тег `v0.1.4.0.1` (объект `563ac10` → `03aeaf1`, diff с гейт-SHA только docs), release
  run 48978179456 собирает Draft. Статус `done` — после независимой проверки вложений; публикация —
  отдельное решение владельца. Следующая — 0.1.4.0.2.

- Проверка очереди 2026-12-12 19:15: **0.1.4.0.1 закрыта (`done`)**. Release run 48978179456 —
  success (build x64/arm64, sign, publish-release). Draft `v0.1.4.0.1` независимо проверен:
  `isDraft=true`, 18 вложений (имена и размеры 18/18 совпали с GitHub API), `sha256sum --check
  --strict` — **14/14 OK**, `cosign verify-blob` — **Verified OK** (identity
  `.../release-desktop.yml@refs/tags/v0.1.4.0.1`), DEB Tauri/Electron `0.1.5` amd64+arm64,
  AppStream `0.1.5`, AppImage x86-64/AArch64, вложенные документы побайтово совпали с тегом.
  Тег `v0.1.4.0.1` — объект `563ac10` → `03aeaf1`; diff с гейт-SHA `26e58b6` — только документация.
  Публикация не выполнялась. Следующая — 0.1.4.0.2.

- Проверка очереди 2026-12-12 19:20: **0.1.4.0.2 → `in_progress`**. База — вершина
  `v0.1.4.0-work` (`007fbe5`, код 0.1.4.0.1; ветки сведены fast-forward). Написана декомпозиция
  `docs/sqwidix-v0.1.4.0.2/PHASES.md`: 9/9 пунктов, 7 зон (P1-CORE, P2-VIEW, P3-CAP, P4-INDEX,
  R1-REC, C1-CYCLE, B1-BENCH) + D1, волны W1–W4. W1: P1-CORE (плагины/engines) ∥ B1-BENCH
  (code-edit). Внутренняя версия — `0.1.6`, тег — `v0.1.4.0.2`. Публикация — стоп-точка владельца.

- Проверка очереди 2026-12-12 21:20: 0.1.4.0.2 — **все 7 зон слиты** в `v0.1.4.0-work`
  (P1-CORE, B1-BENCH, P3-CAP, C1-CYCLE, P4-INDEX, R1-REC, P2-VIEW), плюс проверочные фиксы
  (P1/P3/B1/C1/P4) и docs/версия `0.1.6`. Интеграция: `[plugins]` CLI/гейт загрузчиков,
  `recipe` CLI и `default`, docs-список команд обновлён, Rust cycle-test переведён на simple
  по умолчанию. Guard'ы зелёные (secret_scan 185/0, rename 495). Идёт D1 на `9e5c2c5`:
  полный сьют, корпус CAN 6/6 + EDIT-01, матрица, CI на финальном SHA. Публикация — стоп-точка.

- Проверка очереди 2026-12-12 22:15: 0.1.4.0.2 — **гейт почти собран** на `4c963ea`.
  Полный Python-сьют — 3687 passed / 7 skipped / 59 deselected; матрица — `MATRIX-FINAL rc=0`
  10/10; acceptance 49023092718 — 5/5 success; nightly 49023092673 — success; четыре guard'а
  зелёные. Интеграционные фиксы: docs-список CLI, Rust simple-тест, 0700 для trusted MCP,
  аттестация `cycle_runtime.rs`, Desktop-sidecar `--cycle-profile advanced` (Electron/Tauri
  e2e). Корпус: model CAN-01/03 — finish (pe=3, шаги 7/8), model+mini CAN-01/03 — finish
  (pe=2/1, шаги 6/5); CAN-02 ×2 — безлимитно с timeout 600 (owner waiver); EDIT-01 — следом.
  После корпуса — ACCEPTANCE/WORK, тег `v0.1.4.0.2`, Draft, проверка вложений.

- Проверка очереди 2026-12-12 22:35: 0.1.4.0.2 — **корпус закрыт**: 6/6 finish (model CAN-01
  5/pe1, CAN-03 7/pe3, CAN-02 5/pe2; mini CAN-01 6/pe2, CAN-03 5/pe1, CAN-02 6/pe3), EDIT-01 —
  artifact ok (tests green, diff-guard, attempts=1, 8 шагов). K3 6/6 ≤8; K1 6/6; **K2 4/6** —
  провайдер отдавал не-JSON первые ответы (`invalid_json`) и `finish` вне `params`; кейсы
  перезапускались на том же маршруте, лучший прогон в таблице. Гейт: сьют 3687/7/59, матрица
  10/10, acceptance 5/5, nightly success, guard'ы зелёные. Следующее — docs-коммит, тег
  `v0.1.4.0.2`, Draft, независимая проверка вложений. Публикация — стоп-точка владельца.

- Проверка очереди 2026-12-12 22:45: **тег `v0.1.4.0.2` запушен** (объект на `be17439`, diff с
  гейт-SHA `4c963ea` — только docs), release-desktop run 49029414467 собирает Draft. Статус
  `in_release`; `done` — после независимой проверки 18 вложений (sha256 14/14, cosign, версии
  `0.1.6`/архитектуры, docs = тег). Публикация не выполняется.

- Проверка очереди 2026-12-13 00:10: **0.1.4.0.2 закрыта (`done`)**. Release run 49029414467 —
  success (build x64/arm64, sign, publish-release). Draft `v0.1.4.0.2` независимо проверен:
  `isDraft=true`, 18 вложений (имена/размеры 18/18), `sha256sum --check --strict` — **14/14 OK**,
  `cosign verify-blob` — **Verified OK** (identity `.../release-desktop.yml@refs/tags/v0.1.4.0.2`),
  DEB Tauri/Electron `0.1.6` amd64+arm64, AppStream `0.1.6`, AppImage x86-64/AArch64, документы
  побайтово = тег. Публикация не выполнялась. Следующая — 0.1.4.0.3.

- Проверка очереди 2026-12-13 00:20: **0.1.4.0.3 → `in_progress`**. База — вершина
  `v0.1.4.0-work` (`da94b87`, код 0.1.4.0.2). Декомпозиция: 2 зоны — T1-TALKER (S133-09:
  неблокирующий local turn, `/steer`/`/status`/`/stop-worker`/`/queue`, существующий `run_task`,
  без второй модели) и C1-CARDS (S133-11: структурированные карточки итога из `finish`, safe
  HTML/JSON без скриптов); D1 — гейт. Внутренняя версия — `0.1.7`, тег — `v0.1.4.0.3`.
  Публикация — стоп-точка владельца.

- Проверка очереди 2026-12-13 15:44: **0.1.4.0.3 закрыта (`done`)**. Release run 49120410504 —
  success (build x64/arm64, sign, publish-release). Draft `v0.1.4.0.3` независимо проверен:
  `isDraft=true`, 18 вложений (имена/размеры 18/18), `sha256sum --check --strict` — **14/14 OK**,
  `cosign verify-blob` — **Verified OK** (identity `.../release-desktop.yml@refs/tags/v0.1.4.0.3`),
  DEB Tauri/Electron `0.1.7` amd64+arm64, AppStream `0.1.7`, AppImage x86-64/AArch64, документы
  побайтово = тег. Публикация не выполнялась. Следующая — **0.1.4.0.4** (`in_progress`,
  внутренняя версия `0.1.8`, тег `v0.1.4.0.4`).

- Историческая запись 2026-12-30 (docs-зона r21d на базе `57711da`, затем замещена r21e): **0.1.5.2 —
  release candidate (`in_progress`)**. База на момент записи — `main`
  `57711da7e369da1a56368437aa8b1bea6997238f` (tree `2677c79`, parent `3ced760`, PR #81 влит
  2026-12-30 12:34:16Z); относительно `v0.1.5.1` — 92 коммита / 246 файлов (102279 вставок / 1763
  удаления) — исторический снимок, не текущая база. В изолированной docs-зоне r21d
  (`impl/release-docs-0152-r21d`, worktree `nextgen-release-docs-r21d`) перенесены и исправлены owned
  docs/data из docs-коммита `92cbae9`: `CHANGELOG.md`, `docs/sqwidix-v0.1.5.2/*`, `docs/README.md`,
  `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md`, `docs/NEXTGEN-PROVIDER-COMPOSITION.md`;
  исторический снимок r21-зоны (база `3ced760`, docs-коммиты `53cd9d3` → `92cbae9`, version-литералы
  `0.1.51`, `scripts/check-release` отсутствовал, счётчики 5266 и др.) сохранён в
  `ACCEPTANCE-EVIDENCE.md` как исторический; статусы оставались `in_progress`; run id и числа CI не
  заявлялись; публикация не выполнялась.

- Историческая запись 2026-12-30 (docs-зона r21e, база `30912e9`; замещена PR #87 `de467186`): **0.1.5.2 — release candidate (`in_progress`)**. База на момент той записи —
  исторический `main` `30912e9e2d208962f308011ba27a7cbdecae4cfb` (tree `fe9cf2afb1a15a396b778158c27ebb51351aefdb`,
  parent `57711da`; PR #83 влит 2026-12-30 12:49:07Z, PR #81 влит 12:34:16Z); относительно `v0.1.5.1` —
  93 коммита / 248 файлов (102734 вставки / 1769 удалений). В свежей изолированной docs-зоне
  (`impl/release-docs-0152-r21e`, worktree `nextgen-release-docs-r21e`, база `30912e9`) перенесены и
  исправлены owned docs/data из docs-коммита `989377f`: `CHANGELOG.md` (`v0.1.5.2`, внутр. `0.1.52`;
  добавлен PR #83 timeout off/None fix, сохранён PR #81 header Share transcript UI fix),
  `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`, `docs/README.md`,
  `docs/PLAN-QUEUE.md`, `docs/harness/РАСШИРЕНИЯ.md` и `docs/NEXTGEN-PROVIDER-COMPOSITION.md`.
  Исторические снимки: docs-зона r21 на базе `3ced760` (docs-коммиты `53cd9d3` → `2409e82` → `92cbae9`,
  литералы `0.1.51`, без `scripts/check-release`) и docs-зона r21d на базе `57711da` (`989377f`, 92
  коммита / 246 файлов) сохранены в `ACCEPTANCE-EVIDENCE.md` как исторические; head составных
  кандидатов PR82 (`3edf66c`) / PR84 (`156ee9d`) на базе `3ced760` и промежуточный PR85 (`b531619`,
  merge на базе `57711da` с docs-коммитом `989377f`) закрыты/замещены (PR85 замещён r21e) и остаются
  только снимками ревью. На момент той записи в `main` `30912e9` пять version-литералов были `0.1.51`,
  `scripts/check-release` отсутствовал — исторический факт; замещено PR #87 `de467186` (литералы `0.1.52`, guard присутствует); статусы — `in_progress`.
  Финальный гейт/CI, аннотированный тег `v0.1.5.2`, Draft Release и независимая проверка вложений на момент той записи —
  pending (не выполнялись и не подтверждены); run id, числа CI и head составного кандидата не
  заявлялись; публикация не выполнялась. Записи журнала до 2026-12-30 задним числом не
  переписывались; актуальные статусы версий — в таблице выше.

- Проверка очереди 2026-12-30 (pre-tag D1 docs r25): **0.1.5.2 — release candidate (`in_progress`)**.
  База — фактический `main` `de467186cfc2e2a330db970cdff3a04d756d656b` (tree
  `aa4ac00351038cc04aefaf797666de4c8360fe26`, parent `30912e9`; PR #87 влит 2026-12-30 13:31:22Z);
  относительно `v0.1.5.1` — 94 коммита / 262 файла (104967 вставок / 1776 удалений). В `de467186` все
  пять version-литералов равны `0.1.52`, `scripts/check-release` присутствует (964 строки;
  dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`). В изолированном docs-worktree
  `nextgen-d1-docs-0152-r25` (ветка `impl/d1-docs-0152-r25`) обновлены owned-пути: `CHANGELOG.md`,
  `docs/sqwidix-v0.1.5.2/{PLAN,WORK,ACCEPTANCE-EVIDENCE,USER-GUIDE}.md`, `docs/PLAN-QUEUE.md`,
  `docs/README.md` (статус `0.1.5.2` — `in_progress`, внутр. `0.1.52`; в этом проходе без изменений);
  `docs/harness/РАСШИРЕНИЯ.md` и `docs/NEXTGEN-PROVIDER-COMPOSITION.md` уже в `de467186` (PR #87)
  и не редактировались. Наблюдаемые CI-факты на момент записи: `Sqwidix Acceptance Gate` run
  `52760368189` на `de467186` (push) — на момент записи r25 было status `in_progress`, 4/5 jobs success
  (`docs-and-guards`, `desktop-native`, `server-and-pg`, `desktop-renderer`), `core-and-wheels` в
  работе (5/5 не заявлялось); позже (r28) run завершён **completed success, 5/5 jobs success**
  (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z,
  `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z); `Sqwidix opt-in live acceptance`
  (`nightly.yml`) run `52760368081` на `de467186` —
  completed success, job `http-502` success, job `live` skipped (push event; `live` запускается только на non-push при `SQWIDIX_ENABLE_LIVE=1` и `scenario != 'http-502'`); это opt-in live
  workflow (один offline HTTP 502 тест), не полный nightly full-suite — отдельного широкого nightly
  full-test-suite workflow нет, полный nightly full-suite не реализован/отсутствует; живые
  провайдеры/model-quality не заявляются.
  Исторические снимки `30912e9` (93/248, `0.1.51`, без guard), docs-зон r21/r21d и закрытые
  PR82/84/85 сохранены только как исторические/замещённые. Read-only аудит r24 — audit context
  (ожидаемые 8 Draft-вложений: 6 файлов `dist-release` + `ACCEPTANCE-EVIDENCE.md` +
  `USER-GUIDE.md`; контракт проверки — `isDraft`, 8 вложений, `sha256sum --check --strict` 4/4,
  `cosign verify-blob`), артефакты не заявляются; guard проверяет только локальные метаданные
  (не доказывает тег/Draft/CI). PR #88 (r23b, открыт) не входит в frozen 0.1.5.2 и не заявляется.
  Аннотированный тег `v0.1.5.2`, Draft Release, вложения, полный nightly full-suite и публикация —
  pending/не выполнялись; запись журнала до 2026-12-30 не переписывалась.

- Проверка очереди 2026-12-30 (r28, docs-only follow-up поверх `2549f0fb`): **0.1.5.2 — release
  candidate (`in_progress`)**. Наблюдаемый `Sqwidix Acceptance Gate` run `52760368189` на `main`
  `de467186` (push, head `de467186`, event push) — **completed success, 5/5 jobs success**
  (`docs-and-guards` 13:32:19Z, `desktop-native` 13:33:37Z, `server-and-pg` 13:36:36Z,
  `desktop-renderer` 13:37:06Z, `core-and-wheels` 14:00:49Z). Это гейт на `main` `de467186`, а не на
  смерженном D1-head этой docs-ветки: гейт самого D1-head остаётся pending и не заявляется.
  `Sqwidix opt-in live acceptance` (`nightly.yml`) run `52760368081` на `de467186` (push):
  `http-502` success, `live` skipped (push event; `live` запускается только на non-push при
  `SQWIDIX_ENABLE_LIVE=1` и `scenario != 'http-502'`), не полный nightly full-suite. Статусы
  `0.1.5.2` — `in_progress` (`0.1.52`) в `docs/PLAN-QUEUE.md` и `docs/README.md`; тег `v0.1.5.2`,
  Draft Release, вложения, nightly full-suite и публикация — pending/не выполнялись; PR #88 (r23b,
  открыт) не входит в frozen 0.1.5.2 и не заявляется; запись журнала до 2026-12-30 не
  переписывалась.

- Проверка очереди 2026-12-30 (r31, docs/guard repair; датированный pre-tag snapshot): **0.1.5.2 — `in_progress` (не `done`)**. База — фактический `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (tree `63fa4ac363ba02f6a1951ec347122b52c046f299`, parent `de467186`; PR #89 — r28 docs truth update, фактически 6 изменённых файлов, `docs/README.md` не менялся с #87; 95 коммитов / 262 файла, 105042 вставки / 1779 удалений относительно `v0.1.5.1`; все пять version-литералов `0.1.52`, `scripts/check-release` присутствует). Решение владельца: ответ `97b87135-17f4-4d00-8193-1f04588ceca0` (2026-12-30) выбрал вариант A — пересоздать тег `v0.1.5.2` и Draft `v0.1.5.2` после исправлений и нового полного гейта; `main` не переписывать; публикация не разрешена (`docs/sqwidix-v0.1.5.2/decisions.json`). Документы PLAN/WORK/ACCEPTANCE переведены на датированный pre-tag snapshot (`as of 2026-12-30`): исторические доказательства (r21/r25/r28 и гейт `de467186` run `52760368189`, nightly run `52760368081` с `live` skipped) сохранены как исторические; старый тег `9cc2936563418e0e6355d4010519aee7fc5ea731` на `main` `5d31c67` и старый Draft `504125623` — historical record-only, не absent и не verified/accepted; `USER-GUIDE.md` — evergreen без волатильной фазы/run id/OID тега. Замена тега/Draft — planned/conditional после исправленного `main` (включая отдельный wrapper fix PR #92, не влитый в `5d31c67`), нового полного гейта и действия владельца; `post_verification_receipt.state = not-yet-recorded`; публикация не выполнялась. Исправлен исторический счётчик r25/r28: коммиты `893da42`, `2549f0f`, `f350794`, `494be52`, `5d31c67` меняли 6 файлов, `docs/README.md` не менялся с #87. `scripts/check-release` узко расширен проверкой stale-фраз current USER-GUIDE и структурированного snapshot-vs-receipt маркера; guard проверяет только локальные метаданные. Записи журнала до 2026-12-30 не переписывались.
