# Sqwidix v0.0.7 — пошаговый автоматизированный план (`V7-P0` .. `V7-P5`)

Правило приёмки как в `v0.0.4`: **каждый гейт доказывает поведение автоматически** (скрипт, `pytest`, `vitest`, `cargo test`, E2E или CI-джоб), без ручных «посмотрели глазами» без артефакта.

**Хосты:**
- `amazon-kokoleka` (`ubuntu`, `x86_64`) — полные прогоны (Python offline, `pytest -m server_deps`, Wheel, Vitest, Cargo, существующие Tauri/Electron E2E).
- CI `ubuntu-22.04-arm` (или локальный QEMU `aarch64`) — автоматический `arm64` smoke (`.deb`, `.AppImage`, `--no-sandbox` → `exit 1`).

---

## Phase 0 (`V7-P0`) — Чистое окружение, техдолг и гигиена сборки

**Цель:** убрать все предупреждения сборки/тестов и зависимость от `V6-ENV-01`.

- **`V7-P0-01` — Чистый venv и bootstrap на `amazon-kokoleka` (`V6-ENV-01`).**
  - Действие: создать `scripts/vps-sync-and-test.sh` (или расширить инструкцию в `SESSION-HANDOFF.md`), развернуть чистый `~/sqwidix-v007/venv` с актуальным `pip install -e ./harness[dev,backend-test]`, чтобы `pytest` работал без ручного `touch` и старого пути `~/sqwidix-v004.K8CshT/venv`.
  - Проверка: `~/sqwidix-v007/venv/bin/python -c 'import sqwidix; print(sqwidix.__version__)'` возвращает `0.0.7` (или текущую версию worktree).
- **`V7-P0-02` — Rust `dead_code` warning (`desktop_env`).**
  - Файлы: `harness-app/src-tauri/src/desktop_data.rs:104`.
  - Действие: пометить `desktop_env` атрибутом `#[cfg(test)]` (если используется только в тестах) или удалить неиспользуемый код, проверив все вызовы в `src/` и `tests/`.
  - Проверка: `cargo test --locked ...` собирается с **0 warnings** в крейте `sqwidix-desktop`.
- **`V7-P0-03` — Python `pyproject.toml` license & `HARNESS_*` warnings в тестах.**
  - Файлы: `harness/pyproject.toml`, `harness/tests/test_cli_server_e2e.py`, `test_cli_server_wiring.py`, `test_desktop_resources.py`, `test_execution_policy_cli.py`, `test_installed_package.py`, `test_installed_server_cli.py`.
  - Действие:
    - заменить `license = { file = "LICENSE" }` в `pyproject.toml` на SPDX-строку `license = "AGPL-3.0-or-later"` и `license-files = ["LICENSE", "NOTICE"]` (убирает warning `setuptools` до 2027-Feb-18);
    - перевести внутренние тесты с deprecated `HARNESS_*` env-переменных (пароль владельца и пути установленных Python-окружений) на `SQWIDIX_*` (оставив `test_legacy_compat.py` для проверки обратной совместимости `HARNESS_*`).
  - Проверка: `scripts/test-installed-wheel.sh` и целевой `pytest` проходят без deprecation warnings по `setuptools` и env-именам.
- **`V7-P0-04` — Переход CI workflows на Node.js 24 actions и cleanup `acceptance-v004.yml`.**
  - Файлы: `.github/workflows/nightly.yml`, `.github/workflows/release-desktop.yml`, `.github/workflows/acceptance-v004.yml` → `.github/workflows/acceptance.yml`.
  - Действие: обновить SHA-пины actions (`checkout`, `setup-python`, `setup-node`, `upload-artifact`, `download-artifact`, `pnpm/action-setup`) до версий на Node.js 24; переименовать `acceptance-v004.yml` → `acceptance.yml` и обновить `branches: [v0.0.7-work, main]`.
  - Проверка: 0 аннотаций про Node.js 20 deprecation в GitHub Actions.
- **`V7-P0-05` — AppStream метаданные для Linux AppImage/DEB.**
  - Файлы: `harness-app/packaging/Sqwidix.appdata.xml`, `harness-app/packaging/repack-appimage.sh`, `release-desktop.yml`.
  - Действие: добавить валидный `usr/share/metainfo/Sqwidix.appdata.xml` в упаковку, чтобы убрать AppStream-аннотации в `release-desktop.yml`.
  - Проверка: `appstreamcli validate` (если установлен) или проверка наличия файла в `squashfs-root/usr/share/metainfo/`.

**Gate `V7-P0`:** 0 `dead_code` warnings в Cargo, 0 `setuptools` license warnings, чистый venv на VPS, 4 локальных guard `exit 0`.

---

## Phase 1 (`V7-P1`) — Автоматическая устойчивость `nightly.yml` и `live_eval`

**Цель:** исключить падения `nightly.yml` от параллельных push и кратковременных `429`/`503` free-маршрута.

- **`V7-P1-01` — Сериализация `live` в `.github/workflows/nightly.yml`.**
  - Действие: добавить `concurrency` на job `live` (`group: sqwidix-live-provider`, `cancel-in-progress: false`), чтобы одновременный push в `main` и рабочую ветку не бил в free-API параллельно.
- **`V7-P1-02` — Управляемый backoff в `scripts/run-live-acceptance.sh` и `test_roles_eval_benchmark.py`.**
  - Действие:
    - в `scripts/run-live-acceptance.sh` вынести повторы в цикл с паузами (например, 3 попытки с задержкой 15s / 30s) при transient-сбоях;
    - проверить, что `http-502` джоба (`test_http_502_becomes_model_error_without_an_implicit_retry`) остаётся полностью детерминированной и делает ровно 1 запрос.
- **`V7-P1-03` — Локальный mock-тест retry-обёртки `run-live-acceptance.sh`.**
  - Действие: добавить автоматический тест (unit/shell), проверяющий, что при `401`/`403` или невалидном конфиге скрипт останавливается без лишних повторов, а при transient-сбое повторяет заданное число раз.

**Gate `V7-P1`:** `nightly.yml` зелёный (`live` + `http-502`) даже при одновременном push в `main` и `v0.0.7-work`.

---

## Code Review Fixes (`v0.0.6`, `V7-R1` .. `V7-R4`)

**Цель:** закрыть функциональные недоделки и замечания код-ревью `v0.0.5..v0.0.6` (`V7-BUG-06` .. `V7-BUG-09`) до прогона сквозных стендов и релиза `v0.0.7`.

- **`V7-R1` — Довести `WS4` в бэкенде и ядре (`V7-BUG-06`, P0).**
  - Файлы: `backend/alembic/versions/0104_harness_result_usage_profile.py` (новая миграция от `0103_ledger_cache_write.py`), `backend/swarmdeck/core/models/harness_results.py`, `backend/swarmdeck/services/harness_children.py:53-66,367-423`, `harness/src/harness/server_children.py:55-71,308-324`, тесты `harness/tests/test_v006_server_children_budget.py` и `backend/`.
  - Действие:
    - добавить Alembic-миграцию `0104_harness_result_usage_profile.py` с явными колонками `tokens_in`, `tokens_out`, `unknown_usage`, `usd`, `elapsed_s`, `model_profile` в `harness_results` (заполняются при `INSERT`, не нарушая `harness_results_guard` trigger) и обновить ORM-модель `HarnessResult`;
    - обновить `ChildView` и `_outcome()` в `harness_children.py` для передачи всех 6 полей в `ChildOutcome`;
    - реализовать `cancel(child_id)` в серверном транспорте (переиспользовав инфраструктуру отмены из `0099_delegate_cancel_receipts.py`), подключить `ServerChildren.cancel_children()` к остановке/отмене родителя и убрать тихий `except Exception: pass` (логировать/возвращать ошибки).
  - Проверка: миграция + интеграционный тест `backend + ServerChildren` подтверждают свёрку бюджета с детьми и каскадную отмену без утечек.
- **`V7-R2` — Довести `WS1` окно ожидания моделей (`V7-BUG-07`, P1).**
  - Файлы: `harness/src/harness/cli.py:751-753,783-784`, `harness/src/harness/model.py:188-227`, `harness/src/harness/config.py`, `harness/tests/test_model_wait_p2_1.py`.
  - Действие:
    - передавать `cancelled=...` в `wait_ready()` на старте в `cli.py`;
    - поддержать `wait_window_s` в `harness.toml` и для single-model конфигурации (без `[model.fallback]`);
    - эмитить структурированное событие перехода в ожидание/retry-окно для observer/UI.
  - Проверка: тесты отмены во время стартового ожидания, немедленный стоп на `401`/`403`, строгий бюджет при `usage_uncertain`, отсутствие двойной записи файла после восстановления.
- **`V7-R3` — Довести `WS2` `--auto-mode` (`V7-BUG-08`, P1).**
  - Файлы: `harness/src/harness/intake.py:79-101`, `harness/src/harness/cli.py:799-823`, `harness/tests/test_autonomous_mode_p2_2.py`.
  - Действие:
    - добавить вопрос про ограничения (`id="constraints"`) в `assess_prompt_completeness()` и исправить недостижимую ветку вопроса про `project` (спрашивать, только если каталог явно не передан через `--workdir`/`--config`);
    - записывать `task_contract.json` через `atomic_write` (права `0600`);
    - поведение non-TTY `stdin`: если строки переданы через pipe — читать их; при пустом `stdin`/EOF в non-TTY выставлять `defaults_used: true` в `task_contract.json` и выводить предупреждение в `stderr`.
  - Проверка: автотесты на полный/неполный промпт, piped stdin и пустой non-TTY stdin (`defaults_used=true` + warning в `stderr`) с проверкой прав `0600` у `task_contract.json`.
- **`V7-R4` — Довести `WS5` прогресс CLI/TUI (`V7-BUG-09`, P1).**
  - Файлы: `harness/src/harness/observability.py`, `harness/src/harness/tui/chat_repl.py:129-159`, `harness/src/harness/cli.py`, `harness/tests/test_chat_repl_parity.py`, `harness/tests/test_progress_heartbeat.py`.
  - Действие: ввести единый формат 5 состояний (`question`, `child_running`, `waiting_model`, `cancelled` с причиной, `completed` со ссылками на отчёт/сессию) в `observability.py` и подключить его к `WorkerProgressIndicator` (`tui/chat_repl.py`) и CLI observer (`--json` и текст) без изменения замороженного Desktop IPC.
  - Проверка: unit/CLI-тесты покрывают все 5 состояний, `--json` и текстовый вывод, а также отсутствие повторяющихся строк при длительном ожидании.

**Gate `V7-R`:** все 4 фикс-задачи (`V7-R1`..`V7-R4`) закрыты автотестами, Alembic-миграция `0104` применима/откатывается чисто, `test_v006_server_children_budget.py`, `test_model_wait_p2_1.py`, `test_autonomous_mode_p2_2.py`, `test_chat_repl_parity.py`, `test_progress_heartbeat.py` зелёные.

---

## Phase 2 (`V7-P2`) — Существующие E2E и автоматический `arm64` smoke

**Цель:** прогнать существующие Tauri/Electron E2E на `amazon-kokoleka` и закрыть `V5-BUG-06` автоматическим `arm64` smoke в CI (без новых многочасовых stress/upgrade-стендов).

- **`V7-P2-01` — Прогон существующих Tauri E2E и Electron E2E на `amazon-kokoleka`.**
  - Файлы: `harness-app/scripts/` (`test-e2e-tauri.mjs`, Electron E2E), `harness-app/tests/`.
  - Действие: выполнить существующие E2E-наборы для Tauri и Electron на `amazon-kokoleka` после `V7-R1`..`V7-R4`.
  - Проверка: 0 пропусков, валидные квитанции, 0 утечек секретов.
- **`V7-P2-02` — Автоматический `arm64` smoke (`V5-BUG-06`).**
  - Действие: добавить в CI (`release-desktop.yml` / job `ubuntu-22.04-arm`, либо QEMU `aarch64` стенд) автоматический шаг проверки `Sqwidix-0.0.7-linux-arm64.deb` и `.AppImage`: установка/распаковка, `sqwidix-engine --help`, smoke-запуск и негативная проверка `--no-sandbox` → `exit 1`.

**Gate `V7-P2`:** Tauri E2E, Electron E2E и автоматический `arm64` smoke зелёные, результаты зафиксированы в `ACCEPTANCE-EVIDENCE.md`.

---

## Phase 3 (`V7-P3`) — Серверный контур `server_deps` на VPS

**Цель:** подтвердить `WS3`/`WS4` (включая `V7-R1` в `harness_children.py` и `0104`) прогоном `pytest -m server_deps` на `amazon-kokoleka`. Бенчмарк `[model.mini]` против Hermes и Gemini CLI вынесен за рамки `v0.0.7`.

- **`V7-P3-01` — Прогон `pytest -m server_deps` на `amazon-kokoleka`.**
  - Действие: прогнать `pytest -m server_deps` и целевые тесты `backend/` + `harness_children` на `amazon-kokoleka` (покрывают crash/recovery чекпоинта, «один победитель», метрики `ChildOutcome`, бюджет и отмену детей).
  - Проверка: `pytest -m server_deps` зелёный, без регрессий.

**Gate `V7-P3`:** `server_deps` и backend-тесты `V7-R1` зелёные на `amazon-kokoleka`.

---

## Phase 4 (`V7-P4`) — Закрыто / N/A (`ui/harness-studio-redesign`)

**Статус:** закрыто без действий (`git log main..ui/harness-studio-redesign` пуст — `0` уникальных коммитов сверх `main`; старые артефакты Desktop сохранены в `git stash` как `pre-v0.0.7-switch-from-ui-redesign`).

---

## Phase 5 (`V7-P5`) — Bump `0.0.7`, полная матрица и публичный релиз

- **`V7-P5-01` — Bump версии `0.0.7`** в 6 файлах (`package.json`, `Cargo.toml`, `Cargo.lock`, `tauri.conf.json`, `pyproject.toml`, `__init__.py`) и финализация `docs/sqwidix-v0.0.7/USER-GUIDE.md` (`0.0.5 / 0.0.6 → 0.0.7`).
- **`V7-P5-02` — Полная автоматическая регрессия** на `amazon-kokoleka`:
  - Python offline (`pytest -m "not server_deps and not live_eval"`), `server_deps`, `scripts/test-installed-wheel.sh` (0 skips);
  - `pnpm typecheck && pnpm test && pnpm build`, `cargo test --locked ...`, существующие Tauri/Electron E2E;
  - 4 локальных guard (`check-docs`, `secret_scan.py`, `rename_guard.py`, `gen_secret_paths.py --check`).
- **`V7-P5-03` — Релиз `v0.0.7` (только по отдельному разрешению владельца):**
  - `git push` `v0.0.7-work`, синхронизация `main`, тег `v0.0.7` (без публикации GitHub Release для `v0.0.6`);
  - CI `release-desktop.yml`: `x64` + `arm64`, автоматический `arm64` smoke, 14/14 `sha256sum --check`, `cosign verify-blob` `Verified OK`;
  - зелёный `nightly.yml` (`live` + `http-502`) и публикация GitHub Release `v0.0.7`.
