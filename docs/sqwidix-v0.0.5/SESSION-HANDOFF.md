# Sqwidix v0.0.5 — памятка следующей сессии

Хост полных прогонов: **`amazon-kokoleka`** (SSH-алиас, пользователь `ubuntu`). Локальные полные прогоны не выполнять.

## 1. Состояние на 2026-12-04

- **v0.0.4 закрыта** на `16c7a211621bd773bdc912dca7b2b3b0297fcf5f`: acceptance 4/4 (`47290986860`), nightly live+502 (`47291542242`), подписанный релиз (`47325253736`), 14/14 checksums, Sigstore Verified OK.
- **v0.0.5 не начата.** Есть только документы и измеренный кандидат fast-path.
- Репозиторий `drakezakuru/harness` — **public** (решение владельца 2026-12-04). Тег/релиз не создавались.
- Ветка для работ: `ui/sqwidix-v004-acceptance` / `16c7a21`; рабочее дерево `ui/harness-studio-redesign` грязное — не перезаписывать.

## 2. Live-профиль (2026-12-04)

```toml
[model]
base_url = "https://api.zakapi.tech/v1"
model = "free/deepseek/deepseek-v4.1-flash-1017:free"
key_file = "/home/ubuntu/.harness/keys/zakapi.key"
```

- Файл ключа — одна строка с legacy-именем переменной ключа (формат зафиксирован в [v0.0.4 SESSION-HANDOFF](../sqwidix-v0.0.4/SESSION-HANDOFF.md)), права `0600`.
- `mango367/deepseek-v4.1-flash-1017` стабильно отдаёт **429**; `free/deepseek/...:free` иногда **503** `upstream unavailable` (проходит после паузы).
- `network = "gate"` передаётся параметром цикла, не в TOML.
- Секреты в чат/логи не печатать. В гостевую VM ключ попадает только read-only 9p-файлом.

## 3. Каталоги и инструменты

- Рабочий каталог VPS: `/home/ubuntu/sqwidix-v004.K8CshT/` (repo, venv, rust, cargo, logs).
- Rust: `$d/rust/bin`, `CARGO_HOME=$d/cargo`; Node 24.22.3 в `~/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin`; pnpm 10.34.9.
- Гостевая VM: `/home/ubuntu/sqwidix-v004.K8CshT/p3-manual-desktop.wdYUSYq1/` (QEMU TCG, VNC 16080, SSH 16081).
- Fast-path патч: `/home/deck/.cache/sqwidix-artifact-fast.mQFCTLPM/artifact-fast-r3.patch` (SHA-256 `c12731dd…`).
- Подписанный набор 0.0.4: `proof/signed-47325253736/` (SHA256SUMS, bundle, verify log).

## 4. Команды

```bash
# VPS
d=$HOME/sqwidix-v004.K8CshT; cd $d/repo/harness-app/src-tauri
export PATH="$d/rust/bin:$PATH" CARGO_HOME="$d/cargo"
cargo check --locked
cargo test --locked --lib --test parity --test cycle_runtime --test desktop_upgrade --test renderer_origin --test runner_security

cd $d/repo/harness-app
export PATH="$d/venv/bin:$HOME/sqwidix-v003.dpoBqc/tools/node/node_modules/.bin:$PATH"
pnpm typecheck && pnpm test && pnpm build

cd $d/repo/harness
python -m pytest -m 'not server_deps and not live_eval' --ignore=tests/test_installed_package.py -q
```

## 5. Инварианты и порядок

- Секреты — только `0600`; публикация/тег/релиз — только по разрешению владельца.
- Sandbox не ослаблять; `--no-sandbox` и опасные WebKit-переменные запрещены.
- Сначала WS1 (fast-path) и тесты, затем WS2 (конфиг), WS3 (совместимость), WS4 (пакеты/подпись), WS5 (матрица).
- Перед стартом прочитать `README.md`, `PLAN.md`, `BUGS.md`, `CLIENT-NEEDS.md`.
- Полные прогоны — только на VPS; после rsync делать `touch` изменённых файлов, иначе cargo/pytest пропустят пересборку.
