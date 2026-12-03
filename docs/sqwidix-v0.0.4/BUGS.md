# Sqwidix v0.0.4 — подтверждённые рассинхроны, дыры и false-green гейты

Проверено чтением текущего дерева после `v0.0.3`. Приоритет: **P0** — релиз невозможен; **P1** — ложь/небезопасность/несовместимость; **P2** — гигиена и воспроизводимость. Историю `v0.0.3/BUG-01..31` не повторяем.

---

## P0

### `V4-BUG-01` — Tauri: любой `transport: "host"` — успешная заглушка
- **Где:** `harness-app/src-tauri/src/bridge.rs:447-456`.
- **Суть:** Rust возвращает `ok: true` и `frames: [{type: op}]`, ничего не выполняя. Для `model.*`, `workspace.settings`, `cycle.diff/rollback/export`, `diagnostics.bundle`, `roles.save`, `commands.*`, `mcp.testConnection` это «успех» без эффекта.
- **Регрессия:** тест, который падает, если путь заглушки достижим.

### `V4-BUG-02` — В Tauri нет runtime цикла: duplex sidecar и control-команды
- **Где:** `harness-app/src-tauri/src/runner.rs:168-172` (stdin закрывается сразу), `harness/src/harness/sidecar.py:1544-1553` (EOF = graceful shutdown), `bridge-contract.json` (`cycle.start` — stream ~1055; `cycle.steer/stop/status/follow/answer/permission/planApprove/limitsUpdate/findingsTriage` — sidecar без argv, ~1057-1169).
- **Суть:** `V3-P4-02` требовал «полноценный Rust sidecar-супервизор». План-черновик v0.0.4 заменил заглушку только host-RPC, но цикл в Tauri запустить нельзя: нет duplex-процесса, нет dispatcher для control, stdin закрывается сразу.
- **Как чинить:** V4-P2-02 — порт `sidecar-process.ts`/`normalizer.ts`/`grants.ts`/`registry.ts` на Rust (или persistent JSONL adapter), `cycle.start` stream, полный E2E start→steer→stop.

### `V4-BUG-03` — Rewind: backend отвергает, preview игнорирует, UI скрывает
- **Где:** `harness/src/harness/cycle_cli.py:217-218,257-260`; `harness-app/src/main/cycle/supervisor.ts:699-733`; `harness-app/src/renderer/cycle/components/RewindTimeline.tsx:29-31`; `reducer.ts:124`.
- **Суть:** тремя слоями: apply с `--target-write-seq` всегда `unsupported`; preview принимает цель и возвращает полный цикл (цель не учитывается, кэш ключуется `folderId:cycle`); real-mode UI фильтрует всё, кроме `before_cycle`, а `reducer` держит одну `last_checkpoint`. Пользователь не может восстановить состояние на запись N ни через UI, ни через CLI.
- **Как чинить:** V4-P4 — блобы каждой записи, реальная цель, preview привязан к цели, RPC доступных последовательностей, UI без фильтра.

### `V4-BUG-12` — Первая редакция плана занижала состояние упаковки
- **Где:** `.github/workflows/release-desktop.yml:79-95`; первая редакция `README.md`/`BUGS.md` v0.0.4.
- **Суть:** релизный workflow уже собирает AppImage и `.deb` по тегам. План не должен описывать упаковку как «greenfield»; задача — вложить движок, заморозить имена, добавить sandbox и подписи. Документы исправлены; запись оставлена, чтобы не повторять ошибку.
- **Как чинить:** V4-P3-02 — harden существующего pipeline, не переписывать с нуля.

### `V4-BUG-13` — `gen_secret_paths.py --check` не существует (false-green)
- **Где:** `scripts/gen_secret_paths.py:20-77`; гейты `v0.0.3 PLAN:34`, `SESSION-HANDOFF:73`.
- **Суть:** аргументы не парсятся, скрипт **всегда** перегенерирует TS/Rust и выходит `0`. Прогон «`--check` → 0» в v0.0.3 означал «файлы перезаписаны», а не «дрейфа нет». Модифицированные константы прошли бы гейт.
- **Как чинить:** V4-P0-04 — рендер в память/временный каталог и сравнение; `--check` не пишет; тест на дрейф и Unicode-нормализацию.

### `V4-BUG-15` — Parity-корпус только негативный; `cargo test --test parity` зелёный при заглушке
- **Где:** `harness-app/tests/fixtures/bridge-cases.json` (8 кейсов), `harness-app/src-tauri/tests/parity.rs:43-66`.
- **Суть:** Rust-тест утверждает, что **каждый** кейс должен упасть. Успешных host-op кейсов нет, поэтому `V4-BUG-01` не ловится, а Gate Phase 2 в первой редакции мог быть зелёным.
- **Как чинить:** V4-P2-05 — позитивные кейсы с mock CLI: argv, stdin, frames, exit, config bytes; gate требует успешные кейсы каждого host-op.

### `V4-BUG-20` — Пакет не содержит движок; clean-install невозможен
- **Где:** `harness-app/src-tauri/src/lib.rs:115-134` (поиск `harness` в resources/data/PATH), `harness-app/src-tauri/tauri.conf.json:23-31` (нет `resources`), `.github/workflows/release-desktop.yml:79-95`.
- **Суть:** релизный workflow уже собирает AppImage и `.deb`, но внутрь не попадает Python CLI/sidecar. На чистой машине окно открывается, реальный цикл — нет; ошибка «Connect to the sidecar» не объясняет, что установить.
- **Как чинить:** V4-P3-01 — frozen-движок в артефакте, поиск относительно приложения, явная ошибка при отсутствии; clean-user E2E без Python/venv.

---

## P1

### `V4-BUG-04` — `check-docs` проверяет только `v0.0.2` и требует его схему
- **Где:** `scripts/check-docs:10,47-57`.
- **Суть:** активные `v0.0.3`/`v0.0.4` не проверяются; наивная параметризация упадёт, потому что у v0.0.3 нет `SCOPE.md`/`DECISIONS.md`. Гейт `check-docs → 0` ничего не говорил об актуальных документах.
- **Как чинить:** V4-P0-01 — per-directory правила (ссылки/заборы для всех; схема — только где объявлена).

### `V4-BUG-05` — Исторические документы выглядят актуальными; README врёт про lock/wheel
- **Где:** `docs/sqwidix-v0.0.2/{README,FUNCTIONAL,PROTOCOL}.md`; переходные аудиты [CLI](../sqwidix-v0.0.3/CLI-READINESS.md) и [UI](../sqwidix-v0.0.3/UI-READINESS.md); разделы `harness/README.md` про offline env и wheel.
- **Суть:** FUNCTIONAL описывает более широкий MCP/trust; readiness — снимки до фиксов; README ссылается на отсутствующий `backend/uv.lock` и wheel `0.0.166` при фактических `swarmdeck 0.0.532`.
- **Как чинить:** V4-P0-02 — баннеры «снимок», минимальные правки активных README.

### `V4-BUG-06` — Идентичность раздвоена; нет миграции данных
- **Где:** `harness/pyproject.toml:2,17`; `harness-app/package.json:2-3`; `harness-app/src-tauri/tauri.conf.json:3,5`; `harness-app/src-tauri/Cargo.toml:2-9`; `release-desktop.yml:92-102`; UI: `LeftSidebar.tsx:64`, `ConversationPane.tsx:28`, `i18n.tsx:35`.
- **Суть:** `harness`/`sqwidix`/`Harness Desktop` одновременно в дистрибутиве, CLI, окне, пакетах, артефактах и видимых строках. Смена appId/identifier переместит `userData`/`app_data_dir`, где лежат `shell.json`, папки, профиль модели и сессии; миграции нет.
- **Масштаб:** 295 файлов `from harness`, 52 `import harness`, 115 файлов с `HARNESS_*`, install-тесты требуют имя `harness`, `surfaces` проверяет `PRODUCT == "harness"`, скрипты и release завязаны на пути/имена.
- **Как чинить:** V4-P1 — полная карта, alias через `sys.modules`/`__path__`, миграция/dual-read данных, заморозка IPC-каналов, обновление артефактов и UI-строк.

### `V4-BUG-07` — IPC-каналы и `window.harnessDesktop` нельзя переименовывать
- **Где:** `harness-app/tests/ipc-contract.test.ts:15`, `src-tauri/tests/parity.rs:73-75`, `src-tauri/src/ipc.rs:8-9`.
- **Суть:** `harness:rpc`/`harness:event` закреплены тестами и Rust-паритетом. Переименование в `sqwidix:*` не даёт продукту ничего, но ломает инвариант.
- **Как чинить:** `V4-D2` — каналы и `window.harnessDesktop` остаются; меняются только дистрибутив/продукт/пакеты.

### `V4-BUG-08` — HTTP MCP: probe-only, а UI/код могут читаться как «подключено»
- **Где:** `mcp.py:146-153,177-192`; `sidecar.py:138` (только stdio); `desktop_workspace.py:496-526` (pinned initialize).
- **Суть:** `connected` означает «endpoint ответил на initialize», но HTTP `call_tool` нет; sidecar отбрасывает HTTP-серверы. Если выбрано «не поддерживать», код всё равно инвентаризует/тестирует HTTP.
- **Как чинить:** V4-P5-01 — решение `V4-O1`; при реализации — pinned-соединение, запрет redirect, consent на headers; при отказе — отклонять HTTP в конфиге/инвентаре и писать «probe only».

### `V4-BUG-09` — Live-тесты зависят от бесплатного маршрута
- **Где:** `harness/tests/test_roles_eval_benchmark.py:87,104,123-140`.
- **Суть:** `timeout=90`, бюджет 120k, один retry; 502 → `model_error`. Это корректно, но воспроизводимость зависит от провайдера; `free/tencent` был сломан, `hy4` иногда отдаёт прозу.
- **Как чинить:** V4-P5-03 — nightly с фиксированной моделью, явный fail при 502.

### `V4-BUG-10` — Установочные/Rust тесты требуют ручной подготовки и пропускаются
- **Где:** `test_installed_package.py:60`; `test_rust_profile_supervisor.py:279-280`.
- **Суть:** на чистом хосте skip; offline-зелёный не доказывает wheel/Rust. На EC2 их готовили вручную.
- **Как чинить:** V4-P5-02 — CI собирает wheel/venv и supervisor; gate запрещает skip этих тестов.

### `V4-BUG-11` — Семантика «0 секретов» не определена
- **Где:** `harness/tests/` (исторические фикстуры), `docs/full-review-.../harness-base/`, `pnpm-lock.yaml` (base64 integrity).
- **Суть:** буквальный `sk-` даёт десятки совпадений в синтетике/истории; единственное новое относительно `HEAD` — base64 в lock. Без allowlist «0» нельзя проверить воспроизводимо.
- **Как чинить:** V4-P0-05 — сканер с allowlist синтетических фикстур и отчётом «действительных ключей 0».

### `V4-BUG-14` — Tauri-bridge доступен с loopback-страниц
- **Где:** `harness-app/src-tauri/src/lib.rs:60-76,187-188,36-41`; контраст `main/index.ts:63-76`.
- **Суть:** `is_allowed_tauri_url` принимает `http://localhost:*`/`http://127.0.0.1:*` по префиксу; тот же предикат гейтит навигацию и sender, а `INIT_BRIDGE_SCRIPT` внедряет `window.harnessDesktop`. Любой локальный сервер (включая 12040) может открыть страницу и получить RPC.
- **Как чинить:** V4-P2-04 — точное сравнение origin, dev-URL только в debug, запрет навигации, негативный тест.

### `V4-BUG-16` — Rust не редактирует кадры и расходится по NFKC
- **Где:** `runner.rs:244-262,303-318` (frames без redact); `contract.rs:147-179` (только lowercase/trim); `secret_paths.py:35-53` (NFKC+casefold).
- **Суть:** Electron редактирует frames; Rust — нет. Fullwidth `.ｅｎｖ` блокируется Python/TS, но не Rust — рассинхрон N1/N2.
- **Как чинить:** V4-P2-04 — общий redaction JSON → Rust, NFKC + parity-фикстуры.

### `V4-BUG-17` — Смена провайдера без consent; Tauri не хранит профиль и не имеет native handlers
- **Где:** `main/bridge.ts:245-289` (consent только `model.test`/keyFile), `shared/bridge-contract.json:1301-1317` (нет `confirmation`), `store.ts:20-24`; Tauri `store.rs:28-69` (нет профиля), `lib.rs:164` (`LocalFolderBridge::new` → `confirm/unlock=None`), `bridge.rs:620-624`.
- **Суть:** при профиле без ключа renderer может сохранить новый HTTPS `baseUrl` без вопроса и отправить туда промпты; в Tauri native confirm отсутствует, поэтому rollback/export/diagnostics и model.pickKey нерабочие.
- **Как чинить:** V4-P2-03/04 — native consent на любую смену провайдера/модели/ключа, `confirmation: native` в контракте, профиль и picker в Rust, `with_handlers`.

### `V4-BUG-18` — Preview отката не привязан к `target_write_seq`
- **Где:** `cycle_cli.py:257-260`; `supervisor.ts:699-733`; `bridge.ts:705-713`.
- **Суть:** preview принимает цель и игнорирует; кэш по `folderId:cycle`; native summary не содержит цель. После P4 устаревший preview цели A может разрешить apply цели B при совпавших хешах.
- **Как чинить:** V4-P4-02 — отклонять цель до реализации, ключ кэша с целью, сверка preview/apply, цель в подтверждении.

### `V4-BUG-19` — Блобы/GC/безопасность записи не обеспечены
- **Где:** `snapshot.py:24-27,286-319` (`prune_snapshots` без вызовов); `write_journal.py:27-38,150-156` (только хеши); `loop.py:1031-1061` (запись без bytes); `WriteHook` строит `workspace / rel` без валидации.
- **Суть:** хранилище версий не ограничено и не чистится; при расширении на блобы легко получить symlink/traversal и переполнение.
- **Как чинить:** V4-P4-01 — content-addressed store с `O_NOFOLLOW`/dir-fd, CAS, жёсткие квоты до записи, GC с исключением активных, валидация путей, тесты ENOSPC/symlink.

### `V4-BUG-21` — Release pipeline: unpinned npx, lock-fallback, имена, нет подписей
- **Где:** `release-desktop.yml:74,82,92-102`; `acceptance-v002.yml:12,29,50`.
- **Суть:** `pnpm install --frozen-lockfile || pnpm install`, `npx --yes @tauri-apps/cli@2`, actions по mutable-тегам, артефакты `Harness-Desktop-*`, нет SHA256SUMS/подписи/SBOM.
- **Как чинить:** V4-P5-02 — SHA-пиннинг actions, Tauri CLI как dev dependency, `--locked`, `permissions: read`, подписи и SBOM.

### `V4-BUG-22` — Первый запуск и настройка модели непригодны для клиента
- **Где:** `renderer/cycle/store.tsx:31-45,162-165`; `ConversationPane.tsx:202`; `StartCard.tsx:159`; `ModelConnectionForm.tsx:58-93`; `main/store.ts:20-24`.
- **Суть:** старт в симуляции, «Offline · local simulation», мёртвые SSH/sync/swarm-поверхности; модель — вручную создать `0600`-файл с точным `HARNESS_API_KEY=`, выбрать в диалоге; default — localhost. Нет онбординга, создания ключа, объяснения ошибки.
- **Как чинить:** V4-P3-04 — чеклист первого запуска, paste/create key, Test/Save с ошибками, скрыть/пометить нерабочие поверхности; E2E «человек, не тест».

### `V4-BUG-23` — Uninstall не описывает остатки данных
- **Где:** `index.ts:11-13` (Electron userData), `src-tauri/lib.rs:90-96` (app_data_dir по identifier); `release`/docs.
- **Суть:** удаление пакета не удаляет `shell.json`, папки, профиль, сессии; при rename путь меняется без миграции. Нет политики «что остаётся».
- **Как чинить:** V4-P3-05 — dual-read/миграция, страница «данные и удаление», проверка после `dpkg -r`/AppImage removal, проект никогда не трогается.

### `V4-BUG-24` — Тулчейн: CI есть, локально/EC2 нет
- **Где:** `acceptance-v002.yml:46-53` (`dtolnay/rust-toolchain@stable`), хост EC2.
- **Суть:** паритет формально в CI, но приёмочные прогоны на EC2 его не выполняли; `cargo`/`rustup` отсутствуют. Нельзя объявлять Tauri готовым.
- **Как чинить:** V4-P2-01 — toolchain на EC2 + `cargo check` + `cargo test --test parity` в локальном гейте.

### `V4-BUG-25` — Sandbox установленного артефакта недоказуем
- **Где:** `release-desktop.yml:82-102` (AppImage/`.deb`), `e2e-electron/...:145` (`chromiumSandbox: !mockLoopback`), `verify-build.mjs:49-52` (только grep `sandbox:!0`), отсутствие Electron builder-конфига.
- **Суть:** AppImage монтируется nosuid — root SUID `chrome-sandbox` не сработает; `.deb` может ставить профиль, но это не проверяется. Mock-E2E запускается без sandbox; «sandbox active» в гейте не имеет runtime-assert.
- **Как чинить:** V4-P3-03 — `.deb` ставит AppArmor-профиль или root-owned хелпер вне user-writable; AppImage — userns + wrapper; E2E проверяет sandbox в рантайме и падает на `--no-sandbox`/SUID в домашнем каталоге.

---

## Сводка

| ID | Приоритет | Закрывается |
|---|---|---|
| V4-BUG-01 | P0 | P2-05 (positive parity + stub guard) |
| V4-BUG-02 | P0 | P2-02 (Rust supervisor) |
| V4-BUG-03 | P0 | P4-02/03 |
| V4-BUG-13 | P0 | P0-04 |
| V4-BUG-15 | P0 | P2-05 |
| V4-BUG-20 | P0 | P3-01 |
| V4-BUG-04/05/06/07/08/09/10/11 | P1 | P0/P1/P3/P5 |
| V4-BUG-14/16/17/18/19/21/22/23/24/25 | P1 | P2/P3/P4/P5 |
