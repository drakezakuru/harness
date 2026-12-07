# Sqwidix v0.0.9 — handoff и окружение

- **Базовый тег:** `v0.0.8` (`cebfb33`)
- **Целевая ветка:** `v0.0.9-work`
- **Удалённый стенд:** `amazon-kokoleka` (`SQWIDIX_VPS_DIR=sqwidix-v007` или новый каталог, Python `3.14.4`, PostgreSQL, Node `22.22.1`, Rust, `hermes-agent 0.15.2`, `@google/gemini-cli 0.72.1`).
- **Локальные guards:**
  ```bash
  ./scripts/check-docs && python3 -I -B scripts/secret_scan.py && python3 -I scripts/rename_guard.py && python3 -I scripts/gen_secret_paths.py --check && python3 -I -B tests/test_rename_guard.py -q
  ```
- **Жёсткие инварианты:** не менять замороженный Desktop IPC (каналы и bridge-объект); не хранить ключи в git (только `0600` вне репозитория); полные сьюты и сборки гонять только на `amazon-kokoleka` и GitHub Actions.
