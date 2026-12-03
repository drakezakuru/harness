# Sqwidix v0.0.3 — Памятка для следующей сессии (`SESSION-HANDOFF.md`)

Этот файл содержит точные параметры запуска, исправленный формат конфига модели и **8 нерушимых ограничений паритета/тестов**, найденных ревизорами.

---

## 1. Как запускать следующую сессию

- Полное выполнение целевого контура: `/goal @docs/sqwidix-v0.0.3/ выполни Phases 0-3 (Electron + CLI + live smoke)`
- Ориентир по приоритету (`V3-D1`):
  1. **Phase 0:** `0` падений `pytest -m "not server_deps"` + зелёный `test_self_install*.py`.
  2. **Phase 1:** фиксы кросс-контрактов (`BUG-01`, `04`, `05`, `08`, `20`, `22`, `24`..`27`, `30`) + интеграция CLI/Sidecar.
  3. **Phase 2:** фиксы Electron Main + Renderer (`BUG-02`, `03`, `10`..`17`, `21`, `23`, `28`, `29`, `31`) + real-sidecar `_electron.launch` E2E.
  4. **Phase 3:** живой smoke CLI + Electron против `https://api.zakapi.tech/v1` и реальный `live_eval`.

---

## 2. Критические инварианты и правила безопасности

1. **Live-профиль для `https://api.zakapi.tech/v1` на `amazon-kokoleka`:**
   - Использовать настроенный на сервере внешний файл ключа `0600` с непустой строкой `HARNESS_API_KEY=...`. Голый ключ без имени переменной не подходит. Существование ключа на машине владельца не означает, что он подготовлен на сервере.
   - Секция `[model]` принимает `key_file`; `network = "gate"` передаётся в параметрах цикла, а не в TOML.
   - Пример `~/.harness/smoke-zakapi.toml` (права `0600`, пути разрешаются на сервере). Заменить пример пути на **фактический абсолютный путь** к файлу для пользователя тестов. Относительные `[workspace].root` и `[session].dir` ниже изолируют CLI в каталоге, указанном через `--workdir` в §4:
   ```toml
   [model]
   base_url = "https://api.zakapi.tech/v1"
   model = "mango367/deepseek-v4.1-flash-1017"
   key_file = "/home/ubuntu/.harness/keys/zakapi.key"

   [workspace]
   root = "."

   [session]
   dir = ".harness/sessions"
   ```
   Ключ и конфиг не включаются в синхронизацию исходников. Если ключ на сервере не подготовлен, live-гейты остаются незакрытыми; не подменять их mock-результатами.
2. **Неприкосновенные границы `v0.0.2`:**
   - Никаких `sk-...` строк в репозитории, тестах, документации или evidence.
   - Корневые `roles/*.md` и `roles/manifest.json` остаются нетронутыми; `harness/src/harness/server_mode.py` не создаётся.
   - `scripts/check-docs` должен возвращать `0`. **Поправка 2026-12-02:** у `gen_secret_paths.py` нет флага `--check`; до реализации в v0.0.4 он всегда перезаписывает файлы и не является проверкой дрейфа.
   - Не делать `git commit`, `git push`, `git reset` и не устанавливать AppImage без явной команды пользователя.

---

## 3. 8 нерушимых тест/паритет-ограничений (`DO NOT BREAK`)

1. **`cycle.start` остаётся `kind: "stream"`:** не переводить в `invoke` (`bridge-cases.json`, `bridge-parity.test.ts`, `supervisor.test.ts`, `test_desktop_bridge_protocol.py`, `src-tauri/tests/parity.rs`). Удерживать `streamId` на `subscribeFollow`, а `stream.stop` перевести на точечный `cycle.stop`.
2. **Правило `N4` по `stderr`:** никогда не добавлять `stderrTail`/`stderr_tail` в `InvokeResult`, `BridgeEvent`, `AppInfo` или Rust IPC (`tests/ipc-contract.test.ts:63,79`, `stream-stop.test.ts:102`, `electron-tauri-parity.test.ts:45,48`, `test_desktop_bridge_protocol.py:513`).
3. **Правило `studio-settings.test.tsx:225-250` на старте:** в дефолтном fake mode допустимы ровно `["app.info", "folder.list"]`. Вызов `cycle.status` делать **только** при `engineMode === "real"`.
4. **`!native` fallback в 6 тестах Settings:** `settings-{skills,hooks,mcp,data-memory}.test.tsx`, `slash-commands.test.tsx`, `cycle-subagents.test.tsx` рендерятся без Electron-моста и проверяют дефолтные строки — сохраняй их при `!native`.
5. **Lazy-loading `SettingsView` одним чанком:** `studio-settings.test.tsx:136-147` переключает 10 вкладок синхронно — не делай `React.lazy` на внутренних вкладках (дели `SettingsView`, `StudioDiffViewer`, `RewindTimeline`).
6. **Ограничение `src-tauri/src/contract.rs:249-409`:** любые новые параметры в `bridge-contract.json` должны использовать только уже поддержанные типы правил (`bool`, `name`, `text:...`, `execution-settings`, enum), иначе упадёт десериализация в Phase 4.
7. **Не ломать `test_intake_cli.py:102-148` и `test_cli_diagnostics_p1_5.py:64-66`:** `careful` REPL обязан запускать `intake_turn` на открытых запросах, а `BreakageReporter(publish=None).notify_delivery(...)` обязан возвращать `delivered=False`.
8. **Display для Electron E2E / live smoke на Linux:** реальное окно Electron запускать с доступным `DISPLAY` или под `xvfb-run -a`.

---

## 4. Карта окружения и команды проверки

### Подготовка `amazon-kokoleka`

- Карточка сервера: `/home/deck/Desktop/боты/infra/servers/amazon-kokoleka/README.md`. SSH-вход: `ssh -o BatchMode=yes -o StrictHostKeyChecking=yes amazon-kokoleka` (алиас для `ubuntu` из карточки; перед первым входом подтвердить ключ хоста). Для Phases 0–3 этот EC2 заменяет `upcloud-3`; локальных прогонов на машине владельца нет.
- На сервере выделить новую приватную рабочую копию и задать `SQWIDIX_REPO` её абсолютным путём. Перенести проверенный снимок именно текущего рабочего дерева, включая нужные незакоммиченные правки и новые исходники/фикстуры. При переносе использовать проверенный список файлов; не копировать весь домашний каталог, ключи, `.env`, сессии, логи, `node_modules`, `.venv` и `dist`. Не подменять рабочий снимок чистым `HEAD` и не записывать его поверх чужого checkout или деплоя.
- Проверить на Ubuntu Python ≥3.11 с `venv`, Node 24 и `pnpm` версии из `harness-app/package.json`; использовать установку зависимостей в отдельной копии, не пути со Steam Deck. Для Chromium/Electron нужны браузерные системные библиотеки, `xvfb-run` и `xauth`. Если системных пакетов не хватает, зафиксировать недостающие зависимости до запуска. Продуктовые порты наружу не открывать; mock и Chromium preview слушают loopback **на сервере**.

```bash
# Выполнять на amazon-kokoleka после подготовки SQWIDIX_REPO.
: "${SQWIDIX_REPO:?Укажите абсолютный путь к копии на amazon-kokoleka}"
cd "$SQWIDIX_REPO"
python3 -m venv harness/.venv
harness/.venv/bin/python -m pip install -e './harness[dev]'
cd harness-app
pnpm install --frozen-lockfile
pnpm exec playwright install chromium
```

### Gates Phase 0–2: без реального провайдера

```bash
cd "$SQWIDIX_REPO/harness"
unset HARNESS_LIVE_CONFIG
.venv/bin/pytest -m 'not server_deps' -q --tb=short
.venv/bin/pytest tests/test_self_install*.py -q

cd "$SQWIDIX_REPO"
./scripts/check-docs
harness/.venv/bin/python ./scripts/gen_secret_paths.py   # v0.0.4: добавить --check; текущий вызов = перегенерация

cd "$SQWIDIX_REPO/harness-app"
export PATH="$SQWIDIX_REPO/harness/.venv/bin:$PATH"
export HARNESS_CLI="$SQWIDIX_REPO/harness/.venv/bin/harness"
pnpm run typecheck
./node_modules/.bin/vitest run --no-file-parallelism
pnpm run build
pnpm run test:e2e
xvfb-run -a pnpm run test:e2e:electron
```

В Phase 1 отдельно прогнать `pytest -q tests/test_sidecar_http_subprocess.py` с реальным `harness sidecar` и loopback mock HTTP LLM. `test:e2e:electron` использует `playwright.electron.config.ts` и собранный main. `test:e2e` (Chromium) не заменяет нативный тест. Прогон mock использует только синтетический ключ и отдельный временный профиль; live-ветка требует рабочий Chromium sandbox.

Для запуска инструментов проекта по умолчанию сеть закрыта. В `harness run`/`harness chat` `--network gate` включает запрос разрешения в интерактивном терминале; без терминала запросы запрещаются. `--trusted-command NAME=SHA256` допускает только проверенную версию проектной команды. `--trusted-mcp-file` — опциональный профиль доверенного stdio-исполнителя, задаваемый владельцем из CLI (`run`, `chat`, `sidecar`): абсолютный путь, файл `0600` вне воркспейса, фиксированный argv и allowlist инструментов. Файлы MCP из воркспейса не используются для запуска процессов. В нативных Settings HTTPS probe делает проверку соединения, а не вызов инструментов.

### Phase 3: live CLI и Electron

На том же сервере подготовить live-профиль по §2. Использовать выделенный временный воркспейс, а не checkout; передать модели только синтетические тестовые данные. Не выводить значения ключей или HTTP-заголовки авторизации.

```bash
export HARNESS_LIVE_CONFIG="$HOME/.harness/smoke-zakapi.toml"
umask 077
SMOKE_WORKDIR="$(mktemp -d "${TMPDIR:-/tmp}/sqwidix-live-cli.XXXXXX")"
(
  cd "$SMOKE_WORKDIR" || exit
  "$SQWIDIX_REPO/harness/.venv/bin/harness" run --mode careful \
    --config "$HARNESS_LIVE_CONFIG" --workdir "$SMOKE_WORKDIR" --json \
    'Верни SQWIDIX_LIVE_OK и заверши задачу. Не читай и не меняй файлы.'
)
cd "$SQWIDIX_REPO/harness"
.venv/bin/pytest -m live_eval -q --tb=short
```

У CLI подтвердить завершение задачи и ожидаемый результат, не только код возврата. Автоматизированный live UI smoke (после сборки, с рабочим Chromium sandbox и экспортированным выше `HARNESS_LIVE_CONFIG`):

```bash
cd "$SQWIDIX_REPO/harness-app"
HARNESS_CLI="$SQWIDIX_REPO/harness/.venv/bin/harness" \
  HARNESS_E2E_LIVE=1 xvfb-run -a pnpm run test:e2e:electron --grep '@live'
```

Для ручного прогона запустить **собранный** Electron под Xvfb:

```bash
cd "$SQWIDIX_REPO/harness-app"
umask 077
UI_SMOKE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sqwidix-live-ui.XXXXXX")"
mkdir "$UI_SMOKE_DIR/workspace" "$UI_SMOKE_DIR/config" "$UI_SMOKE_DIR/cache"
printf 'Выберите в Electron папку: %s\n' "$UI_SMOKE_DIR/workspace"
env -u HARNESS_DEV_URL \
  XDG_CONFIG_HOME="$UI_SMOKE_DIR/config" XDG_CACHE_HOME="$UI_SMOKE_DIR/cache" \
  HARNESS_CLI="$SQWIDIX_REPO/harness/.venv/bin/harness" \
  xvfb-run -a pnpm exec electron .
```

Выбрать указанный временный воркспейс, настроить живой провайдер и выполнить сценарий `V3-P3-02` из [PLAN.md](./PLAN.md#phase-3--живой-llm-smoke-на-httpsapizakapitechv1--evidence-v003) через нативный Playwright или доступ к закрытому виртуальному дисплею. Запуск окна сам по себе не закрывает гейт. Записать в `ACCEPTANCE-EVIDENCE.md` хост, идентификатор снимка, точные команды, итоги тестов и подтверждение live-ответа без секретов; при недоступном хосте или ключе явно указать незакрытый гейт.

### Chromium sandbox для live Electron на Ubuntu с AppArmor

На Ubuntu 23.10+ unprivileged userns ограничен AppArmor, а `chrome-sandbox` из npm-пакета не setuid. `--no-sandbox` для live-прогона с ключом **не использовать**. Рабочий способ без SUID — узкий профиль `userns` только для конкретного бинарника Electron:

```bash
sudo tee /etc/apparmor.d/sqwidix-electron-userns >/dev/null <<'EOF'
#include <tunables/global>
profile sqwidix-electron /home/ubuntu/sqwidix-v003.dpoBqc/repo/harness-app/node_modules/.pnpm/electron@45.0.0/node_modules/electron/dist/electron flags=(unconfined) {
  userns,
}
EOF
sudo apparmor_parser -r -W /etc/apparmor.d/sqwidix-electron-userns
mv .../node_modules/electron/dist/chrome-sandbox .../chrome-sandbox.disabled  # иначе Electron выберет негодный SUID-путь
```

Профиль лежит в `/etc/apparmor.d` и переживает перезагрузку/перезагрузку AppArmor; он привязан к абсолютному пути бинарника тестовой копии. Проверка: `xvfb-run -a node_modules/electron/dist/electron --version` возвращает версию без `Fatal` про sandbox. profiling привязан к абсолютному пути тестовой копии — при смене каталога профиль нужно пересоздать.

Маршрут `free/tencent/hy4-flash:free` отдавал HTTP 502 (сломанный апстрим), поэтому live-профиль использует `mango367/deepseek-v4.1-flash-1017`. Reasoning-маршруты (`hy4`) могут расходовать десятки тысяч токенов на ответ. Для live-контура задавайте `tokens` ≥ 60–90k и `deadline.minutes` ≥ 5, иначе штатный budget/deadline fuse корректно остановит цикл до шага правки и тест не увидит `permission.request`.
