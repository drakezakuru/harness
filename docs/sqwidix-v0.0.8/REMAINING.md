# Sqwidix v0.0.8 — статус готовности

**Состояние на 2026-12-07:** все фазы `V8-P0` .. `V8-P5` реализованы на ветке `v0.0.8-work`, локальные guards и полная матрица проверок на `amazon-kokoleka` пройдены. Остаётся прогон GitHub Actions (`acceptance.yml`, `nightly.yml`, `release-desktop.yml` по тегу `v0.0.8` с проверкой Draft Release и `cosign verify-blob`), без перевода Draft Release в опубликованный без отдельного подтверждения владельца.

## Чеклист фаз

- **✅ `V8-P0` (`83239d1`) — Упаковка `.deb`, CI-гигиена и чистка репозитория:**
  - `V8-P0-01`: AppArmor шаблон `/usr/share/sqwidix/sqwidix-tauri.apparmor` + guard `/etc/apparmor.d/abi/4.0` в `tauri-deb-postinst.sh` и `tauri-deb-prerm.sh`;
  - `V8-P0-02`: AppStream `<developer>`, `<content_rating>`, `<releases>` + `appstreamcli validate --no-net --strict` (`x64`/`arm64`);
  - `V8-P0-03`: изолированный `publish-release` job в `release-desktop.yml` (авто-`Draft Release`, 18 ассетов);
  - `V8-P0-04`: удаление `33` `backend/swarmdeck/**/*.bak-*`, удаление ELF `backend/scripts/h_rust_supervisor` + pytest-фикстура сборки, `'v*-work'` в workflows, `SWARMDECK_SHIM_REQUIRED=1` в `acceptance.yml`;
  - `V8-P0-05`: обновление `scripts/vps-sync-and-test.sh` (`rust/bin` в `python`, `pnpm install` в `desktop`, режимы `pg`/`e2e`, `SQWIDIX_VPS_DIR`).
- **✅ `V8-P1` (`f4b0124`) — Починка `HarnessActuator` и серверный CI-гейт:**
  - `V8-P1-01`: фикс `write_requires_approval_channel` (`approval_mode="ultra"` + fail-closed `confirm`) в `backend/swarmdeck/runtime/harness.py` + регрессионный тест;
  - `V8-P1-02`: `server-and-pg` job (`services: postgres:16`) в `acceptance.yml` (`server_deps` + `35` harness-тестов `backend/` + Alembic roundtrip);
  - `V8-P1-03`: PG-тесты crash-recovery и частичной ошибки `ChildBridge.cancel`.
- **✅ `V8-P2` (`aff2f7a`) — Политика `503` и бенчмарк `[model.mini]`:**
  - `V8-P2-01`: явный fail-closed контракт на `503` (`usage_uncertain=True`) при строгом бюджете в CLI/UI + тесты;
  - `V8-P2-02`: настройка стенда (Hermes CLI + Gemini CLI), прогон бенчмарка на `free/deepseek/deepseek-v4.1-flash-1017:free` и оформление `MINI-BENCHMARK.md` + `USER-GUIDE.md`.
- **✅ `V8-P3` (`59ad523`) — Наблюдаемость и UX Desktop + `ServerChat`:**
  - `V8-P3-01`: `"waiting_children"` в 3 валидаторах, `wait_window_s` и `child_observer` (`child.started`/`child.finished`) в `sidecar.py`/`loop.py` без правки замороженного IPC;
  - `V8-P3-02`: обработка `provider.retry`/`provider.fallback`, вывод `summary`/`limitations` и честные ошибки `401`/`403`/`503` в `reducer.ts`/`StatusCard.tsx`;
  - `V8-P3-03`: UI-настройки `[model.fallback]`/`wait_window_s`, персистенция `FirstRunChecklist`, фикс заглушки планировщика в `ModelsPolicySection.tsx`;
  - `V8-P3-04`: `ServerChat` дедупликация потери связи + 5 фаз, Vitest + Electron E2E на `429`/`401`/`503`.
- **✅ `V8-P4` (`efc9a9c`) — Ренейм `harness/tests/` → `sqwidix.*` и `0` warnings в `pytest`:**
  - `V8-P4-01`: `-p no:asyncio` в `harness/pyproject.toml` и `asyncio_default_test_loop_scope` в `backend/pyproject.toml`;
  - `V8-P4-02`: перевод тестовых файлов на `sqwidix.*` (кроме `test_legacy_compat.py`), переаттестация `repository-secret-fixtures.json`, обновление `rename-baseline.json`.
- **🔄 `V8-P5` — Нативный `dpkg -i` smoke (`x64`/`arm64`), bump `0.0.8` и выпуск:**
  - bump `0.0.8` в 6 файлах, полная матрица на `amazon-kokoleka` (`0` skips в `offline`/`server_deps`/`wheel`), 4 local guards, нативный `dpkg -i` smoke в `release-desktop.yml` — готовы;
  - далее: push `v0.0.8-work`, ожидание зелёных `acceptance.yml` и `nightly.yml`, fast-forward `main` + тег `v0.0.8`, ожидание `release-desktop.yml`, проверка `14/14 OK` + `cosign verify-blob` `Verified OK` на Draft Release.
