# Sqwidix v0.0.8 — памятка сессии (`SESSION-HANDOFF`)

## 1. Точка старта

- **Базовая линия:** `v0.0.7` (тег `v0.0.7`, `main` `9d83fc4`, [ACCEPTANCE-EVIDENCE v0.0.7](../sqwidix-v0.0.7/ACCEPTANCE-EVIDENCE.md)).
- **Рабочий каталог и ветка:** `/home/deck/Desktop/sqwidix`, ветка `v0.0.8-work`.
- **Неприкасаемое:** `docs/full-review-2026-11-29/`, `stash@{0}` (`pre-v0.0.7-switch-from-ui-redesign`), чужие worktree в `/home/deck/.cache/`.
- **Инварианты:** не менять замороженный Desktop IPC (`docs/sqwidix-v0.0.5/PLAN.md`); `--no-sandbox` и опасные WebKit-env разрешены **только** в негативных тестах на `exit 1`; секреты только `0600` вне git; полные прогоны тестов/сборок — на `amazon-kokoleka` и GitHub Actions.

## 2. Стенд `amazon-kokoleka`

- Активное окружение от `v0.0.7`: `~/sqwidix-v007/venv/bin/python` (Python `3.14.4`), Node `~/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin`, Rust `~/sqwidix-v004.K8CshT/rust/bin` (`CARGO_HOME=$HOME/sqwidix-v004.K8CshT/cargo`), `tauri-driver` `~/sqwidix-v004.K8CshT/driver/bin`, PostgreSQL (`SWARMDECK_TEST_PG_ADMIN_DSN="postgresql://ubuntu@/postgres?host=/var/run/postgresql"`), `sudo -n true` → `SUDO_OK`.
- В `V8-P0-05` дорабатываем [`scripts/vps-sync-and-test.sh`](../../scripts/vps-sync-and-test.sh) для единого запуска `quick|python|server|pg|wheel|desktop|e2e` с `0` skips.

## 3. Предусловия для `V8-P2` (бенчмарк `[model.mini]` vs Hermes / Gemini CLI)

- Бесплатный маршрут на `https://api.zakapi.tech/v1`: `free/deepseek/deepseek-v4.1-flash-1017:free` (проверен probe `HTTP 200`, `3.27s`, `cost_usd=0.0`). Ключ `0600` на VPS: `/home/ubuntu/.harness/keys/zakapi.key`.
- На момент старта `v0.0.8` локальные обёртки `/home/deck/.local/bin/hermes` (ссылается на отсутствующий `/home/deck/.hermes/hermes-agent/venv/bin/hermes`) и `/home/deck/.local/bin/gemini` (ссылается на отсутствующий `/home/deck/.local/bin/node`) неработоспособны — в рамках `V8-P2-02` нужно восстановить их запуск на стенде перед замерами.

## 4. Локальные guards (обязательно после правок и перед каждым коммитом)

```bash
cd /home/deck/Desktop/sqwidix
./scripts/check-docs && \
  python3 -I -B scripts/secret_scan.py && \
  python3 -I scripts/rename_guard.py && \
  python3 -I scripts/gen_secret_paths.py --check && \
  python3 -I -B tests/test_rename_guard.py -q
```

При переводе `harness/tests/` в `V8-P4-02`: любые правки в `31` зааттестованном файле потребуют обновления `sha256` и номеров строк в [`dontdo/tests/fixtures/repository-secret-fixtures.json`](../../dontdo/tests/fixtures/repository-secret-fixtures.json) так, чтобы `secret_scan.py` возвращал `0 unapproved_findings`.
