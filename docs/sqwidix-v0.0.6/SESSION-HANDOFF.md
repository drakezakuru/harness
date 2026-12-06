# Sqwidix v0.0.6 — памятка следующей сессии

## 1. Текущая точка

- **Локальный worktree:** `/home/deck/.cache/sqwidix-v006/work`
- **Ветка:** `v0.0.6-work` от `v0.0.5` (`48da4c0`), `HEAD`: `fc4f2fa` (дерево чистое).
- **Чужие ветки:** `ui/harness-studio-redesign` не трогать.
- **VPS для полных прогонов:** `amazon-kokoleka` (пользователь `ubuntu`), зеркало в `~/sqwidix-v006/repo/`.

## 2. Инструменты и команды на `amazon-kokoleka`

После каждого `rsync` делать `touch` изменённых файлов и передавать `PYTHONPATH=$PWD/src` для `pytest`, так как editable-установка в `~/sqwidix-v004.K8CshT/venv` указывает на старый каталог.

```bash
# 1) Синхронизация и touch
rsync -az --delete --exclude '.git' --exclude 'node_modules' --exclude 'target' --exclude '.venv' --exclude '__pycache__' \
  /home/deck/.cache/sqwidix-v006/work/ amazon-kokoleka:~/sqwidix-v006/repo/
ssh amazon-kokoleka 'find ~/sqwidix-v006/repo/harness/src ~/sqwidix-v006/repo/harness/tests -name "*.py" -exec touch {} +'

# 2) Полный оффлайн-прогон Python
ssh amazon-kokoleka 'cd ~/sqwidix-v006/repo/harness && \
  PYTHONPATH=$PWD/src ~/sqwidix-v004.K8CshT/venv/bin/python -m pytest \
  -m "not server_deps and not live_eval" --ignore=tests/test_installed_package.py -q'

# 3) Vitest и Cargo (harness-app)
ssh amazon-kokoleka 'd=$HOME/sqwidix-v004.K8CshT; cd ~/sqwidix-v006/repo/harness-app && \
  export PATH="$d/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$PATH" && \
  pnpm typecheck && pnpm test'

ssh amazon-kokoleka 'd=$HOME/sqwidix-v004.K8CshT; cd ~/sqwidix-v006/repo/harness-app/src-tauri && \
  export PATH="$d/rust/bin:$PATH" CARGO_HOME="$d/cargo" && \
  cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security'
```

## 3. Локальные guards (после каждой правки)

```bash
cd /home/deck/.cache/sqwidix-v006/work && \
  ./scripts/check-docs && \
  python3 scripts/secret_scan.py && \
  python3 scripts/rename_guard.py && \
  python3 scripts/gen_secret_paths.py --check
```

## 4. Порядок работ для `WS6`

1. Подтвердить с владельцем стратегию для `V5-BUG-02` (`nightly`) и наличие `arm64`-хоста (`V5-BUG-06`).
2. Обновить `nightly` workflow под актуальную ветку/маршрут и проверить прогон `live` + `http-502`.
3. Поднять версию `0.0.6` в 6 файлах:
   - `harness-app/package.json`
   - `harness-app/src-tauri/Cargo.toml`
   - `harness-app/src-tauri/Cargo.lock`
   - `harness-app/src-tauri/tauri.conf.json`
   - `harness/pyproject.toml`
   - `harness/src/harness/__init__.py`
4. Прогнать полную матрицу на `amazon-kokoleka` (Python, wheel, Vitest, Cargo, E2E) + 4 guard локально.
5. Обновить `docs/sqwidix-v0.0.6/ACCEPTANCE-EVIDENCE.md` (и при необходимости `USER-GUIDE.md`).
6. Только после явного разрешения владельца: `git push` `v0.0.6-work`, синхронизация с `main`, тег `v0.0.6`, проверка `release-desktop.yml` (`14/14` `sha256sum -c` и `cosign verify-blob` `Verified OK`).
