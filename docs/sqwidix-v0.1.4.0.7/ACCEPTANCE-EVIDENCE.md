# Sqwidix v0.1.4.0.7 — матрица приёмки

**Статус:** решение владельца (вариант A) выполнено, обе зоны слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `3f1a206`
(внутренняя версия `0.1.11`). Решение зафиксировано в [decisions.json](./decisions.json). Приёмка v0.1.4.0.6 —
[../sqwidix-v0.1.4.0.6/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.6/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| W1 | `C1-CI-SCRIPTS-GUARDS` (вариант A) | Переведены на Electron-only `release-desktop.yml` (`4` строки `SHA256SUMS`, `6` файлов `dist-release/*`, `8` вложений Draft Release), `acceptance.yml` (`desktop-native` без Tauri/AppImage), `scripts/run-bench-matrix.sh` (пересчитанная матрица **8/8**: `core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron`), `scripts/vps-sync-and-test.sh`, `scripts/gen_secret_paths.py`, тесты контракта `test_desktop_bridge_protocol.py` / `test_bench_scripts.py`, `docs/harness/РАСШИРЕНИЯ.md` и `README.md`. Сохранены `harness/src/harness/rust_supervisor.rs`, `backend/scripts/h_rust_supervisor.rs` и `test_rust_profile_supervisor.py` + `rustc 1.93.1` в `core-and-wheels`. | `3f37352`; `acceptance.yml` `49272892859`; `run-bench-matrix.sh --print-plan` |
| W1 | `A1-APP-REMOVE-TAURI` (вариант A) | Полностью удалены `harness-app/src-tauri/`, `harness-app/e2e-tauri/`, `harness-app/scripts/test-e2e-tauri.mjs`, Tauri/AppImage packaging-скрипты и `@tauri-apps/cli` из `package.json`/`pnpm-lock.yaml`, а также `tauri-surface-parity.test.ts` / `electron-tauri-parity.test.ts`; добавлен контракт `electron-contract-parity.test.ts` (`3 passed`), очищены `main.tsx`, `client.ts`, `studio-transcript.spec.ts`. | `2fcff80`; `typecheck`, `83 files / 446 vitest passed`, `pnpm build` (`build-verify: ok`) |
| W2 | `D1` | Удалены проверки `RS`/`RS_GEN` из `test_gen_secret_paths.py` и `test_secret_paths.py`, `Cargo.toml`-проверка из `test_license_notice.py` заменена на `harness-app/package.json`; удалены устаревшие Tauri-ключи из `rename-baseline.json` и `repository-secret-fixtures.json`; обновлены битые относительные ссылки в архивных `docs/sqwidix-v0.0.7/` и `docs/sqwidix-v0.0.8/`; версия поднята с `0.1.10` до `0.1.11` (`CHANGELOG.md`). | `3f1a206`; локальный таргетный прогон `197 passed, 3 skipped` + полный `vitest` `83/446 passed` + CI `acceptance.yml` |

## Проверка сохранённого системного Rust вне GUI

- Файлы `harness/src/harness/rust_supervisor.rs` и `backend/scripts/h_rust_supervisor.rs` сохранены в git без Cargo/Tauri.
- В `core-and-wheels` при сборке wheel подтверждено включение `harness/rust_supervisor.rs`, а `test_rust_profile_supervisor.py` выполняется с `rustc 1.93.1`.

## Гейт на финальном SHA `3f1a206`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49272892859`) — `core-and-wheels` | **success**: `3850 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49272892859`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip `upgrade` → `downgrade 0103` → `upgrade`) |
| `acceptance.yml` (`49272892859`) — `desktop-renderer` | **success**: `typecheck` + `build` + **83 files / 446 vitest passed** + **70 Playwright E2E passed** |
| `acceptance.yml` (`49272892859`) — `desktop-native` | **success**: Electron-only (Chromium sandbox **3 passed** + хеши renderer) |
| `acceptance.yml` (`49272892859`) — `docs-and-guards` + локальные guard | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `183/0` (`4852 scanned`), `rename_guard` `463 files` + `4 tests OK` |
| Матрица (`run-bench-matrix.sh --print-plan` на `3f1a206`) | **8/8**: `core`, `wheel`, `server`, `backend`, `pg_roundtrip`, `frontend`, `desktop_engine`, `electron` (Tauri/Cargo-сьюты удалены) |
| `nightly.yml` (`49272895293`, `scenario=http-502`) | **success** (`http-502` green; live CAN-корпус по [PLAN.md](./PLAN.md) не перезапускался, так как изменена только десктоп/CI-плоскость, без правок ядра агента и инструментов) |

## Проверка Draft Release (Electron-only)

Workflow `release-desktop.yml` по тегу `v0.1.4.0.7` собирает x64/arm64 Electron `.deb` и SPDX (`4` файла), подписывает `SHA256SUMS` (**4 строки**) через `cosign` и создаёт черновик ровно с **8 вложениями** (`6` артефактов сборки в `dist-release/*` + `2` документа: `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`). Независимая проверка вложений фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
