# Sqwidix v0.0.8 — подтверждённые дефекты и техдолг на входе

Приоритет: **P0** — ломает установку, серверный раннер, кросс-архитектуру или релизный гейт; **P1** — разрыв наблюдаемости/CI-покрытия или неточная диагностика ошибок; **P2** — предупреждения сборки/тестов и гигиена репозитория.

## P0-дефекты

### `V8-BUG-01` (P0) — Сломанная установка `.deb` на Ubuntu 22.04 / Debian 12 (AppArmor 3.x)
- **Где:** `harness-app/packaging/sqwidix-tauri.apparmor:1-6`, `harness-app/packaging/tauri-deb-postinst.sh:2-7`, `harness-app/packaging/tauri-deb-prerm.sh:2-6`, `harness-app/src-tauri/tauri.bundle.conf.json:10`.
- **Суть:** профиль использует `abi <abi/4.0>,` и `userns,` (AppArmor 4.0 / Ubuntu 24.04+). При `dpkg -i` на Ubuntu 22.04 `postinst` (`set -eu`) безусловно вызывает `apparmor_parser -r`, который падает с синтаксической ошибкой; на `24.04` `prerm` также может упасть на незагруженном профиле, а наличие несовместимого файла в `/etc/apparmor.d/` ломает `apparmor.service`.

### `V8-BUG-02` (P0) — Регрессия `HarnessActuator` ↔ `server_runtime.py` (`write_requires_approval_channel`)
- **Где:** `backend/swarmdeck/runtime/harness.py:408-416`, `harness/src/harness/server_runtime.py:337-346`, `backend/swarmdeck/services/capabilities.py:31`.
- **Суть:** `run_server_task()` требует `confirm != None` при `allow_write=True`, а `HarnessActuator` передаёт `allow_write="files.write" in caps` без `confirm` и `approval_mode`. На роли `coder` серверный запуск падает до первого обращения к модели. Регрессия не ловилась в `v0.0.7`, потому что `test_harness_runtime_pg.py` не входит в CI.

### `V8-BUG-03` (P0) — Закоммиченный x86_64 ELF `backend/scripts/h_rust_supervisor` и `33` живых `*.bak-*`
- **Где:** `backend/scripts/h_rust_supervisor` (439 КБ ELF), `harness/src/harness/rust_profile.py:110-128`, `backend/swarmdeck/**/*.bak-*` (33 файла).
- **Суть:** статический x86_64 бинарник в git вызывает `Exec format error` на `arm64` и скрывает пропуски сборки из исходников; при простом удалении без pytest-фикстуры сборки падает `acceptance.yml:65` (`not r.findall(".//skipped")`).

### `V8-BUG-04` (P0/P1) — Хардкод ветки `v0.0.7-work` и дыра `SWARMDECK_SHIM_REQUIRED=1` в CI
- **Где:** `.github/workflows/acceptance.yml:6,62-67`, `.github/workflows/nightly.yml:5`, `harness/tests/test_verified_upload_loopback.py:100-104`.
- **Суть:** workflow триггерятся только на `v0.0.7-work` и `main`, но не на `v0.0.8-work`; `test_verified_upload_loopback.py` молча пропускает весь модуль без `SWARMDECK_SHIM_REQUIRED=1`.

## P1-дефекты (наблюдаемость, протокол, протоколы ошибок, стенд)

### `V8-BUG-05` (P1) — `"waiting_children"` отсутствует в `EVENT_SPECIFIC_FIELDS`
- **Где:** `harness/src/harness/cycle_protocol.py:50-86`, `harness-app/src/main/cycle/protocol.ts:98-141`, `harness-app/src-tauri/src/cycle/normalizer.rs:51-85,201-222`.
- **Суть:** редюсеры знают состояние `"waiting_children"`, но все 3 валидатора отклоняют такое событие как неизвестное.

### `V8-BUG-06` (P1) — Разрыв наблюдаемости в `sidecar.py` ↔ `reducer.ts` ↔ `StatusCard.tsx`
- **Где:** `harness/src/harness/sidecar.py:375-391,569-586,1492`, `harness-app/src/renderer/cycle/reducer.ts:72-154,178-183`, `harness-app/src/renderer/cycle/components/StatusCard.tsx:29-31,119-132`.
- **Суть:**
  - `sidecar.py` не использует `cfg.model_wait_window_s` и не эмитит `child.started`/`child.finished` (возвращает `"children": []`);
  - `reducer.ts` игнорирует `provider.retry`/`provider.fallback` и отбрасывает `summary`/`limitations` из события `finished`;
  - `StatusCard.tsx` безусловно показывает `"Ошибка модели после повторов"` даже для `401`/`403` (где повторов нет) и `503` (где при строгом бюджете `usage_uncertain=True` отключает retry).

### `V8-BUG-07` (P1) — UX-пробелы Desktop Settings и `ServerChat`
- **Где:** `harness-app/src/renderer/settings/{ModelConnectionForm,ModelsPolicySection}.tsx`, `harness-app/src/renderer/shell/FirstRunChecklist.tsx`, `harness/src/harness/tui/chat_repl.py:701-724`.
- **Суть:** в Desktop нельзя задать `[model.fallback]`/`wait_window_s`; `FirstRunChecklist` сбрасывает галочку проверки модели после перезапуска окна; в `ModelsPolicySection.tsx:79-81` висит заглушка планировщика; `ServerChat._watch` повторяет сообщение о потере связи каждый `poll`.

### `V8-BUG-08` (P1) — Скрытые условия crash-recovery в `HarnessActuator`
- **Где:** `backend/swarmdeck/runtime/harness.py:249-257,310-336`, `harness/src/harness/server_runtime.py:381-389`.
- **Суть:** перенос `work/` и `session/` между попытками происходит только при `stop_reason == "waiting_children"`, тогда как при крэше воркера `attempt-2` намеренно стартует с чистого входа — эта семантика не зафиксирована единым интеграционным PG-тестом.

## P2-дефекты (валидация, предупреждения, окружение)

### `V8-BUG-09` (P2) — AppStream `--strict` ошибки и недоработки `vps-sync-and-test.sh`
- **Где:** `harness-app/packaging/Sqwidix.appdata.xml`, `.github/workflows/release-desktop.yml:42,101-105`, `scripts/vps-sync-and-test.sh:7,37-54`.
- **Суть:** `--strict` требует `<developer>`, `<content_rating type="oars-1.1"/>` и `<releases>`, а на раннерах не установлен `appstream`; `vps-sync-and-test.sh` теряет `rust/bin` в режиме `python` (даёт `1 skipped`), падает в `desktop` без `node_modules` и завязан на пути `v003`/`v004`/`v007`.

### `V8-BUG-10` (P2) — Legacy-импорты в `161` тесте `harness/tests/` и `PytestDeprecationWarning`
- **Где:** `harness/tests/*.py`, `harness/pyproject.toml`, `backend/pyproject.toml:38-40`, `dontdo/tests/fixtures/repository-secret-fixtures.json`.
- **Суть:** `161` тестовый файл импортирует `harness.*` (генерируя `DeprecationWarning` и расширяя `rename-baseline.json`), а общий venv с `pytest-asyncio` выдаёт предупреждение об `asyncio_default_fixture_loop_scope` в прогонах `harness/`. При переводе тестов требуется переаттестация `31` файла в `repository-secret-fixtures.json`.
