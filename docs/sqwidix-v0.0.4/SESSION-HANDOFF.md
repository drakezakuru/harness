# Sqwidix v0.0.4 — памятка следующей сессии

Хост всех прогонов: **`amazon-kokoleka`** (SSH-алиас, пользователь `ubuntu`). Локальные полные прогоны не выполнять. Живой ключ уже лежит на сервере: `~/.harness/keys/zakapi.key` (`0600`) и `~/.harness/smoke-zakapi.toml` (`0600`).

## 1. Запуск

- Цель: `/goal @docs/sqwidix-v0.0.4/ выполни Phases 0-5 (Tauri + rename + packages + rewind)`
- Порядок строгий: **P0 → P1 → P2 → P3 → P4 → P5** (`PLAN.md`). P4 можно параллелить с P3 после P2.
- Перед стартом прочитать: `README.md`, `BUGS.md`, `TAURI-READINESS.md`, `PLAN.md`.
- Не начинать `board-narrator` (`D23`); не трогать архивные отчёты v0.0.2/v0.0.3.

## 2. Live-профиль (проверен 2026-12-02)

```toml
[model]
base_url = "https://api.zakapi.tech/v1"
model = "mango367/deepseek-v4.1-flash-1017"
key_file = "/home/ubuntu/.harness/keys/zakapi.key"
```

- Формат файла ключа — только `HARNESS_API_KEY=...` одной строкой, права `600`.
- `free/tencent/hy4-flash:free` **не использовать**: апстрим отдавал HTTP 502.
- `free/deepseek/...:free` нестабилен по latency; `mango367/hy4-flash-free` иногда отвечает прозой вместо JSON.
- `network = "gate"` передаётся параметром цикла, не в TOML.

## 3. Chromium sandbox для live Electron (уже настроен, но проверять)

- `chrome-sandbox` из npm **не** SUID; `--no-sandbox` для live запрещён.
- Постоянный профиль: `/etc/apparmor.d/sqwidix-electron-userns` → `userns` только для бинарника тестовой копии; после изменений/перезагрузки проверять:
  ```bash
  sudo grep -c sqwidix-electron /sys/kernel/security/apparmor/profiles
  ```
- Если копия переехала, профиль привязан к старому абсолютному пути — пересоздать.
- В тестовой копии `node_modules/electron/dist/chrome-sandbox` переименован в `.disabled`; иначе Electron выберет негодный SUID-путь.

## 4. Нерушимые инварианты (из v0.0.3, действуют и здесь)

1. `cycle.start` остаётся `kind: "stream"`; `stream.stop` — точечный `cycle.stop`.
2. Никаких `stderrTail`/`stderr_tail` в `InvokeResult`/`BridgeEvent`/`AppInfo`/Rust IPC (`N4`).
3. В дефолтном fake mode допустимы ровно `["app.info","folder.list"]`; `cycle.status` только при `engineMode === "real"`.
4. `!native` fallback в 6 Settings-тестах сохраняется.
5. `SettingsView` — один lazy-чанк; не дробить внутренние вкладки. JS-чанк строго `< 500 000` байт.
6. Новые параметры `bridge-contract.json` — только реально поддержанные `contract.rs` правила: `bool`, `name`, `text`/`text:N`, `integer:min:max`, `uuid`, `revision`, `cycleId`, `agent`, `relpath`, `paths`, `resolutions`, `execution-settings`. `uuid`, `integer` и `resolutions` уже используются (`modelKeyId`, `targetWriteSeq`, откат).
7. Не ломать `test_intake_cli.py` (careful intake) и `test_breakpoint`-контракт `BreakageReporter(publish=None).delivered is False`.
8. UI time инициализируется только по реальным событиям; не выдумывать точки rewind без блобов.
9. Секреты — только `0600` вне git; значения не печатать.
10. **Движок в пакете.** Установленное приложение не ищет `harness` в PATH; движок лежит в артефакте, отсутствие — явная ошибка установки.
11. **Tauri origin — точный.** Никаких `localhost:*`/`127.0.0.1:*` префиксов для webview; dev-URL только в debug.
12. **IPC-каналы заморожены:** `harness:rpc`, `harness:event`, `window.harnessDesktop` не переименовывать в 0.x.
13. **`gen_secret_paths --check` до P0-04 не считается проверкой:** текущий скрипт всегда перегенерирует.

## 5. Команды гейтов (EC2)

```bash
export SQWIDIX_REPO="$HOME/sqwidix-v003.dpoBqc/repo"   # отдельная копия, не текущий релиз
cd "$SQWIDIX_REPO/harness"
unset HARNESS_LIVE_CONFIG
.venv/bin/pytest -m 'not server_deps' -q --tb=short -rs
.venv/bin/pytest tests/test_self_install*.py -q
cd "$SQWIDIX_REPO"
./scripts/check-docs
harness/.venv/bin/python ./scripts/gen_secret_paths.py --check
```

```bash
export PATH="/home/deck/.nvm/.../bin:$PATH"   # локально не запускать; на EC2 — приватный Node
cd "$SQWIDIX_REPO/harness-app"
pnpm run typecheck
./node_modules/.bin/vitest run --no-file-parallelism
pnpm run build
pnpm run test:e2e
xvfb-run -a pnpm run test:e2e:electron
```

```bash
# Rust/Tauri (появится в P2-01)
cd "$SQWIDIX_REPO/harness-app/src-tauri"
cargo test --test parity
xvfb-run -a pnpm run test:e2e:tauri
```

```bash
# Live (только после mock-гейтов)
export HARNESS_LIVE_CONFIG="$HOME/.harness/smoke-zakapi.toml"
cd "$SQWIDIX_REPO/harness"
.venv/bin/pytest -m live_eval -q
HARNESS_CLI="$SQWIDIX_REPO/harness/.venv/bin/harness" \
  HARNESS_E2E_LIVE=1 xvfb-run -a pnpm run test:e2e:electron --grep '@live'
```

## 6. Известные ограничения, которые нельзя «зеленить» обходом

- `HTTP 502`/`model_error` — провал live-гейта; не заменять на skip/mock.
- Отсутствие `cargo` — не «PASS», а незакрытый гейт P2.
- Отсутствие блоба для `write_seq` — явная ошибка, не «успешный» откат.
- `check-docs` для v0.0.2 ≠ проверка v0.0.3/v0.0.4; после P0-01 должно быть ≥2 активных каталога.
- До P0-04 `gen_secret_paths --check` не доказывал синхронность. После P0-04 он сравнивает байты без записи; явная регенерация — `python3 scripts/gen_secret_paths.py --write`.
- Tauri host-op без позитивного parity-кейса — не «PASS»; заглушка обязана валить gate.
- Пакет без движка — не «установим»; clean-install E2E обязателен.
- Sandbox установленного артефакта должен проверяться в рантайме; `verify-build` grep недостаточен, `--no-sandbox` запрещён.

## 7. Открытые решения владельца

- `V4-O1` закрыт для v0.0.4: MCP исполняется только через stdio, HTTP — проверка подключения.
- `V4-O2`: alias `harness` сохраняется; удаление вне этого релиза.
- `V4-O3`: Flatpak/`.rpm` вне текущих гейтов.
- `V4-O4` закрыт: встроенный движок без жёсткого лимита прироста размера.
