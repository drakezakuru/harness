# Sqwidix v0.0.7 — памятка сессии (`SESSION-HANDOFF`)

## 1. Точка старта

- **Базовая линия:** `v0.0.6` (`4484c92`, внутренний тег `v0.0.6`, GitHub Release не публикуется; последний публичный релиз — `v0.0.5`).
- **Рабочий каталог и ветка:** `/home/deck/Desktop/sqwidix`, ветка `v0.0.7-work` (создана от `main` `4484c92`).
- **`ui/harness-studio-redesign`:** `0` уникальных коммитов сверх `main` (`V7-P4` закрыт как N/A); прежнее грязное состояние сохранено в `git stash` под именем `pre-v0.0.7-switch-from-ui-redesign`.
- **Секреты и sandbox:** только `0600` вне git; значения не печатать в логи, чат и документы; `--no-sandbox` и опасные WebKit-env запрещены; замороженный IPC-контракт (см. `docs/sqwidix-v0.0.5/PLAN.md`) не переименовывать.

## 2. Хосты и автоматические команды на `amazon-kokoleka`

До выполнения `V7-P0-01` (разворачивания чистого `~/sqwidix-v007/venv`) использовать рабочую связку из `v0.0.6`:

```bash
# 1) Синхронизация и touch
rsync -az --delete --exclude '.git' --exclude 'node_modules' --exclude 'target' --exclude '.venv' --exclude '__pycache__' \
  /home/deck/Desktop/sqwidix/ amazon-kokoleka:~/sqwidix-v007/repo/
ssh amazon-kokoleka 'find ~/sqwidix-v007/repo/harness/src ~/sqwidix-v007/repo/harness/tests -name "*.py" -exec touch {} +'

# 2) Полный оффлайн-прогон Python + Wheel
ssh amazon-kokoleka 'cd ~/sqwidix-v007/repo/harness && \
  PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest \
  -m "not server_deps and not live_eval" --ignore=tests/test_installed_package.py -q'

ssh amazon-kokoleka 'cd ~/sqwidix-v007/repo && \
  PYTHON=~/sqwidix-v004.K8CshT/venv/bin/python bash scripts/test-installed-wheel.sh'

# 3) Vitest, build и Cargo (harness-app)
ssh amazon-kokoleka 'd=$HOME/sqwidix-v004.K8CshT; cd ~/sqwidix-v007/repo/harness-app && \
  export PATH="$d/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$PATH" && \
  pnpm install --frozen-lockfile --offline && \
  pnpm typecheck && pnpm test && pnpm build && \
  cd src-tauri && export PATH="$d/rust/bin:$PATH" CARGO_HOME="$d/cargo" && \
  cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security'
```

## 3. Локальные guards (после каждой правки)

```bash
./scripts/check-docs && \
  python3 scripts/secret_scan.py && \
  python3 scripts/rename_guard.py && \
  python3 scripts/gen_secret_paths.py --check
```

## 4. Порядок выполнения `v0.0.7`

1. `V7-P0`: чистый venv на `amazon-kokoleka`, фиксы предупреждений Rust/Python/CI/AppStream.
2. `V7-P1`: `concurrency` в `nightly.yml` + backoff (`15s/30s`) в `run-live-acceptance.sh` + mock-тест.
3. `V7-R1`..`V7-R4`: миграция `0104` + `harness_children.py`, `wait_ready(cancelled=...)`, `intake.py` (`constraints` + `atomic_write` + non-TTY `defaults_used`), 5 фаз в `observability.py`.
4. `V7-P2`: существующие Tauri/Electron E2E на `amazon-kokoleka` + автоматический `arm64` smoke в CI (`ubuntu-22.04-arm`) / QEMU `aarch64`.
5. `V7-P3`: прогон `pytest -m server_deps` на `amazon-kokoleka` (бенчмарк `[model.mini]` и `V7-P4` вне скоупа `v0.0.7`).
6. `V7-P5`: bump `0.0.7` в 6 файлах, полная матрица, `ACCEPTANCE-EVIDENCE.md`, push/tag/CI `release-desktop.yml` и публикация GitHub Release `v0.0.7` только по отдельному разрешению владельца.
