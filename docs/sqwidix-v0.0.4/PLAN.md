# Sqwidix v0.0.4 — пошаговый план (`V4-P0` .. `V4-P5`)

Продолжение [v0.0.3](../sqwidix-v0.0.3/PLAN.md). Правило: **гейт доказывает поведение, а не наличие команды**. Если проверка может быть зелёной при заглушке — она переписана.

**Хост:** `amazon-kokoleka`, отдельная копия `ubuntu`. Полные прогоны — только там. Live-ключ и модель уже на сервере (`~/.harness/smoke-zakapi.toml`, `mango367/deepseek-v4.1-flash-1017`).

---

## Phase 0 — Правда документации, сканеров и guard'ов

**Цель:** убрать false-green до начала работ.

- **`V4-P0-01` — `check-docs` по активным каталогам.**
  - Файлы: `scripts/check-docs`, новый `tests/`-тест.
  - Действие: per-directory правила: для всех — ссылки/заборы; `SCOPE.md`/`DECISIONS.md` требовать только там, где они объявлены. Добавить `v0.0.3`, `v0.0.4`.
  - Проверка: битая ссылка/забор в v0.0.3 или v0.0.4 → exit 1; чистые → 0.
- **`V4-P0-02` — Статус-баннеры и дрейф v0.0.2.**
  - Файлы: `docs/sqwidix-v0.0.2/{FUNCTIONAL,PROTOCOL,README}.md`, переходные аудиты [CLI](../sqwidix-v0.0.3/CLI-READINESS.md) и [UI](../sqwidix-v0.0.3/UI-READINESS.md) в `docs/sqwidix-v0.0.3/`, `harness/README.md`.
  - Действие: пометить исторические снимки; исправить имена wheel и ссылку на отсутствующий lock; зафиксировать поправку про `--check` в v0.0.3 evidence.
  - Проверка: `check-docs` 0; ручной чек-лист `V4-BUG-05`.
- **`V4-P0-03` — CI-джоб docs/guards.**
  - Файлы: `.github/workflows/acceptance-v004.yml`.
  - Действие: `check-docs`, реальный secret-path check, отсутствие `server_mode.py`, неизменность `roles/manifest.json`.
- **`V4-P0-04` — Настоящий `gen_secret_paths --check`.**
  - Файлы: `scripts/gen_secret_paths.py`, `scripts/tests/` или `harness/tests/`.
  - Действие: рендер в память/временный файл, сравнение с текущими TS/Rust; `--check` **не пишет**; `0` только при совпадении; отдельный `--write`.
  - Проверка: правка одного символа в `secretPaths.generated.ts` → exit 1; Unicode-фикстуры NFKC.
- **`V4-P0-05` — Семантика «0 секретов».**
  - Файлы: `scripts/secret_scan.py` (новый), CI.
  - Действие: сканер с allowlist синтетических фикстур/истории и отчётом «действительных ключей 0»; `pnpm-lock` integrity — не ключ.
  - Проверка: отчёт детерминирован; добавленный реальный ключ → fail.

**Gate Phase 0:** `check-docs` проверяет ≥2 активных каталога; `gen_secret_paths --check` ловит дрейф; secret-scan детерминирован; все существующие Python/Vitest гейты не изменились.

---

## Phase 1 — `D10`: идентичность `sqwidix` без поломки

**Цель:** одно имя для пользователя; старые установки продолжают работать.

- **`V4-P1-01` — Полная карта идентичности + guard.**
  - Файлы: `scripts/rename_guard.py` (новый).
  - Инвентарь: 295 файлов `from harness`, 52 `import harness`, 115 файлов `HARNESS_*`, install-тесты (`test_installed_package.py:61-71`), surfaces (`PRODUCT=="harness"`), `Cargo.toml:2-9`, release-артефакты, UI-строки, `gen_secret_paths.py:8`, скрипты деплоя.
  - Действие: таблица «переименовать / оставить alias / заморозить»; guard падает на новых старых идентификаторах вне allowlist.
  - Проверка: guard 0 на текущем дереве; внесение `Harness Desktop` в новый файл → fail.
- **`V4-P1-02` — Python: `sqwidix` + alias `harness`.**
  - Файлы: `harness/pyproject.toml`, новый пакет/шим.
  - Действие: `name = "sqwidix"`, console `sqwidix` и `harness` на один `main`; шim через `sys.modules`/`__path__` (не простой re-export), `HARNESS_*` читается, `SQWIDIX_*` приоритетнее; deprecation-warning.
  - Проверка: `from harness.config import ...` работает; `sqwidix --help` = `harness --help`; wheel вне checkout; env-precedence тест.
- **`V4-P1-03` — Desktop: имена, UI-строки, миграция данных.**
  - Файлы: `package.json`, `tauri.conf.json`, `Cargo.toml`, `src/main/index.ts`, `src-tauri/src/lib.rs`, `LeftSidebar.tsx`, `ConversationPane.tsx`, `i18n.tsx`, `release-desktop.yml`.
  - Действие: productName/appId/identifier `Sqwidix`/`com.drakuru.sqwidix`; артефакты `Sqwidix-*`; **data migration/dual-read** старого `userData`/`app_data_dir` (shell.json, папки, профиль, сессии), проверка прав; UI-строки Harness → Sqwidix.
  - **Не делать:** не переименовывать `harness:rpc`/`harness:event`/`window.harnessDesktop` (`V4-BUG-07`).
  - Проверка: upgrade v0.0.3 → v0.0.4 сохраняет папки/профиль; IPC-тесты не изменены.
- **`V4-P1-04` — Тесты и пути.**
  - Файлы: импорты тестов, `scripts/`, `harness/README.md`, docs.
  - Действие: механическая замена, dual expectations для install-тестов, новые пути скриптов; alias-тесты.
  - Проверка: полный offline Python, Vitest, Electron E2E.

**Gate Phase 1:** `sqwidix` и `harness` работают; wheel `sqwidix` ставится; Electron собирается; данные v0.0.3 читаются; guard 0; IPC-каналы не изменены. **Tauri-сборка в этот гейт не входит** — toolchain появляется в P2.

---

## Phase 2 — Tauri: настоящий runtime и паритет

**Цель:** Tauri запускает и ведёт реальный цикл, как Electron.

- **`V4-P2-01` — Toolchain и WebKitGTK.**
  - Действие: `rustup`/`cargo`/`rustc` на EC2 (фиксированная версия), системные WebKitGTK-зависимости; CI переиспользует существующий job, но с пином.
  - Проверка: `cargo --version`; `cargo check`; `cargo test --test parity` исполняется.
- **`V4-P2-02` — Rust sidecar supervisor (возврат `V3-P4-02`).**
  - Файлы: новые `src-tauri/src/cycle/{process,normalizer,grants,registry}.rs`, `runner.rs`.
  - Действие: duplex JSONL-процесс, `cycle.start` как stream, `subscribeFollow`/backpressure, точечный `stream.stop`, control-команды, shutdown по `close`, redacted stderr только внутри main.
  - Проверка: Rust E2E `start→plan→approve→question→permission→edit→diff→rollback→export→diagnostics→close→resume`.
- **`V4-P2-03` — Host-op: явная матрица «CLI vs native».**
  - Файлы: `bridge.rs`, `store.rs`, `lib.rs`, `contract.rs`.
  - Действие: CLI-делегирование — diff/rollback/export/diagnostics/settings/roles/commands/mcp-test; native Rust — модель (профиль, picker, test), confirm/unlock, кэш preview. `model.*` **не** выдавать за CLI-вызов.
  - Проверка: каждая операция имеет кейс с argv/stdin/frames/exit или native-тест; `config_for` пишет `[model]` байт-в-байт как Electron.
- **`V4-P2-04` — Безопасность паритета.**
  - Действие: точный origin для webview (без loopback-префиксов), dev-URL только debug; redaction frames/errors из общего JSON; NFKC в Rust; native confirm на любую смену провайдера/модели/ключа; `with_handlers` вместо `LocalFolderBridge::new`; capabilities без лишнего.
  - Проверка: негативные тесты: loopback-страница не получает RPC; synthetic secret в frame вырезан; fullwidth `.ｅｎｖ` отклонён; `model.save` без consent → отказ.
- **`V4-P2-05` — Позитивный parity-корпус.**
  - Файлы: `tests/fixtures/bridge-cases.json`, `parity.rs`, `protocol-contract`-фикстуры.
  - Действие: успешные кейсы на каждый host-op (argv, stdin, frames, exit, config bytes); тест, падающий при достижимой заглушке.
  - Проверка: удаление заглушки → красный; возврат → зелёный.

**Gate Phase 2:** `cargo check` + `cargo test --test parity` с позитивными кейсами; Tauri E2E полного цикла; Electron E2E и Vitest без регрессий; stub-guard активен.

---

## Phase 3 — Пакеты, движок, первый запуск

**Цель:** чистая машина, установка, реальный цикл, понятный первый запуск.

- **`V4-P3-01` — Self-contained движок в артефакте.**
  - Файлы: packaging config, `tauri.conf.json` (`resources`), `package.json` (extraResources), новый freeze-скрипт.
  - Действие: собрать standalone Python-движок (PyInstaller/Nuitka/venv-артефакт — выбрать по размеру/лицензии) с `secret_paths.json`/`redaction-rules.json`; искать относительно приложения; PATH-фолбэк убрать; явная ошибка «движок не установлен».
  - Проверка: `dpkg -c`/`appimage-extract` содержит движок; на машине без Python/Node цикл работает.
- **`V4-P3-02` — Release pipeline: пины, имена, подписи.**
  - Файлы: `release-desktop.yml`.
  - Действие: actions по SHA, `--frozen-lockfile` без fallback, Tauri CLI как dev dependency (без `npx --yes`), `rust-toolchain.toml`, `--locked`, artifact names `Sqwidix-*`, SHA256SUMS + подпись + SBOM, `permissions: contents: read` где можно.
- **`V4-P3-03` — Sandbox по формату.**
  - Действие: `.deb` ставит AppArmor-профиль **или** root-owned хелпер вне user-writable путей; AppImage — userns + документированный wrapper; mock E2E запускать sandboxed; runtime-assert (renderer sandboxed, нет `--no-sandbox`/SUID в домашнем каталоге).
  - Проверка: clean-install E2E с assert sandbox; попытка `--no-sandbox` → fail.
- **`V4-P3-04` — Первый запуск и модель.**
  - Файлы: renderer onboarding, `ModelConnectionForm.tsx`, `StartCard.tsx`, `ConversationPane.tsx`.
  - Действие: стартовый чеклист (1 папка, 2 провайдер, 3 тест), режим «симуляция/реально» явно; paste/create key (файл `0600` создаётся приложением), Test/Save с человеческими ошибками; скрыть или пометить нерабочие SSH/sync/swarm-поверхности; никаких «Connect to sidecar» без инструкции.
  - Проверка: E2E, где ключ создаётся через UI, а не тестом; пользователь проходит путь без терминала.
- **`V4-P3-05` — Uninstall и данные.**
  - Действие: страница «где лежат данные», миграция старого пути, `dpkg -r`/AppImage removal не трогает проекты; опциональная очистка профиля/сессий.
  - Проверка: после удаления перечислены остатки; проект пользователя байт-в-байт цел.

**Gate Phase 3:** чистая Ubuntu без Python/Node: install → первый запуск → модель через UI → реальный цикл → export → uninstall → data policy; sandbox активен; артефакты подписаны.

---

## Phase 4 — Настоящий rewind

- **`V4-P4-01` — Хранилище версий.**
  - Файлы: `write_journal.py`, `snapshot.py`, `cycle.py`, `atomic_write.py`, **`loop.py`** (обязательно), sidecar call sites.
  - Действие: journal API принимает содержимое before/after (или `WriteHook`), блобы content-addressed; `atomic_write_bytes(..., workspace=cycle_dir, expect_missing=True)`, `O_NOFOLLOW`/dir-fd; квоты до записи; GC на старте/закрытии цикла с исключением активных; прерванные записи.
  - Проверка: symlink/traversal/ENOSPC/квота; прерванная запись восстанавливается.
- **`V4-P4-02` — CLI: цель, preview, CAS.**
  - Файлы: `cycle_cli.py`, `rollback.py`, `supervisor.ts`, `bridge.ts`.
  - Действие: preview с `targetWriteSeq` либо отклоняется до реализации; после — привязан к цели; кэш `folderId:cycle:target`; apply требует тот же target; native summary содержит cycle, target, пути.
- **`V4-P4-03` — UI: только доступные точки.**
  - Файлы: `reducer.ts`, `RewindTimeline.tsx`, новый artifact RPC `cycle.rewindPoints` (или расширение diff).
  - Действие: backend перечисляет blob-backed `write_seq`; убрать real-mode фильтр; выбор → preview → Apply; ошибки видны. Tauri-эквивалент не нужен — renderer общий.
  - Проверка: три записи → откат на вторую в Python, Electron и Tauri.

**Gate Phase 4:** `targetWriteSeq` работает; preview/apply связаны; UI показывает ровно восстановимые точки; квоты/GC проверены.

---

## Phase 5 — MCP, CI, live

- **`V4-P5-01` — HTTP MCP (после `V4-O1`).**
  - Если «да»: pinned-IP соединение, запрет redirect, повторная авторизация IP, bounded output, consent на headers, HTTP `call_tool`, негативные тесты (private IP, redirect, DNS rebind).
  - Если «нет»: отклонять HTTP в конфиге/инвентаре, писать «probe only», убрать двусмысленность UI.
- **`V4-P5-02` — CI v0.0.4.**
  - Python offline + self-install + wheel; typecheck/Vitest/build/Chromium; mock Electron; **Tauri cargo/E2E**; позитивный parity; `gen_secret_paths --check`; secret-scan; артефакты с хешами.
  - Запрет skip для установочных/Rust-тестов.
- **`V4-P5-03` — Nightly live.**
  - Фиксированная модель, `HARNESS_LIVE_CONFIG` из secrets, bounded retry, 502 → fail; evidence с временем/моделью.

**Gate Phase 5:** CI v0.0.4 зелёный; nightly имеет успешный и провальный (502) след; решение `V4-O1` записано.

---

## Открытые вопросы

- **`V4-O1` — решено 2026-12-02:** только stdio для исполнения MCP. HTTP — только явно обозначенная проверка подключения, не исполняемый сервер.
- **`V4-O2`:** alias `harness` сохраняется в v0.0.4; более позднее удаление не входит в этот релиз.
- **`V4-O3`:** Flatpak/`.rpm` не входят в обязательные пакеты v0.0.4.
- **`V4-O4` — решено 2026-12-02:** встроенный движок обязателен, жёсткого ограничения прироста размера нет. Фактический размер измеряется на артефактах.

## Зависимости

`P0 → P1 → P2 → P3 → P4 → P5`. P4 можно параллелить с P3 после P2. P3-01 (движок) не начинать до P1-01 (карта имён), иначе frozen-бинарь закрепит старое имя. P5-01 — только после `V4-O1`.
