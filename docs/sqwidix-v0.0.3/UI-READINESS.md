# Harness Desktop UI Readiness Audit (v0.0.2 -> v0.0.3)

> **Исторический снимок v0.0.2 → v0.0.3.** Это входной аудит до исправлений, не текущий статус Electron/Tauri. Подтверждённые сценарии Electron — в [приёмке v0.0.3](ACCEPTANCE-EVIDENCE.md), оставшиеся пробелы Tauri — в [аудите v0.0.4](../sqwidix-v0.0.4/TAURI-READINESS.md).

> По решению **`V3-D1`** сначала доводим **Electron Desktop UI ↔ реальный Python sidecar** (Phases 1–3). Tauri Rust sidecar supervisor и WebKitGTK вынесены в **Phase 4**.

## 1. Что уже реально работает в UI сегодня

- Полный набор карточек цикла и Studio UI в `harness-app/src/renderer/` (`StartCard`, `PlanCard`, `QuestionCard`, `PermissionCard`, `StatusCard`, `FindingsCard`, `DiffHunkComments`, `RewindTimeline`, `FollowupBanner`, `GlobalCycleRail`, `EngineBadge`, 10 вкладок `SettingsView`).
- Изолированный Electron main (`contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`).
- `typecheck`, `build` (`build-verify: ok`), Vitest (`70 files / 375 passed`), Playwright Chromium E2E (`71 passed` на `FakeCycleTransport`).

---

## 2. Критические разрывы и баги на пути «реальный Electron + sidecar»

### 2.1. Контракт IPC и конфиг провайдера модели (`BUG-20`, `BUG-21`, `BUG-27`)
- `bridge-contract.json:4-103` не содержит правил для `planBeforeEdit`, `resume`, `reason` — в real mode первый же `cycle.grant` / `cycle.start` / `cycle.stop` / `cycle.stopAll` падает с `invalid_contract` (`contract.ts:280-284`).
- `bridge.ts:135-147` (`configFor()`) не пишет секцию `[model]` (sidecar всегда идёт на `127.0.0.1:12040` без ключа), а `desktop.toml` (`bridge.ts:221`) вообще не создаётся.
- В UI/main нет сохранения настроек провайдера модели (URL, модель, `0600` `key_file`) и надёжной проверки подключения (`HttpModel.check()` сейчас возвращает `True` при HTTP 401/403/404!).

### 2.2. Событийный поток, lifecycle стрима и shutdown в Electron (`BUG-02`, `BUG-03`, `BUG-11`, `BUG-12`, `BUG-22`, `BUG-28`, `BUG-31`)
- `CycleProvider` (`store.tsx:156, 222-408`) не подписан на `client.onEvent(...)` и даже в `real` mode продолжает крутить `FakeCycleTransport`.
- `bridge.ts:487-531` завершает стрим `cycle.start` сразу после handshake и зовёт `stopAll("stream_stop")` при остановке стрима *(важно: не переводить `cycle.start` из `stream` в `invoke`, иначе сломаются parity-тесты!)*.
- `supervisor.ts:174` выбрасывает `step` при переполнении очереди (нарушение `PROTOCOL.md §1`).
- `registry.ts:41-65` держит синхронный `2000ms` busy-wait lock, который конфликтует с Python `GlobalCycleRegistry` (`flock`) и фризит Electron main.
- Shutdown race (`BUG-28`): `index.ts:141` падает на destroyed `webContents`, `app.exit(0)` срабатывает до завершения worker в `sidecar.py`, `unlockPrompt` не настроен.
- `findCli()` не находит `harness/.venv/bin/harness` в dev mode, `SidecarProcess` теряет `stderr` (при чинке не нарушать запрет `N4` на `stderrTail`!), а `vite.config.ts:6` не externalizes часть `node:*` built-ins.

### 2.3. Разрывы в карточках Renderer и 9 невызываемых host RPC (`BUG-01`, `BUG-05`, `BUG-10`, `BUG-13`..`BUG-15`, `BUG-23`, `BUG-29`)
- **Deadlock в `PlanCard.tsx:51-56` (`BUG-23`):** кнопка «Steer plan» вызывает `steerCycle` вместо `approvePlan(..., "revise")` → реальный `sidecar.py` навсегда остаётся в `waiting_plan`.
- **Renderer UX (`BUG-29`):** `CyclePanel` подставляет дефолтный `folderId="local-studio"` (ломает UUID check); карточки не показывают `RpcError`; `StartCard` не даёт выбрать `network`; `store.tsx` не передаёт `limitsJson`; `studio.tsx` создаёт два разных `DesktopClient` и не даёт его через `useStudio()`; `ConversationPane` захардкожен в `Offline · local simulation`; `Composer` не шлёт `steer` в живой цикл; `StatusCard` не имеет кнопки `Resume`.
- **9 реализованных в Electron main RPC не вызываются из `src/renderer/`:** `cycle.diff`, `cycle.rollbackPreview`, `cycle.rollback`, `cycle.export`, `diagnostics.bundle`, `roles.save`, `commands.list`, `commands.preview`, `mcp.testConnection`. При этом Python↔TS `manifest.json` и `"restore"` vs `"revert_agent"` несовместимы (`BUG-01`), `roles.save` пишет мимо `sidecar` (`BUG-05`), `exportCycle` урезан (`BUG-14`), `mcp.testConnection` не делает probe (`BUG-13`).
- `RewindTimeline.tsx` обновляет только локальный `useState`, без preview/Apply модалки 3-way конфликтов.

### 2.4. 6 разделов Settings, размер чанка и реальный E2E (`BUG-16`, `BUG-17`, `BUG-31`)
- `SkillsSection.tsx:11`, `HooksSection.tsx:28`, `McpSection.tsx:11`, `CommandsSection.tsx:10`, `SubagentsSection.tsx:13`, `DataMemorySection.tsx:13` сидят на `DEFAULT_*`/`INITIAL_*` константах (при переводе на host RPC сохранять `!native` fallback для 6 Vitest-тестов и использовать только `ParamRule` из `src-tauri/src/contract.rs`).
- `index-*.js` ~`497 KiB` (`>500 kB` decimal в Vite) → лениво делить `SettingsView` **одним чанком** (не внутренними вкладками из-за `studio-settings.test.tsx:136-147`) + `StudioDiffViewer` / `RewindTimeline`, с проверкой в `verify-build.mjs`.
- `playwright.config.ts` запускает только Chromium + `vite preview` без `window.harnessDesktop` — для real-sidecar E2E нужен `_electron.launch` (`e2e-electron/cycle-real-sidecar.spec.ts` / `test:e2e:electron`).

### 2.5. Tauri Rust host (`BUG-18` — вынесен в Phase 4 по `V3-D1`)
- `src-tauri/src/bridge.rs:447-456` отдаёт пустую заглушку `{ ok: true, frames: [{ type: op }] }` для `transport == "host"`; `cargo`/`rustc` сломаны; WebKitGTK smoke не запускался.

---

## 3. Критерии «UI Ready» для v0.0.3 (Electron-first)

1. Устранены `BUG-01`..`BUG-05`, `10`..`17`, `20`..`24`, `28`–`29`, `31`.
2. `CycleProvider` в `real` mode полностью работает от `client.onEvent(...)` и `cycle.status`, без единого вызова `FakeCycleTransport` (и не вызывая `cycle.status` в дефолтном fake mode).
3. Все 9 host RPC и 6 Settings-вкладок работают с живым воркспейсом и не ломают `!native`/parity тесты.
4. `pnpm run build` проходит без предупреждений >500 kB; `test:e2e` (Chromium), `test:e2e:electron` (`_electron.launch` + реальный `sidecar.py` + mock HTTP LLM) и живой smoke окна Electron против `https://api.zakapi.tech/v1` зелёные.
