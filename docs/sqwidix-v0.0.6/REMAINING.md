# Sqwidix v0.0.6 — статус готовности

**Состояние на 2026-12-06 (`v0.0.6-work`).** Пакеты `WS1`–`WS5` реализованы, выполнен bump версии `0.0.6` во всех 6 файлах, добавлен [USER-GUIDE.md](./USER-GUIDE.md), пройдена полная оффлайн-регрессия на `amazon-kokoleka` и 4 локальных guard-скрипта.

## Закрыто (`WS1`–`WS5` + подготовка `WS6`)

- **`WS1` (`cd1fafa`):** `--wait-window` в `cli.py` проброшен в `_local_model` / `FallbackModel`; `test_model_wait_p2_1.py` (3/3).
- **`WS2` (`cd1fafa`, `fc4f2fa`):** `--auto-mode`, сохранение `dod`/`constraints`/`acceptance`/`project` в `task_contract.json`, вопросы в `stderr` при `--json`, `plan -> delegate -> verify`, сохранена строгая проверка `--mode`.
- **`WS3` & `WS4` (`3156a4e`, `fc4f2fa`):** `ChildOutcome` (`tokens_in`, `tokens_out`, `unknown_usage`, `usd`, `elapsed_s`, `model_profile`), агрегация в `Budget` через `ServerChildren._project()`, `ServerChildren.cancel_children()`, `test_v006_server_children_budget.py`.
- **`WS5` (`cd1fafa`, `fc4f2fa`):** дедупликация `WorkerProgressIndicator._run` в `tui/chat_repl.py`, восстановление `repeat=True` в `loop.py`.
- **Подготовка `WS6` (после bump `0.0.6`):**
  - bump `0.0.6` в 6 файлах (`harness-app/package.json`, `harness-app/src-tauri/Cargo.toml`, `harness-app/src-tauri/Cargo.lock`, `harness-app/src-tauri/tauri.conf.json`, `harness/pyproject.toml`, `harness/src/harness/__init__.py`) и [USER-GUIDE.md](./USER-GUIDE.md);
  - Python оффлайн-регрессия на `amazon-kokoleka`: `2398 passed, 1 skipped, 59 deselected, 83 warnings in 147.07s`;
  - Wheel-приёмка на `amazon-kokoleka`: `5 passed, 6 warnings in 22.71s` (`sqwidix-0.0.6`);
  - Desktop Vitest + `pnpm build` на `amazon-kokoleka`: `78 passed (78)` файлов, `411 passed (411)` тестов за `35.30s`;
  - Desktop Cargo на `amazon-kokoleka`: `27 passed, 0 failed` (`lib` + `parity` + `cycle_runtime` + `desktop_upgrade` + `renderer_origin` + `runner_security`);
  - 4 локальных guard-скрипта (`check-docs`, `secret_scan.py`, `rename_guard.py`, `gen_secret_paths.py --check`): все `exit code 0`.

## Осталось (`WS6` — публикация и проверка CI)

1. Зафиксировать коммит подготовки `0.0.6` (включая `nightly.yml` и retry в `run-live-acceptance.sh`).
2. По полученному разрешению владельца: `git push` `v0.0.6-work`, синхронизация `main`, создание и push тега `v0.0.6`, проверка CI `release-desktop.yml` (`14/14` `sha256sum --check` и `cosign verify-blob` `Verified OK`) и `nightly.yml`.
