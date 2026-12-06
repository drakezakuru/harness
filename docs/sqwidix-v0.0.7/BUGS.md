# Sqwidix v0.0.7 — дефекты, предупреждения и техдолг на входе

Приоритет: **P0** — блокирует релиз; **P1** — нестабильность CI/стенда или неподтверждённый контур; **P2** — предупреждения сборки/тестов и гигиена.

## Открытые задачи (`V7-P0` .. `V7-P4`)

### `V7-BUG-01` (P1) — Коллизия параллельных `live`-прогонов `nightly.yml`
- **Где:** `.github/workflows/nightly.yml`, `scripts/run-live-acceptance.sh`.
- **Факт из `v0.0.6`:** при одновременном push в `main` и `v0.0.6-work` запуск `47644475894` (`main`) прошёл за `1m49s`, а `47644474071` (`v0.0.6-work`) упал с `Live provider failed: model_error (clean_repo); not retried`.
- **План (`V7-P1`):** `concurrency` для сериализации `live`-джоби + backoff при transient `429`/`503` без ослабления `http-502`.

### `V5-BUG-06` (P1) — `arm64` не проверен на отдельном нативном `arm64`-хосте
- **Где:** `Sqwidix-*-linux-arm64.deb`, `.AppImage`.
- **Суть:** в `v0.0.5` и `v0.0.6` сборка и `verify_engine` выполнялись на CI `ubuntu-22.04-arm`, но без установки/запуска.
- **План (`V7-P2-02`):** автоматизировать `arm64` smoke в CI `ubuntu-22.04-arm` / QEMU `aarch64` (`.deb`, `.AppImage`, `--no-sandbox` → `exit 1`).

### `V6-ENV-01` (P2) — Старый editable-venv и пути инструментов на `amazon-kokoleka`
- **Где:** `~/sqwidix-v004.K8CshT/venv`, `~/sqwidix-v003.dpoBqc/`.
- **Суть:** `pytest` требует `PYTHONPATH=$PWD/src` и `touch` после `rsync`.
- **План (`V7-P0-01`):** развернуть чистый `~/sqwidix-v007/venv` и единый bootstrap-скрипт.

### `V7-BUG-02` (P2) — Предупреждения `Node.js 20` deprecation в GitHub Actions
- **Где:** `.github/workflows/{nightly.yml,release-desktop.yml,acceptance-v004.yml}`.
- **Факт из `v0.0.6`:** аннотации в CI о принудительном запуске Node 20 actions на Node 24.
- **План (`V7-P0-04`):** обновить pinned SHA actions до Node 24-совместимых версий, переименовать `acceptance-v004.yml` → `acceptance.yml`.

### `V7-BUG-03` (P2) — Rust `dead_code` warning в `desktop_data.rs`
- **Где:** `harness-app/src-tauri/src/desktop_data.rs:104` (`function desktop_env is never used`).
- **Факт из `v0.0.6`:** воспроизводится при `cargo test --locked`.
- **План (`V7-P0-02`):** `#[cfg(test)]` или удаление неиспользуемой функции.

### `V7-BUG-04` (P2) — Python `setuptools` и `HARNESS_*` deprecation warnings
- **Где:** `harness/pyproject.toml` (`project.license` TOML table), тесты `test_cli_server_e2e.py`, `test_cli_server_wiring.py`, `test_desktop_resources.py`, `test_execution_policy_cli.py`, `test_installed_package.py`, `test_installed_server_cli.py`.
- **Факт из `v0.0.6`:** `83 warnings` в полном `pytest`, `6 warnings` в wheel-прогоне, warning `setuptools` при сборке wheel.
- **План (`V7-P0-03`):** перейти на SPDX `license` в `pyproject.toml` и `SQWIDIX_*` во внутренних тестах (кроме `test_legacy_compat.py`).

### `V7-BUG-05` (P2) — Отсутствуют AppStream метаданные в AppImage/DEB
- **Где:** `release-desktop.yml` (аннотации `Sqwidix.appdata.xml` / `appstreamcli`).
- **План (`V7-P0-05`):** добавить `Sqwidix.appdata.xml` в упаковку.

## Замечания код-ревью `v0.0.6` (`V7-R1` .. `V7-R4`)

### `V7-BUG-06` (P0) — `WS4` метрики и отмена серверных детей не подключены к бэкенду
- **Где:** `backend/alembic/versions/`, `backend/swarmdeck/core/models/harness_results.py`, `backend/swarmdeck/services/harness_children.py:53-66,367-423`, `harness/src/harness/server_children.py:55-71,308-324`.
- **Суть:** `ChildOutcome` получил поля `tokens_in`, `tokens_out`, `unknown_usage`, `usd`, `elapsed_s`, `model_profile`, но в БД (`harness_results`) и `ChildView` этих полей нет, реальный транспорт `_outcome()` в `harness_children.py` их не заполняет и не реализует `cancel()`. Метод `ServerChildren.cancel_children()` не вызывается в продакшн-коде и глотает ошибки через `except Exception: pass`.
- **План (`V7-R1`):** добавить Alembic-миграцию `0104_harness_result_usage_profile.py` (INSERT-only с сохранением `harness_results_guard`), обновить `HarnessResult`, `ChildView` и `_outcome()`, реализовать `cancel()` в транспорте, подключить `cancel_children()` к остановке родителя и логировать/возвращать ошибки.

### `V7-BUG-07` (P1) — `WS1` `--wait-window` игнорирует отмену на старте, single-model и события UI
- **Где:** `harness/src/harness/cli.py:751-753,783-784`, `harness/src/harness/model.py:188-227`.
- **Суть:** `--wait-window` активируется только при наличии `[model.fallback]` и не настраивается через `harness.toml`; вызов `wait_ready()` в `cli.py:784` не передаёт `cancelled=...` (отмена не прерывает стартовую паузу); `FallbackModel.complete_step()` не эмитит события ожидания в observer/UI.
- **План (`V7-R2`):** передавать `cancelled=...` в `wait_ready()`, поддержать `wait_window_s` в `harness.toml` и single-model режиме, эмитить событие ожидания модели.

### `V7-BUG-08` (P1) — `WS2` `--auto-mode`: неполные вопросы `constraints`/`project` и неатомарная запись контракта
- **Где:** `harness/src/harness/cli.py:799-823`, `harness/src/harness/intake.py:79-101`.
- **Суть:** `cli.py:811` читает `answers.get("constraints")`, но `assess_prompt_completeness()` никогда не задаёт вопрос с `id="constraints"`; ветка `if not project and len(clean) < 25:` (`intake.py:92`) недостижима при `project=str(cfg.workspace.root)`; `task_contract.json` пишется через `write_text` вместо `atomic_write` (`0600`), не регламентировано поведение пустого non-TTY `stdin`.
- **План (`V7-R3`):** добавить вопрос `constraints` в `assess_prompt_completeness()`, исправить условие для `project`, перейти на `atomic_write` (`0600`); при pipe `stdin` читать строки, при пустом non-TTY `stdin`/EOF писать `defaults_used: true` в `task_contract.json` и предупреждение в `stderr`.

### `V7-BUG-09` (P1) — `WS5` прогресс CLI/TUI не различает 5 обязательных состояний
- **Где:** `harness/src/harness/observability.py`, `harness/src/harness/tui/chat_repl.py:129-159`, `harness/src/harness/cli.py`.
- **Суть:** в `v0.0.6` сделана только дедупликация `(step, label)` в `WorkerProgressIndicator._run`, но нет единого разделения 5 состояний (`question`, `child_running`, `waiting_model`, `cancelled` с причиной, `completed` со ссылками на отчёт/сессию) ни в TUI, ни в CLI (`--json`/текст).
- **План (`V7-R4`):** ввести единый формат фаз в `observability.py` и использовать его в `WorkerProgressIndicator` и CLI (`--json` + текст) без изменения замороженного Desktop IPC.
