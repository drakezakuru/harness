# Sqwidix v0.0.8 — план подготовки релиза

**База:** `v0.0.7` (`main` `9d83fc4`).  
**Рабочая ветка:** `v0.0.8-work`.  
**Зафиксированные решения владельца (`A1`–`A5`):** авто-`Draft Release` в CI по тегу `v*` (`contents: write` в изолированной job); `approval_mode="ultra"` + fail-closed `confirm` в `HarnessActuator` и PG-тест текущей семантики crash-recovery; полный `V8-P3` (наблюдаемость + Desktop UX фиксы); `503` с `usage_uncertain=True` остаётся fail-closed с явной причиной; в `v0.0.8` включены и полный бенчмарк `[model.mini]` (`free/deepseek/deepseek-v4.1-flash-1017:free`) против Hermes / Gemini CLI, и массовый перевод 161 файла `harness/tests/` на `sqwidix.*`.

---

## Фазы (`V8-P0` .. `V8-P5`)

### `V8-P0` — Упаковка `.deb`, CI-гигиена и очистка репозитория (P0)

1. **`V8-P0-01` — AppArmor `.deb` для Ubuntu 22.04 / Debian 12 и 24.04+:**
   - Перенести `harness-app/packaging/sqwidix-tauri.apparmor` в шаблон `/usr/share/sqwidix/sqwidix-tauri.apparmor` в `harness-app/src-tauri/tauri.bundle.conf.json` (удалён в 0.1.4.0.7, вариант A).
   - В `harness-app/packaging/tauri-deb-postinst.sh` (удалён в 0.1.4.0.7, вариант A): при `[ -r /etc/apparmor.d/abi/4.0 ]` устанавливать `/etc/apparmor.d/sqwidix-tauri` и строго запускать `apparmor_parser -r`; на AppArmor 3.x пропускать без ошибки, не ломая `apparmor.service`.
   - В `harness-app/packaging/tauri-deb-prerm.sh` (удалён в 0.1.4.0.7, вариант A): проверять `/etc/apparmor.d/abi/4.0` и наличие профиля в `/sys/kernel/security/apparmor/profiles` перед `apparmor_parser -R`, затем удалять `/etc/apparmor.d/sqwidix-tauri`.
2. **`V8-P0-02` — AppStream `--strict` валидация в CI:**
   - Добавить `<developer>`, `<content_rating type="oars-1.1"/>` и `<releases>` в [`Sqwidix.appdata.xml`](../../harness-app/packaging/Sqwidix.appdata.xml).
   - В [`release-desktop.yml`](../../.github/workflows/release-desktop.yml) поставить пакет `appstream` и проверять `appstreamcli validate --no-net --strict` для `.deb` и `.AppImage` (`x64` и `arm64`).
3. **`V8-P0-03` — Автосоздание `Draft Release` по тегу `v*`:**
   - В [`release-desktop.yml`](../../.github/workflows/release-desktop.yml) добавить изолированную job `publish-release` (`needs: sign`, `if: github.ref_type == 'tag'`, job-level `permissions: { contents: write }`, без `id-token: write`), которая делает `checkout`, скачивает `Sqwidix-signed-linux-installers`, проверяет `sha256sum --check SHA256SUMS` (`14/14 OK`) и создаёт **Draft** Release с 18 ассетами (`16` файлов архива + `ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`).
4. **`V8-P0-04` — Чистка бинарника `h_rust_supervisor`, `*.bak-*` и хардкода веток CI:**
   - Удалить `33` живых файла `backend/swarmdeck/**/*.bak-*` (архив `docs/full-review-2026-11-29/` не трогать).
   - Удалить x86_64 ELF `backend/scripts/h_rust_supervisor`, убрать fallback на него в [`rust_profile.py`](../../harness/src/harness/rust_profile.py) и добавить module-scoped fixture сборки `build_rust_supervisor(tmp_path_factory)` в [`test_rust_profile_supervisor.py`](../../harness/tests/test_rust_profile_supervisor.py) и `backend/tests/unit/test_rust_profile_supervisor.py` (`0` skips без бинарника в git).
   - Заменить хардкод `v0.0.7-work` в [`acceptance.yml`](../../.github/workflows/acceptance.yml) и [`nightly.yml`](../../.github/workflows/nightly.yml) на `'v*-work'`.
   - В `acceptance.yml` (`core-and-wheels`) добавить `openssh-server rsync build-essential` и `SWARMDECK_SHIM_REQUIRED=1`, чтобы [`test_verified_upload_loopback.py`](../../harness/tests/test_verified_upload_loopback.py) не мог молча пропускаться.
5. **`V8-P0-05` — Улучшение [`vps-sync-and-test.sh`](../../scripts/vps-sync-and-test.sh):**
   - Добавить `rust/bin` в `PATH` для `python` (`0` skips), авто-`pnpm install --frozen-lockfile` в `desktop`, параметризацию `SQWIDIX_VPS_DIR` (без привязки к старым каталогам) и режимы `pg` и `e2e`.

---

### `V8-P1` — Починка `HarnessActuator` и серверный CI-гейт (P0/P1)

1. **`V8-P1-01` — Фикс `write_requires_approval_channel` в [`backend/swarmdeck/runtime/harness.py`](../../backend/swarmdeck/runtime/harness.py):**
   - Передавать в `run_server_task(...)` `approval_mode="ultra"` и fail-closed `confirm` (который отклоняет срабатывания жёсткого пола `guard_reason` с записью в `EventBridge`).
   - Сохранить строгую проверку `confirm is None` в [`server_runtime.py`](../../harness-remote/src/harness_remote/server_runtime.py) (`test_permissions_matrix.py` не ослабляется).
   - Добавить быстрый unit-тест `HarnessActuator._run` (`role="coder"`, `files.write`) и прогнать `backend/tests/integration/test_harness_runtime_pg.py` на PG.
2. **`V8-P1-02` — Целевой CI-джоб `server-and-pg` в [`acceptance.yml`](../../.github/workflows/acceptance.yml):**
   - `services: postgres:16`, установка `./dontdo`, `./harness`, `./backend[dev]`.
   - Прогон: `pytest -m server_deps -q`, `35` целевых файлов `backend/tests/{unit,integration}/test_harness_*.py` + `test_harness_keeper.py` + `test_prune_harness_runtime.py`, и Alembic roundtrip (`upgrade head` → `downgrade 0103` → `upgrade head`).
3. **`V8-P1-03` — PG-тесты crash-recovery и частичной отмены `ChildBridge`:**
   - В `backend/tests/integration/test_harness_runtime_pg.py` и `test_harness_children_pg.py`: подтвердить на PG, что `waiting_children` возобновляется из чекпоинта без дублей, крэш воркера приводит к `reconcile` и чистому `attempt-2` без повторного коммита протухшего lease, а частичная ошибка `ChildBridge.cancel` при остановке родителя фиксируется в `last_cancel_errors` / `BreakageReporter`.

---

### `V8-P2` — Политика `503` и полный бенчмарк `[model.mini]` против Hermes / Gemini CLI (P1)

1. **`V8-P2-01` — Явный fail-closed контракт на `503` (`usage_uncertain=True`) при строгом бюджете:**
   - Сохранить запрет retry при `usage_uncertain=True` и строгом бюджете, добавив явную причину в CLI (`--json` и текст) и `StatusCard.tsx` + регрессионные тесты.
2. **`V8-P2-02` — Бенчмарк `[model.mini]` против Hermes и Gemini CLI:**
   - Зафиксированная рабочая free-модель (`api.zakapi.tech`): `free/deepseek/deepseek-v4.1-flash-1017:free` (подтверждена `HTTP 200`, `cost_usd=0.0`, честный `usage` с `reasoning_tokens`).
   - Восстановить/подготовить окружение Hermes CLI (локальный venv отсутствовал) и Gemini CLI (запуск через системный Node) на стенде.
   - Прогнать единый корпус задач по методике [ОЦЕНКА-СУБАГЕНТОВ.md](../review/ОЦЕНКА-СУБАГЕНТОВ.md) на 4 конфигурациях: Sqwidix `[model]`, Sqwidix `[model]` + `[model.mini]`, Hermes CLI, Gemini CLI.
   - Зафиксировать результаты (токены, USD, время, pass rate, качество) в `docs/sqwidix-v0.0.8/MINI-BENCHMARK.md` и обновить [USER-GUIDE.md](./USER-GUIDE.md).

---

### `V8-P3` — Наблюдаемость и UX Desktop + `ServerChat` без правки замороженного IPC (P1)

*Замороженный Desktop IPC (`docs/sqwidix-v0.0.5/PLAN.md`) не переименовывается.*

1. **`V8-P3-01` — Синхронизация протокола и эмиссия событий в [`sidecar.py`](../../harness-remote/src/harness_remote/sidecar.py):**
   - Добавить `"waiting_children"` в `EVENT_SPECIFIC_FIELDS` в [`cycle_protocol.py`](../../harness/src/harness/cycle_protocol.py), [`protocol.ts`](../../harness-app/src/main/cycle/protocol.ts) и `harness-app/src-tauri/src/cycle/normalizer.rs` (удалён в 0.1.4.0.7, вариант A; + ветка `reduce`).
   - Пробросить `cfg.model_wait_window_s` в `sidecar.py` (отмена в паузе, `provider.retry` / `provider.fallback`).
   - Добавить `child_observer` в `Deps` ([`loop.py`](../../harness/src/harness/loop.py)) и эмитить `child.started` / `child.finished` + заполнять `"children"` в `_handle_status`.
2. **`V8-P3-02` — 5 фаз, `summary`/`limitations` и заголовок ошибок в Desktop UI:**
   - В [`types.ts`](../../harness-app/src/renderer/cycle/types.ts), [`reducer.ts`](../../harness-app/src/renderer/cycle/reducer.ts) и [`StatusCard.tsx`](../../harness-app/src/renderer/cycle/components/StatusCard.tsx): обработка `provider.retry` / `provider.fallback` (баннер ожидания модели), вывод `summary`/`limitations` из `finished`, честные сообщения для `401`/`403` и `503` вместо безусловного «Ошибка модели после повторов».
3. **`V8-P3-03` — Продуктовые UX-фиксы Desktop Settings и первого запуска:**
   - Настройка `[model.fallback]` и `wait_window_s` в Desktop (`ModelConnectionForm.tsx`, `bridge.ts`, `store.rs`) с совместимостью профилей `0.0.5`–`0.0.7` и проверкой `0600` ключей.
   - В [`FirstRunChecklist.tsx`](../../harness-app/src/renderer/shell/FirstRunChecklist.tsx): сохранять статус пройденной проверки для неизменного профиля между перезапусками.
   - В [`ModelsPolicySection.tsx`](../../harness-app/src/renderer/settings/ModelsPolicySection.tsx): убрать заглушку планировщика и связать отображение с `planBeforeEdit`.
4. **`V8-P3-04` — Полнота `ServerChat` и Desktop E2E:**
   - В [`chat_repl.py`](../../harness/src/harness/tui/chat_repl.py) и [`client_session.py`](../../harness/src/harness/client_session.py): дедупликация сообщений потери связи в `_watch` и проекция событий детей/ожидания модели в 5 фаз.
   - Vitest + Electron E2E на `429` retry + отмену в паузе, `401`/`403` без повторов и `503` при строгом бюджете.

---

### `V8-P4` — Полный перевод `harness/tests/` на `sqwidix.*` и `0` warnings в `pytest` (P2)

1. **`V8-P4-01` — Убрать `PytestDeprecationWarning`:**
   - Добавить `addopts = "-p no:asyncio"` в [`harness/pyproject.toml`](../../harness/pyproject.toml) (no-op в core-only CI-venv) и `asyncio_default_test_loop_scope = "function"` в [`backend/pyproject.toml`](../../backend/pyproject.toml).
2. **`V8-P4-02` — Миграция `161` файла `harness/tests/` на `sqwidix.*`:**
   - Перевести импорты в тестах `harness/tests/` (кроме `test_legacy_compat.py`) с `harness.*` на `sqwidix.*`, проверив все строковые `monkeypatch.setattr`.
   - Переаттестовать затронутый `31` файл в `dontdo/tests/fixtures/repository-secret-fixtures.json` (`sha256` и строки) для чистого `scripts/secret_scan.py`.
   - Снизить счётчики в [`rename-baseline.json`](../../scripts/rename-baseline.json) и проверить `rename_guard.py` + `tests/test_rename_guard.py` (`exit 0`, `0` deprecation warnings вне `test_legacy_compat.py`).

---

### `V8-P5` — Нативный `dpkg -i` smoke (`x64` + `arm64`), bump `0.0.8` и релиз (P0)

1. **`V8-P5-01` — Реальная установка/удаление `.deb` в [`release-desktop.yml`](../../.github/workflows/release-desktop.yml):**
   - На `ubuntu-22.04` (`x64`) и `ubuntu-22.04-arm` (`arm64`): `sudo apt-get install -y ./dist-release/$name.deb`, `xvfb-run -a /usr/bin/sqwidix-desktop --no-sandbox` → `exit 1`, `appstreamcli validate --no-net --strict /usr/share/metainfo/Sqwidix.appdata.xml`, `sudo apt-get remove -y sqwidix` (+ проверка установки/удаления `Sqwidix-Electron-*.deb`).
2. **`V8-P5-02` — Bump версии `0.0.8` во всех 6 файлах:**
   - `harness-app/package.json`, `harness-app/src-tauri/Cargo.toml`, `harness-app/src-tauri/Cargo.lock`, `harness-app/src-tauri/tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`.
3. **`V8-P5-03` — Полная матрица, CI, Sigstore и публикация:**
   - Прогнать на `amazon-kokoleka`: Python offline (`0` skips), `server_deps`, `35` целевых `backend/tests/*harness*` + Alembic roundtrip, `wheel` (`0.0.8`, `0` skips), `typecheck` + `vitest` + `pnpm build` + `cargo test --locked` (`0` warnings), Electron E2E, Tauri E2E.
   - Локально: 4 guards + `tests/test_rename_guard.py` (`exit 0`).
   - Пройти CI (`acceptance.yml` с новым `server-and-pg`, `nightly.yml`, `release-desktop.yml` на теге `v0.0.8` с созданием Draft Release), проверить `14/14 OK` и `cosign verify-blob` → `Verified OK`. Публикация Draft → Release — строго по подтверждению владельца (если не получено в `/goal`).
