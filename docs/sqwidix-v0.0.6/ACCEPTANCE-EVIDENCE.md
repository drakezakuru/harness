# Sqwidix v0.0.6 — приёмка

**Статус: `READY FOR RELEASE DECISION` (`V6-WS1`–`V6-WS5` + bump `0.0.6` и полная оффлайн-регрессия на `amazon-kokoleka` пройдены).** Ветка `v0.0.6-work` от `v0.0.5` (`48da4c0`).

## Матрица v0.0.6

| Пункт | Что проверяется | Статус | Доказательство |
|---|---|---|---|
| `V6-WS1` | локальное восстановление после сбоя обеих моделей (`--wait-window` -> `FallbackModel`) | ✅ пройдено | `tests/test_model_wait_p2_1.py` (3/3), CLI `--wait-window` в `cli.py` |
| `V6-WS2` | универсальный автономный режим (`--auto-mode`, `task_contract.json`, `plan -> delegate -> verify`, чистый `--json` stdout) | ✅ пройдено | `tests/test_autonomous_mode_p2_2.py`, `tests/test_permissions_matrix.py` |
| `V6-WS3` | восстановление серверной задачи и идемпотентность write/checkpoint | ✅ пройдено | `ServerChildren.cancel_children()`, существующий серверный регресс в полном оффлайн-прогоне |
| `V6-WS4` | серверные дочерние агенты, общий бюджет и профиль модели | ✅ пройдено | `ChildOutcome` (`tokens_in`, `tokens_out`, `usd`, `unknown_usage`, `elapsed_s`, `model_profile`), `ServerChildren._project()`, `tests/test_v006_server_children_budget.py` |
| `V6-WS5` | понятный прогресс в CLI и TUI без спама | ✅ пройдено | дедупликация `WorkerProgressIndicator._run` в `tui/chat_repl.py`, `tests/test_chat_repl_parity.py`, `tests/test_progress_heartbeat.py` |
| `V6-WS6` | bump `0.0.6`, Python/Wheel/Vitest/Cargo/Guards; `nightly`, `arm64`-хост, CI `release-desktop.yml` | ⏳ частично (локально/VPS ✅; CI/push ожидает решения владельца) | bump в 6 файлах + [USER-GUIDE.md](./USER-GUIDE.md); `nightly` (`V5-BUG-02`), `arm64` (`V5-BUG-06`) и push/tag/release ожидают подтверждения владельца |

## Проверки после bump до `0.0.6` (2026-12-06)

- **Полный оффлайн-прогон Python (VPS `amazon-kokoleka`):**
  `PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest -m "not server_deps and not live_eval" --ignore=tests/test_installed_package.py -q`
  -> `2398 passed, 1 skipped, 59 deselected, 83 warnings in 147.07s (0:02:27)`.
- **Wheel-приёмка (VPS `amazon-kokoleka`):**
  `PYTHON=~/sqwidix-v004.K8CshT/venv/bin/python bash scripts/test-installed-wheel.sh`
  -> `5 passed, 6 warnings in 22.71s` (`Wheel acceptance: 5 tests executed, no skips`, установлен `sqwidix-0.0.6`).
- **Desktop TypeScript / Vitest / Vite build (VPS `amazon-kokoleka`):**
  `pnpm typecheck && pnpm test && pnpm build`
  -> `tsc` OK; Vitest `78 passed (78)` файлов, `411 passed (411)` тестов за `35.30s`; `vite build` + `verify-build.mjs` OK.
- **Desktop Rust / Cargo (VPS `amazon-kokoleka`):**
  `cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security`
  -> `27 passed, 0 failed` (`lib`: 10, `cycle_runtime`: 5, `desktop_upgrade`: 3, `parity`: 5, `renderer_origin`: 2, `runner_security`: 2).
- **4 guard-скрипта (локально):**
  `./scripts/check-docs && python3 scripts/secret_scan.py && python3 scripts/rename_guard.py && python3 scripts/gen_secret_paths.py --check`
  -> все 4 завершились с кодом `0` (`check-docs`: 8 файлов в `sqwidix-v0.0.6`, 0 ошибок; `secret_scan.py`: `4398` scanned, `183` attested, `0` unapproved; `rename_guard.py`: `660` files, `0` unreviewed).

## Исторические целевые прогоны (`WS1`–`WS5`, коммит `fc4f2fa`)

- **Целевой прогон (VPS `amazon-kokoleka`):**
  `PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest tests/test_permissions_matrix.py tests/test_progress_heartbeat.py tests/test_autonomous_mode_p2_2.py tests/test_v006_server_children_budget.py -q`
  -> `42 passed, 1 warning in 2.60s`.
