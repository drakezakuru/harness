# Sqwidix v0.0.6 — статус готовности

**Состояние на 2026-12-06 (`v0.0.6-work`, коммит `fc4f2fa`).** Пакеты `WS1`–`WS5` реализованы и подтверждены оффлайн-регрессией.

## Закрыто (`WS1`–`WS5`)

- **`WS1` (`cd1fafa`):** `--wait-window` в `cli.py` проброшен в `_local_model` / `FallbackModel`; `test_model_wait_p2_1.py` (3/3).
- **`WS2` (`cd1fafa`, `fc4f2fa`):** `--auto-mode`, сохранение `dod`/`constraints`/`acceptance`/`project` в `task_contract.json`, вопросы в `stderr` при `--json`, `plan -> delegate -> verify`, сохранена строгая проверка `--mode`.
- **`WS3` & `WS4` (`3156a4e`, `fc4f2fa`):** `ChildOutcome` (`tokens_in`, `tokens_out`, `unknown_usage`, `usd`, `elapsed_s`, `model_profile`), агрегация в `Budget` через `ServerChildren._project()`, `ServerChildren.cancel_children()`, `test_v006_server_children_budget.py`.
- **`WS5` (`cd1fafa`, `fc4f2fa`):** дедупликация `WorkerProgressIndicator._run` в `tui/chat_repl.py`, восстановление `repeat=True` в `loop.py`.
- **Верификация (`fc4f2fa`):**
  - целевой прогон на `amazon-kokoleka`: `42 passed, 1 warning in 2.60s`;
  - полный оффлайн-прогон Python на `amazon-kokoleka`: `2398 passed, 1 skipped, 59 deselected, 83 warnings in 138.02s (0:02:18)`;
  - 4 локальных guard-скрипта (`check-docs`, `secret_scan.py`, `rename_guard.py`, `gen_secret_paths.py --check`): все `exit code 0`.

## Осталось (`WS6` — следующая сессия)

1. Принять решение с владельцем по `V5-BUG-02` (маршрут/retry в `nightly`) и `V5-BUG-06` (`arm64`-хост).
2. Проверить десктоп-контур (`harness-app`: Vitest, Rust/Cargo, E2E) на `amazon-kokoleka` с полным `PATH` инструментов.
3. Поднять версию `0.0.6` в 6 файлах (`package.json`, `Cargo.toml`, `Cargo.lock`, `tauri.conf.json`, `pyproject.toml`, `__init__.py`), обновить `USER-GUIDE.md` и `ACCEPTANCE-EVIDENCE.md`.
4. По отдельному разрешению владельца: `git push` `v0.0.6-work`, синхронизация с `main`, тег `v0.0.6`, CI `release-desktop.yml` (`14/14` SHA256SUMS + keyless Sigstore `Verified OK`).
