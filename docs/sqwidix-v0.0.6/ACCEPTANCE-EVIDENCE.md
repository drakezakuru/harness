# Sqwidix v0.0.6 — приёмка

**Статус: `READY FOR WS6` (`V6-WS1`–`V6-WS5` реализованы и проверены).** Ветка `v0.0.6-work` от `v0.0.5` (`48da4c0`).

## Матрица v0.0.6

| Пункт | Что проверяется | Статус | Доказательство |
|---|---|---|---|
| `V6-WS1` | локальное восстановление после сбоя обеих моделей (`--wait-window` -> `FallbackModel`) | ✅ пройдено | `tests/test_model_wait_p2_1.py` (3/3), CLI `--wait-window` в `cli.py` |
| `V6-WS2` | универсальный автономный режим (`--auto-mode`, `task_contract.json`, `plan -> delegate -> verify`, чистый `--json` stdout) | ✅ пройдено | `tests/test_autonomous_mode_p2_2.py`, `tests/test_permissions_matrix.py` |
| `V6-WS3` | восстановление серверной задачи и идемпотентность write/checkpoint | ✅ пройдено | `ServerChildren.cancel_children()`, существующий серверный регресс в полном оффлайн-прогоне |
| `V6-WS4` | серверные дочерние агенты, общий бюджет и профиль модели | ✅ пройдено | `ChildOutcome` (`tokens_in`, `tokens_out`, `usd`, `unknown_usage`, `elapsed_s`, `model_profile`), `ServerChildren._project()`, `tests/test_v006_server_children_budget.py` |
| `V6-WS5` | понятный прогресс в CLI и TUI без спама | ✅ пройдено | дедупликация `WorkerProgressIndicator._run` в `tui/chat_repl.py`, `tests/test_chat_repl_parity.py`, `tests/test_progress_heartbeat.py` |
| `V6-WS6` | nightly, arm64-хост, сборка 0.0.6 и keyless Sigstore | ⏳ запланировано | ожидает решения владельца на push / release / arm64 smoke |

## Проверки после финальных правок

- **Целевой прогон (VPS `amazon-kokoleka`):**
  `PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest tests/test_permissions_matrix.py tests/test_progress_heartbeat.py tests/test_autonomous_mode_p2_2.py tests/test_v006_server_children_budget.py -q`
  -> `42 passed, 1 warning in 2.60s`.
- **Полный оффлайн-прогон Python (VPS `amazon-kokoleka`):**
  `PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest -m "not server_deps and not live_eval" --ignore=tests/test_installed_package.py -q`
  -> `2398 passed, 1 skipped, 59 deselected, 83 warnings in 138.02s (0:02:18)`.
- **4 guard-скрипта (локально):**
  `./scripts/check-docs`, `python3 scripts/secret_scan.py`, `python3 scripts/rename_guard.py`, `python3 scripts/gen_secret_paths.py --check`
  -> все 4 завершились с кодом `0` (`secret_scan.py`: `4393` scanned, `183` attested, `0` unapproved; `rename_guard.py`: `660` files, `0` unreviewed).
