# Журнал работ Sqwidix v0.1.4.0.7 (`0.1.11`)

**Дата:** 2026-12-14  
**Ветка:** `v0.1.4.0-work`  
**Финальный гейт-SHA кода:** `3f1a206`

## Хронология

1. **Инициализация (`bc3e0dc`)**: закрыта `0.1.4.0.6` в `docs/PLAN-QUEUE.md`, открыта `0.1.4.0.7`, зафиксировано решение владельца (**вариант A** — полное удаление Tauri/Rust Desktop, Electron-only десктоп, сохранение системного `rust_supervisor.rs`/`h_rust_supervisor.rs` без Cargo/Tauri) в [decisions.json](./decisions.json) и декомпозиция в [PHASES.md](./PHASES.md).
2. **Параллельная реализация W1 + финализация W2**:
   - `impl/0.1.4.0.7-C1-CI-SCRIPTS-GUARDS` (`3f37352`): обновление `.github/workflows/{release-desktop,acceptance}.yml`, `scripts/run-bench-matrix.sh` (`8/8` suites), `scripts/vps-sync-and-test.sh`, `scripts/gen_secret_paths.py`, `test_desktop_bridge_protocol.py`, `test_bench_scripts.py`, `docs/harness/РАСШИРЕНИЯ.md`, `README.md`. Слита в `v0.1.4.0-work`.
   - `impl/0.1.4.0.7-A1-APP-REMOVE-TAURI` (`2fcff80`): удаление `harness-app/{src-tauri,e2e-tauri,scripts/test-e2e-tauri.mjs}`, Tauri/AppImage скриптов, `tauri-surface-parity.test.ts` / `electron-tauri-parity.test.ts`, добавление `electron-contract-parity.test.ts`, чистка `package.json`/`pnpm-lock.yaml`, `main.tsx`, `client.ts`, `studio-transcript.spec.ts`. Слита в `v0.1.4.0-work`.
   - `D1` (`3f1a206`): удаление `RS`/`RS_GEN` и `Cargo.toml` из `test_gen_secret_paths.py`, `test_secret_paths.py`, `test_license_notice.py`, чистка `rename-baseline.json` и `repository-secret-fixtures.json`, обновление битых ссылок в `docs/sqwidix-v0.0.{7,8}/`, поднятие версии `0.1.10` → `0.1.11` и `CHANGELOG.md`.
3. **Гейт-проверка на `3f1a206`**:
   - Локально: 4 guards (0 ошибок, `secret_scan` `183/0` на `4852` файлах, `rename_guard` `463` файла + `4 tests OK`), таргетные Python-тесты (`197 passed, 3 skipped`), `harness-app` `typecheck` + `vitest` (`83 passed / 446 passed`) + `pnpm build` (`build-verify: ok`), `run-bench-matrix.sh --print-plan` (`8/8` suites).
   - CI: первый запуск `acceptance.yml` `49272892859` дал `4/5` green + 1 таймаут ожидания в `test_server_worker.py::test_revoked_lease_stops_without_complete_or_ack` (`3849 passed`); после перезапуска (`gh run rerun 49272892859 --failed`) прогон прошёл **5/5 job success** (`3850 passed, 1 skipped, 59 deselected` + `36` + `1` + `5` wheel + `58` + `745` + `83/446 vitest` + `70` Playwright + `3` Electron). `nightly.yml` `49272895293` (`scenario=http-502`) — **success**.
4. **Закрытие релиза и тег `v0.1.4.0.7`**:
   - Подготовлены `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`, `WORK.md`; статус `0.1.4.0.7` переводится в `done` после независимой проверки Electron-only Draft Release.
