# Sqwidix v0.0.7 — приёмка

**Статус: `PASSED / RELEASED` ([GitHub Release `v0.0.7`](https://github.com/drakezakuru/harness/releases/tag/v0.0.7), `18` ассетов).** База: `v0.0.6` (`4484c92`). Тег: `v0.0.7` (`e866696`).

Правило фиксации фактов: только реальные команды, хосты, UTC, SHA, числа и пути к логам/артефактам.

## Матрица v0.0.7

| Фаза | Что проверяется | Статус | Доказательство |
|---|---|---|---|
| `V7-P0` | чистый venv на VPS, 0 `dead_code`/license warnings, Node 24 actions, AppStream | ✅ пройдено | commit `7832be6` (`2026-12-06T19:25:52Z`): `~/sqwidix-v007/venv` (Python `3.14.4`) + [`vps-sync-and-test.sh`](../../scripts/vps-sync-and-test.sh); `desktop_data.rs` `0` `dead_code` warnings; SPDX `license` + `SQWIDIX_*` в 6 тестах; SHA Node 24 в `.github/workflows/{acceptance,nightly,release-desktop}.yml`; [`Sqwidix.appdata.xml`](../../harness-app/packaging/Sqwidix.appdata.xml) в [`tauri.bundle.conf.json`](../../harness-app/src-tauri/tauri.bundle.conf.json) |
| `V7-P1` | `nightly.yml` (`concurrency` + backoff), mock-тест retry, `live` + `http-502` | ✅ пройдено | commit `8ae520b` (`2026-12-06T19:27:29Z`): `concurrency: { group: sqwidix-live-provider, cancel-in-progress: false }`; [`run-live-acceptance.sh`](../../scripts/run-live-acceptance.sh) retry `15 30` на transient-сбои; `harness/tests/test_run_live_acceptance_script.py` `14 passed`; CI run [`47695090652`](https://github.com/drakezakuru/harness/actions/runs/47695090652) (`http-502` `20s` + `live` `6m11s`, **success**) |
| `V7-R` | ревью-фиксы `v0.0.6` (`V7-R1`..`V7-R4`) | ✅ пройдено | commits `582fab1` (`V7-R1`), `7389cfe` (`V7-R2`), `cb3ac0d` (`V7-R3`), `ae33dd4` (`V7-R4`), `1e69216` (`offline_worker`/`_local_model`/SPDX) |
| `V7-P2` | Tauri E2E и Electron E2E на VPS; автоматический `arm64` smoke (`DEB` + `AppImage` + `--no-sandbox` → exit 1) | ✅ пройдено | `amazon-kokoleka`: Electron E2E `2 passed (7.7s)` и Tauri E2E exit `0` (`0` skips); GitHub Actions CI run `47695090649` (`desktop-native` **success**) и [`47695793893`](https://github.com/drakezakuru/harness/actions/runs/47695793893) (`build-linux (arm64)` `6m10s` с AppStream и нативным smoke `--no-sandbox`/`WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1` → exit `1`, **success**) |
| `V7-P3` | `pytest -m server_deps` и backend-тесты `V7-R1` на `amazon-kokoleka` | ✅ пройдено | `amazon-kokoleka`: `server_deps` `58 passed, 2416 deselected` (`5.18s`); `backend/tests/integration/test_harness_children_pg.py` `16 passed` (`9.72s`); Alembic `0104` roundtrip `ALEMBIC_0104_ROUNDTRIP_OK` |
| `V7-P4` | сверка `ui/harness-studio-redesign` | ✅ N/A (`0` коммитов сверх `main`) | `git log main..ui/harness-studio-redesign` пуст; старое состояние не трогалось (`stash@{0}`) |
| `V7-P5` | bump `0.0.7` в 6 файлах, Python/Wheel/Vitest/Cargo/4 guards, CI `release-desktop.yml`, релиз `v0.0.7` (пропуск `v0.0.6`) | ✅ пройдено и выпущено | commit `e866696`, тег `v0.0.7`; CI run `47695793893` (`x64` `7m36s`, `arm64` `6m10s`, `sign` `58s`); `14/14 OK`, Rekor tlog index `4283670131`, независимый `cosign v2.6.1 verify-blob` → **`Verified OK`**; [Release `v0.0.7`](https://github.com/drakezakuru/harness/releases/tag/v0.0.7) (`18` ассетов) |

## Проверенные прогоны (2026-12-06 UTC, версия `0.0.7`)

### 1. VPS `amazon-kokoleka` (`~/sqwidix-v007/repo`, Python `3.14.4`)

| Проверка | Команда | Результат | Время / Длительность |
|---|---|---|---|
| Python offline | `bash scripts/vps-sync-and-test.sh python` | `2412 passed, 1 skipped, 59 deselected, 1 warning` (`0` failures) | `2026-12-06T19:50Z` / `136.79s` |
| Self-install + Rust supervisor scope | `PATH="$HOME/sqwidix-v004.K8CshT/rust/bin:$PATH" pytest tests/test_self_install*.py tests/test_rust_profile_supervisor.py -q -rs --junitxml=/tmp/scope.xml` | `36 passed, 1 warning` (`scope tests: 36 skipped: 0`) | `2026-12-06T19:54Z` / `12.43s` |
| Server deps | `bash scripts/vps-sync-and-test.sh server` (`pytest -m server_deps -q`) | `58 passed, 2416 deselected, 1 warning` (`0` failures) | `2026-12-06T19:52Z` / `5.18s` |
| Wheel acceptance (`0.0.7`) | `bash scripts/vps-sync-and-test.sh wheel` | `5 passed, 1 warning`; `Wheel acceptance: 5 tests executed, no skips` | `2026-12-06T19:53Z` / `22.15s` |
| Backend PG интеграция (`V7-R1`) | `SWARMDECK_TEST_PG_ADMIN_DSN="postgresql://ubuntu@/postgres?host=/var/run/postgresql" pytest tests/integration/test_harness_children_pg.py -q` | `16 passed, 1 warning` | `2026-12-06T19:54Z` / `9.72s` |
| Alembic `0104` roundtrip | `alembic upgrade head && alembic downgrade 0103 && alembic upgrade head` (`sqwidix_alembic_v007_check`) | `ALEMBIC_0104_ROUNDTRIP_OK` (`exit 0`) | `2026-12-06T19:57Z` |
| Desktop TypeScript + Vitest + Build | `pnpm typecheck && pnpm exec vitest run --no-file-parallelism && pnpm build` | `typecheck` exit `0`; `78 files / 411 tests passed` (`65.08s`); `build-verify: ok` (`dist/renderer/assets/index-BnAeJ0F4.js 463.68 kB`) | `2026-12-06T19:55Z` |
| Desktop Rust unit & integration | `cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security` & `cargo build --locked` | `27 passed` (`10+5+3+5+2+2`), `0` `dead_code` warnings; debug build `7.54s` (`0` warnings) | `2026-12-06T19:55–19:57Z` |
| Electron E2E (AppArmor sandbox) | `xvfb-run -a pnpm test:e2e:electron` (`SQWIDIX_CLI=$HOME/sqwidix-v007/venv/bin/sqwidix`) | `2 passed` (`cycle-real-sidecar`, `desktop-upgrade`), `0` skips | `2026-12-06T19:57Z` / `7.7s` |
| Tauri E2E (AppArmor + `unshare` WebKit sandbox) | `pnpm test:e2e:tauri` (`SQWIDIX_E2E_TAURI_APP=.../target/debug/sqwidix-desktop`) | `exit 0` (folder picker, consent, 3 approved writes, diff/rollback/export/diagnostics, real close & resume) | `2026-12-06T19:57Z` |

### 2. Локальные guard-проверки (`/home/deck/Desktop/sqwidix`)

- `./scripts/check-docs` → `0 errors` во всех пакетах (`sqwidix-v0.0.2`..`sqwidix-v0.0.7`)
- `python3 -I -B scripts/secret_scan.py` → `{"attested_findings": 183, "scanned_files": 4411, "status": "passed", "unapproved_findings": 0}`
- `python3 -I scripts/rename_guard.py` → `Legacy identity inventory: 659 files, no unreviewed identifiers.` (`exit 0`)
- `python3 -I scripts/gen_secret_paths.py --check` → `exit 0`
- `python3 -I -B tests/test_rename_guard.py -q` → `Ran 4 tests in 0.595s`, `OK`

### 3. GitHub Actions CI, Sigstore и GitHub Release

- **Acceptance Gate (`acceptance.yml`) на `v0.0.7-work` (`e866696`):** run [`47695090649`](https://github.com/drakezakuru/harness/actions/runs/47695090649) — **success** (`docs-and-guards`, `core-and-wheels`, `desktop-renderer`, `desktop-native`).
- **Opt-in Live Acceptance (`nightly.yml`) на `v0.0.7-work` (`e866696`):** run [`47695090652`](https://github.com/drakezakuru/harness/actions/runs/47695090652) — `http-502` (`20s`, job `146226139601`) + `live` (`6m11s`, job `146226139896`), **success**.
- **Release Desktop (`release-desktop.yml`) по тегу `v0.0.7` (`e866696`):** run [`47695793893`](https://github.com/drakezakuru/harness/actions/runs/47695793893) — `build-linux (x64)` (`7m36s`, job `146228347325`), `build-linux (arm64)` (`6m10s`, job `146228347626`), `sign` (`58s`, job `146230918758`), **success**.
- **Независимая проверка артефактов (`/home/deck/.local/share/sqwidix-v007-archive/`, artifact ID `16006833627`):**
  - `sha256sum --check SHA256SUMS` → **14/14 OK** (`Sqwidix-0.0.7-linux-{arm64,x64}{.deb,.AppImage,-run.sh}`, `Sqwidix-Electron-0.0.7-linux-{arm64,x64}.deb`, 6 `.spdx.json` SBOM).
  - Keyless Sigstore (`cosign v2.6.1 verify-blob --bundle SHA256SUMS.sigstore.json --certificate-identity "https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.0.7" --certificate-oidc-issuer "https://token.actions.githubusercontent.com" SHA256SUMS`, Rekor tlog index `4283670131`) → **`Verified OK`**.
- **Публичный релиз:** [`https://github.com/drakezakuru/harness/releases/tag/v0.0.7`](https://github.com/drakezakuru/harness/releases/tag/v0.0.7) (`18` ассетов: `16` файлов подписанного архива + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`).
