# Sqwidix v0.0.3 — Пошаговый план реализации (`V3-P0` .. `V3-P4`)

План синхронизирован с решениями [`V3-D1`..`V3-D4`](./README.md), каталогом [`BUG-01`..`BUG-31`](./BUGS.md) и ограничениями из [SESSION-HANDOFF.md](./SESSION-HANDOFF.md). Приоритет — довести **CLI + Electron + live LLM smoke** до рабочего состояния (Phases 0–3), затем — Tauri Rust и упаковка (Phase 4).

## Хост приёмки Phases 0–3

**Все прогоны — на `amazon-kokoleka` (AWS EC2 Ubuntu), не на машине владельца и не на `upcloud-3`.** Это решение владельца от 2026-12-02 заменяет прежний маршрут тестирования из корневого `AGENTS.md` для этого плана. Используем SSH-алиас `amazon-kokoleka` и отдельную рабочую копию под непривилегированным пользователем. Рецепт подготовки и команды — в [SESSION-HANDOFF.md §4](./SESSION-HANDOFF.md#4-карта-окружения-и-команды-проверки).

- **Phases 0–1:** на сервере выполняются Python-гейты, проверка сгенерированных правил и документации, subprocess-тест с mock HTTP LLM, `typecheck` и Vitest. Mock слушает `127.0.0.1` сервера и не требует открывать порт наружу.
- **Phase 2:** там же выполняются сборка, Chromium E2E и отдельный `_electron.launch` E2E с настоящим Python sidecar; нативное окно запускается под `xvfb-run -a`, не заменяется браузерным тестом.
- **Phase 3:** `harness run`, `live_eval` и настоящее окно Electron под Xvfb работают на том же сервере в отдельном временном воркспейсе; реальный провайдер — только `https://api.zakapi.tech/v1`. Для live-прогона требуется отдельно подготовленный ключ `0600` вне checkout. Если SSH, окружение или ключ недоступны, соответствующий гейт оставляем незакрытым, без автоматического переноса на другой хост.

---

## Phase 0 — Закрытие всех `34` падений полного `pytest`

**Цель:** довести Python test suite до `0 failed` без нарушения контрактов `v0.0.2`.

- **`V3-P0-01` — Восстановить `Question.from_dict` (`BUG-06`, 6 тестов):**
  - Файлы: `harness/src/harness/intake.py:63-102`, `tests/test_intake.py`.
  - Действие: вынести `assess_prompt_completeness` ниже `Question.from_dict` (не дублировать уже существующий метод на строках `92-101`).
- **`V3-P0-02` — Починить `breakage_report.py` + `loop.py` (`BUG-07`, 6 тестов):**
  - Файлы: `harness/src/harness/breakage_report.py:220-252`, `harness/src/harness/loop.py:946-953`, `tests/test_breakage_*.py`.
  - Действие: корректно обработать `self._publish is None` в `_deliver()` (сохраняя `delivered=False` в `notify_delivery()` для `test_cli_diagnostics_p1_5.py:64-66`), и разрулить столкновение `B1` `guard_reason` с `test_breakage_watchdog.py:35`.
- **`V3-P0-03` — Починить `project_intake` (`:`) и `chat` REPL (`BUG-09`, 5 тестов):**
  - Файлы: `harness/src/harness/project_intake.py:65`, `harness/src/harness/tui/chat_repl.py:239,289-291`, `harness/tests/conftest.py:133`, `tests/test_chat_repl_local_regressions.py`, `tests/test_cli_full.py`.
  - Действие: добавить `":"` в `strip(...)` в `project_intake.py:65`, обновить stale `'never'` в `test_chat_repl_local_regressions.py:261` и REPL-тесты под `careful`/`intake_turn`, **не ломая** `test_intake_cli.py:102-148`.
- **`V3-P0-04` — Обновить `11` CLI-тестов под fail-closed `--mode careful|ultra` и `4` контрактных теста (`BUG-19`, `V3-D2`):**
  - Файлы: `tests/test_cli_project.py` (7), `tests/test_budget_pre_http.py` (2), `tests/test_cli_diagnostics_p1_5.py` (1), `tests/test_cli_full.py:85` (1), `tests/test_progress_heartbeat.py:66`, `tests/test_skills.py:105`, `tests/test_memory_integration.py:65`, `tests/test_config_cli.py:59`.
- **`V3-P0-05` — Изолировать серверные тесты (`BUG-19`, `2` + `4` файла):**
  - Файлы: `harness/pyproject.toml`, `tests/test_hparity_e2e_acceptance.py` и `test_{offline_worker,persistent_worker,server_worker_lifecycle,port_surface}.py`.
  - Действие: пометить тестом маркером `server_deps` (`fastapi`/`pydantic`/`sqlalchemy`), не пряча под этот маркер ни один локальный/CLI тест.

**Gate Phase 0:** `pytest -m "not server_deps"` → **`0 failed`** (число `skipped` <= `1`, только `live_eval`), `pytest tests/test_self_install*.py` → PASS, `./scripts/gen_secret_paths.py --check` → `0`, `./scripts/check-docs` → `0`.

---

## Phase 1 — Кросс-граничные контракты и сквозная интеграция CLI / Sidecar

**Цель:** устранить все рассинхроны Python ↔ Bridge ↔ Protocol и подключить все модули `v0.0.2` в реальный CLI/Sidecar.

- **`V3-P1-00` — Починить `bridge-contract.json` правила параметров и `HttpModel.check()` (`BUG-20`, `BUG-27`):**
  - Файлы: `harness-app/src/shared/bridge-contract.json`, `harness-app/tests/contract.test.ts`, `harness/tests/test_desktop_bridge_protocol.py`, `harness/src/harness/model.py:128-138`, `harness/src/harness/config.py:338-344`.
  - Действие: добавить `"planBeforeEdit": "bool"`, `"resume": "bool"`, `"reason": "text:200"` в `"params"` и обязательную проверку полноты схемы; исправить `HttpModel.check()` чтобы HTTP `401/403/404` возвращали `False` (а при желании — поддержать безопасную проверку токена); определиться со строгим `HARNESS_API_KEY=...` в `read_secret_file` (и обновить доки).
- **`V3-P1-01` — Единый 3-way snapshot/diff/rollback (Python как single source of truth) (`BUG-01`, `BUG-10`):**
  - *(Объединяет бывшие `V3-P1-01` и `V3-P1-04`.)*
  - Файлы: `harness/src/harness/{snapshot.py,rollback.py,loop.py,sidecar.py,cli.py}`, `harness-app/src/main/cycle/supervisor.ts`, `tests/fixtures/bridge/`.
  - Действие: снимать `create_snapshot` после `plan.approve` / перед первой правкой; хранить `WriteJournal` внутри каталога цикла (включая `plan_before_edit` exec-фазу и `read_only`); добавить CLI `harness cycle snapshot|diff|rollback [--apply] --json`; маппить `"revert_agent" ↔ "restore"`; делегировать `supervisor.ts` `cycle.diff`/`rollbackPreview`/`rollback` к Python CLI (поддержав существующий `tests/bridge.test.ts:287`).
- **`V3-P1-02` — `ResilientModel` + `CircuitBreaker` в `sidecar.py` без двойного `usage` (`BUG-08`):**
  - Файлы: `harness/src/harness/sidecar.py:40, 306-310, 394`, `harness/src/harness/model.py:336-342`.
  - Действие: обернуть `HttpModel` в `ResilientModel` + `CircuitBreaker` (+ `FallbackModel`), **отфильтровать `"usage"`** при пробросе `ResilientModel.on_event` (чтобы избежать двойного счёта с `_SidecarModelProxy._after_model_call`).
- **`V3-P1-03` — Протокол и runtime: `plan_before_edit`, `ask_user`, `question.answered`, `findings`, `findings.triage`, `full`-mode `confirm`, `expires_at` (`BUG-04`, `BUG-24`, `BUG-25`, `BUG-30`):**
  - Файлы: `harness/src/harness/{sidecar.py,loop.py,cycle_protocol.py,findings.py,verification.py,reviewer.py,arbiter.py}`, `harness-app/src/main/cycle/{protocol.ts,supervisor.ts,normalizer.ts}`, `tests/fixtures/protocol/`.
  - Действие:
    - Ввести в протокол и золотой корпус фикстур `question.answered`, выход из `waiting_plan`, и событие/поля `findings` + легальное состояние для review → `findings.triage` (`BUG-24`).
    - Реализовать `_handle_findings_triage` в `sidecar.py` (`BUG-04`), встроить `VerificationRunner`, `ReviewerSession` и `ArbiterEscalator` в конец цикла.
    - Исправить `plan_before_edit` (`-plan<n>`, синхронный `session_id`/`session_dir` для `-exec`, planning prompt и `files_planned`/`risks`), убрать дублирующий вызов `question_store.ask(...)`, разделить таймаут вопросов и `permission_timeout_s`, исправить `expires_at` и передавать `confirm` в `full` режиме (`BUG-25`, `BUG-30`).
- **`V3-P1-04` — Проектные роли `.harness/roles/` и изоляция битых `.md` (`BUG-05`):**
  - Файлы: `harness/src/harness/{subagent_registry.py,sidecar.py,cli.py,loop.py}`, `harness-app/src/main/cycle/supervisor.ts:856`.
  - Действие: пробросить `<workspace>/.harness/roles` во все 3 точки вызова (`sidecar.py:653, 405`, `loop.py:1086, 1131`), валидировать frontmatter при `roles.save`, изолировать повреждённый файл (чтобы один плохой `.md` не валил весь каталог), и не полагаться только на `parents[3]` в wheel-сборке.
- **`V3-P1-05` — Единый `GlobalCycleRegistry` (схема + безблокировочный lock) и `stop-all` (`BUG-22`):**
  - Файлы: `harness/src/harness/{cycle.py,sidecar.py,cli.py}`, `harness-app/src/main/cycle/registry.ts:20-123`.
  - Действие: до включения глобального реестра в `sidecar.py` унифицировать формат `active-cycles.json` и убрать синхронный `2000ms` busy-wait / `unlinkSync` из `registry.ts`; добавить `harness cycle ls` и `harness cycle stop-all`.
- **`V3-P1-06` — Встроить `NetworkGate`, `ProjectMemoryStore`, `SkillsProgressiveIndex`, `load_project_commands`, `McpGate` и CLI `diagnostics` / `export` (`BUG-26`):**
  - Файлы: `harness/src/harness/{cli.py,sidecar.py,tools.py}`.
  - Действие: подключить `NetworkGate` в `sidecar.py` и `cli.py:500-501`, передать память/скиллы/команды/MCP в `Deps.shared` и `ToolPort`, добавить `harness diagnostics` и `harness cycle export`. *(Новые CLI-команды для `ideas.py` и `remote_mode.py` отложены за рамки `v0.0.3` по фокусу `V3-D3`.)*

**Gate Phase 1:** полный `pytest -m "not server_deps"` PASS + сквозной тест на живом subprocess `harness sidecar` + mock HTTP LLM PASS + `harness-app` `pnpm run typecheck` и `vitest run --no-file-parallelism` PASS (включая `protocol-contract.test.ts` и `contract.test.ts`).

---

## Phase 2 — Electron Main + Renderer ↔ Реальный Sidecar

**Цель:** полностью живой Electron-десктоп на реальном `sidecar.py` и подтверждённый `_electron.launch` E2E.

- **`V3-P2-01` — Профиль модели (`configFor`), `desktop.toml`, жизненный цикл `cycle.start`, shutdown race и Electron main (`BUG-03`, `BUG-11`, `BUG-12`, `BUG-13`, `BUG-14`, `BUG-21`, `BUG-28`, `BUG-31`):**
  - Файлы: `harness-app/src/main/{bridge.ts,index.ts,store.ts,cycle/sidecar-process.ts,cycle/supervisor.ts}`, `harness-app/vite.config.ts:6`.
  - Действие:
    - Хранить профиль модели в main (`ShellStore` / отдельное хранилище) + создавать `desktop.toml` + писать `[model]` (`base_url`, `model`, `key_file`) в `configFor()`; добавить RPC настройки/проверки модели и picker `0600` файла ключа (только существующие типы правил `contract.rs`).
    - Оставить `cycle.start` как `kind: "stream"`, удерживать `streamId` на `subscribeFollow` до терминального события цикла и вызывать точечный `cycle.stop` при `stream.stop` (`BUG-03`).
    - Запретить сброс `step` в backpressure (`supervisor.ts:174`), искать dev `.venv` в `findCli()`, держать redacted-хвост `stderr` строго внутри main/`diagnostics.bundle` по правилу `N4` (`BUG-11`, `BUG-12`).
    - Исправить гонку закрытия окна (`!isDestroyed()` в `index.ts:141`, дожидаться закрытия sidecar-процесса, передать `unlockPrompt`), реализовать полный `exportCycle` и реальный MCP probe, добавить все `node:*` built-ins в `vite.config.ts:6` (`BUG-13`, `BUG-14`, `BUG-28`, `BUG-31`).
- **`V3-P2-02` — Реальный event reducer в `CycleProvider` + `PlanCard` revise + живой Composer UX (`BUG-02`, `BUG-23`, `BUG-29`):**
  - Файлы: `harness-app/src/renderer/cycle/{store.tsx,reducer.ts,components/*}`, `harness-app/src/renderer/{studio.tsx,shell/ConversationPane.tsx,shell/Composer.tsx}`.
  - Действие: подписаться на `client.onEvent(...)`, убрать вызовы `fakeTransport.*` в `real` mode, вызывать `cycle.status` **только** при `engineMode === "real"` (правило `studio-settings.test.tsx:225-250`); перевести `Steer plan` в `PlanCard` на `approvePlan(..., "revise")`; отдать единый `DesktopClient` через `useStudio()`; убрать дефолт `folderId="local-studio"`; показывать `RpcError`, добавить выбор `network`, передачу `limitsJson`, кнопку `Resume`, реальный статус вместо `Offline · local simulation`, и steer активного цикла через `Composer`.
- **`V3-P2-03` — Подключить все `9` host RPC в UI + 3-way Rewind UI (`BUG-15`, `BUG-17`):**
  - Файлы: `harness-app/src/renderer/cycle/components/{RewindTimeline.tsx,DiffHunkComments.tsx,CyclePanel.tsx,StatusCard.tsx}`, `harness-app/src/renderer/settings/SettingsView.tsx`.
- **`V3-P2-04` — Заменить хардкод в `6` разделах `Settings` с сохранением `!native` fallback (`BUG-16`):**
  - Файлы: `bridge-contract.json`, `bridge.ts`, `supervisor.ts`, `SkillsSection.tsx`, `HooksSection.tsx`, `McpSection.tsx`, `CommandsSection.tsx`, `SubagentsSection.tsx`, `DataMemorySection.tsx`.
  - Важно: использовать только существующие `ParamRule` из `src-tauri/src/contract.rs` и сохранять дефолтный fallback при `!native` для `tests/ui/settings-*.test.tsx` / `slash-commands.test.tsx` / `cycle-subagents.test.tsx`.
- **`V3-P2-05` — Онбординг провайдера + code splitting (один чанк для `SettingsView`) (`BUG-17`, `BUG-21`, `BUG-31`):**
  - Файлы: `ModelsPolicySection.tsx`, `GeneralSection.tsx`, `App.tsx`, `scripts/verify-build.mjs`.
  - Действие: UI-форма `base_url` / `model` / `key_file` (`0600`) / `Test model` / переключатель `sqwidix:cycles_real`; lazy-чанки для `SettingsView` целиком (не внутренние вкладки!), `StudioDiffViewer`, `RewindTimeline`; добавить жёсткую проверку размера чанков `< 500 kB` в `scripts/verify-build.mjs`.
- **`V3-P2-06` — Реальный `_electron.launch` E2E тест против живого `sidecar.py` + mock HTTP LLM (`BUG-31`):**
  - Файлы: `harness-app/e2e-electron/cycle-real-sidecar.spec.ts` (отдельно от Chromium `playwright.config.ts`), `harness-app/package.json` (`test:e2e:electron`).
  - Действие: запуск настоящего Electron (`_electron.launch` на `dist/main/index.cjs`) против локального mock HTTP LLM: выбор папки → настройка модели → `Start` → `plan` → `revise` → `approve` → `ask_user` → `edit` → `diff` → `rollbackPreview/apply` → `export` → `diagnostics.bundle` → close & resume.

**Gate Phase 2:** `pnpm run typecheck` PASS, `vitest run --no-file-parallelism` PASS, `pnpm run build` PASS (с `< 500 kB` проверкой в `verify-build.mjs`), `pnpm run test:e2e` (Chromium) PASS и `pnpm run test:e2e:electron` (`_electron.launch` + реальный `sidecar.py`) PASS.

---

## Phase 3 — Живой LLM smoke на `https://api.zakapi.tech/v1` + Evidence v0.0.3

**Цель:** доказать работу CLI и живого Electron-окна на реальном API, с реальными тестами без заглушек.

- **`V3-P3-01` — Реализовать настоящий `live_eval` тест и прогнать CLI smoke (`BUG-31`, `V3-D4`):**
  - Файлы: `harness/tests/test_roles_eval_benchmark.py:66-69`.
  - Действие: заменить `pass` заглушку в `test_live_eval_contour_placeholder` на реальный opt-in eval (активируется через `HARNESS_LIVE_CONFIG`, не unconditional skip при заданном конфиге); прогнать `harness run --mode careful` и `pytest -m live_eval` против `https://api.zakapi.tech/v1` с внешним `0600` ключом (`HARNESS_API_KEY=...`).
- **`V3-P3-02` — Живой smoke реального Electron-окна против `https://api.zakapi.tech/v1`:**
  - Действие: запустить Electron (`DISPLAY` или `xvfb-run -a`), настроить endpoint и `key_file` (`0600`), выполнить реальный цикл с правкой в песочнице, проверить diff/rollback/export/diagnostics и clean close + resume.
- **`V3-P3-03` — Зафиксировать `docs/sqwidix-v0.0.3/ACCEPTANCE-EVIDENCE.md`:**
  - Записать хост `amazon-kokoleka`, идентификатор проверяемого снимка, команды, результаты фаз `0–3` и HTTP 200 без утечки ключей. Проверить отсутствие `sk-...` во всём репо и артефактах `diagnostics.bundle`. Отдельно указать незакрытые гейты, если прогон не состоялся.

**Gate Phase 3:** все фазы `0–3` зелёные, `live_eval` не пустой `pass`, в отчётах и бандлах `0` секретов.

---

## Phase 4 *(отложено после Electron по `V3-D1`)* — Tauri Rust Supervisor, WebKitGTK и пакеты

- **`V3-P4-01`:** Восстановить `rustup`/`cargo`/`rustc` на хосте и в CI; довести `cargo check` и `cargo test --test parity` до PASS.
- **`V3-P4-02`:** Заменить заглушку в `harness-app/src-tauri/src/bridge.rs:447-456` на полноценный Rust sidecar-супервизор и host RPC в паритете с Electron.
- **`V3-P4-03`:** Живой WebKitGTK window smoke и сборка Linux AppImage / `.deb` / Tauri bundle в чистом окружении.

*(Переименование `D10` вынесено в `v0.0.4`, `D23` `board-narrator` не выполняется — `V3-D3`.)*
