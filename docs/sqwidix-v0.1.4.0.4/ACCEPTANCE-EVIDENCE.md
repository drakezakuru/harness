# Sqwidix v0.1.4.0.4 — матрица приёмки

**Статус:** все зоны слиты в `v0.1.4.0-work`; гейт D1 на финальном SHA `1baca9b`
(внутренняя версия `0.1.8`). Приёмка v0.1.4.0.3 —
[../sqwidix-v0.1.4.0.3/ACCEPTANCE-EVIDENCE.md](../sqwidix-v0.1.4.0.3/ACCEPTANCE-EVIDENCE.md).

## Зоны и пункты

| Фаза | Зона | Что принято | Доказательство |
|---|---|---|---|
| W1 | `P1-CLI-EXTRA` (`S133-14`) | Сокращение OSS-ядра CLI до 9 команд (`run`, `chat`, `sessions`, `surfaces`, `doctor`, `init`, `status`, `cancel`, `plan`); контракт плагинов `CliPlugin`/`CliContext` (`sqwidix.cli_plugins`); `cli_extras.py` для локальных внеядерных команд; отдельный пакет `sqwidix-remote` (`harness-remote/`) с 17 вынесенными модулями (`server`, `sync`, `self-install`, `parity`, `desktop-*`, `execution-policy`, `sidecar`, `handoff`), `_RemoteCompatFinder`, `EXIT_UNAVAILABLE` (4) при отсутствии `sqwidix-remote` и контракт `harness/packaging_checks/minimal_cli_wheel.py`. | `992000d`, слита в `v0.1.4.0-work`, доработана в `1baca9b`; `minimal_cli_wheel.py` + `Wheel acceptance: 5 tests executed, no skips` + 63 целевых + полный `core-and-wheels` в CI |
| W1 | `U1-BACKEND-SWITCH` (`S134-01`) | Переключатель бэкендов в Desktop/Studio UI: `backends.ts`, `BackendSwitcher.tsx`, per-backend изоляция настроек (`approvalMode`, ресурсы, режим cycle engine), LLM-профилей (API-ключи только в памяти), MCP-серверов и автоматизаций, строгая валидация URL (без query/fragment/embedded credentials) и адаптивная верстка узких вьюпортов (`settings.css`). | `a8bdbe1`, доработка CSS в `1baca9b`; Vitest `backend-switcher.test.tsx` (6/6), полный Vitest 83/439 + Playwright 71/71 в CI |

## Гейт на финальном SHA `1baca9b`

| Проверка | Результат |
|---|---|
| `acceptance.yml` (`49127267332`) — `core-and-wheels` | **success**: `3737 passed, 1 skipped` (`docker daemon not available`), `59 deselected`; `36 passed`; `1 passed` (`browser_artifacts`); `Minimal CLI static surface matched`; `Wheel acceptance: 5 tests executed, no skips` |
| `acceptance.yml` (`49127267332`) — `server-and-pg` | **success**: `58 passed` (`server_deps`) + `745 passed` (`backend` + Alembic PG roundtrip `upgrade` → `downgrade 0103` → `upgrade`) |
| `acceptance.yml` (`49127267332`) — `desktop-renderer` | **success**: `typecheck` + `build` + **83 files / 439 vitest passed** + **71 Playwright E2E passed** (включая `320×568`, `360×640`, `390×800`) |
| `acceptance.yml` (`49127267332`) — `desktop-native` | **success**: Rust tests **27 passed** (`10+5+3+5+2+2`), Electron E2E **3 passed**, Tauri native E2E **passed** |
| `acceptance.yml` (`49127267332`) — `docs-and-guards` + локальные guard | **success**: `check-docs` 0 errors, `gen_secret_paths` 0, `secret_scan` `185/0` (`4866 scanned`), `rename_guard` `480 files` + `4 tests OK` |
| `nightly.yml` (`49127267451`, `scenario=http-502`) | **success** (отдельный live CAN-корпус на `0.1.4.0.4` не перезапускался по явному указанию владельца идти без долгих прогонов перед следующим релизом) |

## Проверка Draft Release

Workflow `release-desktop.yml` по тегу `v0.1.4.0.4` собирает x64/arm64, подписывает `SHA256SUMS` (14 строк) через `cosign` и создаёт черновик (18 вложений: 16 артефактов сборки + 2 документа). Независимая проверка вложений (скачивание, `sha256sum --check --strict`, `cosign verify-blob`, версии `0.1.8` в DEB/AppImage/AppStream, побайтовое совпадение docs с тегом) выполняется и фиксируется в [WORK.md](./WORK.md).

Публикация — отдельное решение владельца и в DoD сборки не входит.
