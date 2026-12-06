# Sqwidix v0.0.7 — статус готовности

**Состояние на 2026-12-06:** релиз **Sqwidix `v0.0.7`** полностью завершён, проверен на `amazon-kokoleka` и GitHub Actions CI (`acceptance.yml`, `nightly.yml`, `release-desktop.yml`), подписан через keyless Sigstore (`Verified OK`) и опубликован в [GitHub Release `v0.0.7`](https://github.com/drakezakuru/harness/releases/tag/v0.0.7) (`18` ассетов). Публичный релиз `v0.0.6` пропущен намеренно.

## Статус фаз (`V7-P0`, `V7-P1`, `V7-R1`..`V7-R4`, `V7-P2`..`V7-P5`)

- **✅ `V7-P0` — Чистое окружение и гигиена сборки (`7832be6`):**
  - `V7-P0-01`: чистый `~/sqwidix-v007/venv` + `scripts/vps-sync-and-test.sh` на `amazon-kokoleka` (`V6-ENV-01`);
  - `V7-P0-02`: убран `dead_code` warning `desktop_env` в `harness-app/src-tauri/src/desktop_data.rs`;
  - `V7-P0-03`: SPDX `project.license` + `license-files` в `pyproject.toml`, `SQWIDIX_*` в 6 тестах/скриптах (`test_legacy_compat.py` сохранён);
  - `V7-P0-04`: Node 24 SHA-пины в CI workflows + переименование `acceptance-v004.yml` → `acceptance.yml`;
  - `V7-P0-05`: AppStream метаданные `harness-app/packaging/Sqwidix.appdata.xml` включены в DEB/AppImage.
- **✅ `V7-P1` — Стабилизация `nightly.yml` и `live_eval` (`8ae520b`, CI run `47695090652`):**
  - `concurrency` для сериализации `live`, backoff (`15 30`) в `scripts/run-live-acceptance.sh` только для transient-сбоев + `harness/tests/test_run_live_acceptance_script.py` (`14 passed`), а также зелёный прогон `nightly.yml` (`http-502` `20s` + `live` `6m11s`).
- **✅ `V7-R1` .. `V7-R4` — Фиксы по код-ревью `v0.0.6` (`582fab1`, `7389cfe`, `cb3ac0d`, `ae33dd4`, `1e69216`):**
  - `V7-R1`: Alembic-миграция `0104_harness_result_usage_profile.py` + `HarnessResult`/`ChildView`/`_outcome()` и `cancel()` в `harness_children.py`, вызов и диагностика ошибок в `ServerChildren.cancel_children()`;
  - `V7-R2`: `wait_ready(cancelled=...)`, `wait_window_s` в конфиге и single-model режиме, события ожидания в observer/UI;
  - `V7-R3`: `constraints` и фикс `project` в `intake.py`, `atomic_write_text` (`0600`) для `task_contract.json`, non-TTY `defaults_used=true` + warning в `stderr`;
  - `V7-R4`: `ProgressPhase`, `format_progress`, `render_progress_line` (5 фаз) в `observability.py` → `tui/chat_repl.py` и CLI (`--json` + текст) без изменения замороженного Desktop IPC.
- **✅ `V7-P2` — Существующие E2E и `arm64` smoke (`47695090649`, `47695793893`):**
  - `V7-P2-01`: Tauri E2E и Electron E2E пройдены на `amazon-kokoleka` (`0` skips) и в `acceptance.yml` (`desktop-native`);
  - `V7-P2-02`: автоматический `arm64` smoke (`.deb`, `.AppImage`, `--no-sandbox` и `WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1` → `exit 1`) выполнен на CI `ubuntu-22.04-arm` (`6m10s`, success).
- **✅ `V7-P3` — Серверный контур `server_deps`:**
  - `pytest -m server_deps` (`58 passed`), `test_harness_children_pg.py` (`16 passed`), Alembic `0104` roundtrip (`ALEMBIC_0104_ROUNDTRIP_OK`) пройдены на `amazon-kokoleka`.
- **✅ `V7-P4` — Сверка `ui/harness-studio-redesign`:**
  - N/A (`0` уникальных коммитов сверх `main`; старый `git stash` не трогался).
- **✅ `V7-P5` — Bump `0.0.7`, полная матрица и публичный релиз (`e866696`, тег `v0.0.7`, run `47695793893`):**
  - `0.0.7` во всех 6 файлах, 4 local guards (`exit 0`), полная VPS-матрица зелёная, CI `release-desktop.yml` (`14/14 OK` + Sigstore `cosign v2.6.1 verify-blob` `Verified OK`), опубликован GitHub Release `v0.0.7` (`18` ассетов).

## Вне скоупа `v0.0.7` (перенесено в будущий релиз)

- Бенчмарк `[model.mini]` против Hermes / Gemini CLI (по решению владельца вынесен за рамки `v0.0.7`).
- Публичный GitHub Release `v0.0.6` пропущен намеренно; тег `v0.0.6` остаётся внутренним.
