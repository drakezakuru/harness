# Sqwidix v0.1.0 — handoff и окружение

- **Базовый тег / коммит:** `v0.0.9` (`7b267d1` на ветке `v0.0.9-work`)
- **Целевая ветка:** `v0.1.0-work`
- **Удалённый стенд:** `amazon-kokoleka` (`~/sqwidix-v007/repo`, `~/sqwidix-v007/venv/bin/python`, `PYTEST_DEBUG_TEMPROOT=/srv/swarmdeck-pytest`, `SWARMDECK_TEST_PG_ADMIN_DSN='postgresql://ubuntu@/postgres?host=/var/run/postgresql'`, `~/bench-tools/hermes-venv/bin/hermes`, `~/bench-tools/pw-venv/bin/python`).
- **Локальные guards (обязательно после правок и перед коммитом):**
  ```bash
  ./scripts/check-docs && python3 -I -B scripts/secret_scan.py && python3 -I scripts/rename_guard.py && python3 -I scripts/gen_secret_paths.py --check && python3 -I -B tests/test_rename_guard.py -q
  ```
- **Жёсткие инварианты:**
  - Не ломать замороженный Desktop IPC (каналы и bridge-объект).
  - Не менять внутренние импорты внутри `harness/src/harness/` на `from sqwidix...`, так как `test_installed_server_cli.py` копирует только `harness/`.
  - Секреты только `0600` вне git; полные сьюты и сборки — только на `amazon-kokoleka` и GitHub Actions.
