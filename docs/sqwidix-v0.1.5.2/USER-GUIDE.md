# Sqwidix v0.1.5.2 — руководство пользователя (`USER-GUIDE.md`)

Целевая внутренняя версия: `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`).
Статус этого файла: постоянное руководство пользователя (evergreen); оно не фиксирует фазу релиза, run id гейта, OID тега или статус Draft. Приложенная к релизному тегу или черновику копия — **предрелизный снимок** на момент подготовки; актуальная проверка и доказательства — в `main`: [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md), [PLAN-QUEUE.md](../PLAN-QUEUE.md), [CHANGELOG.md](../../CHANGELOG.md), [WORK.md](./WORK.md).
База подготовки: фактический `main` `5d31c67d1f299c1684bb2cdc231a5b1197ee6cdd` (PR #89 — docs truth update r28 поверх `de467186` PR #87 release freeze; PR #83 `30912e9`; PR #81 `57711da`; все пять version-манифестов = `0.1.52`; `scripts/check-release` присутствует — dir-fd/O_NOFOLLOW, лимит 1 MiB, `re.MULTILINE`).

## Установка и запуск

### Ядро и CLI

Нужен Python ≥ 3.11; внешних зависимостей у ядра нет (`dependencies = []` в `harness/pyproject.toml`).

```bash
python3 -m venv .venv
.venv/bin/pip install ./harness                    # команды sqwidix и harness
.venv/bin/pip install ./harness ./harness-remote   # плюс sidecar, web, server, sync
```

Для разработки: `pip install -e './harness[dev]' -e ./harness-remote`.

### Конфиг и рабочая папка

- `sqwidix init` создаёт `harness.toml`, `.harness/project.json` и `.harness/sessions` (`0700`) в рабочей папке.
- Остальные команды ищут конфиг в порядке: `--config`, затем `--workdir`, затем `harness.toml` или `.harness/config.toml` от текущей папки вверх до корня git, затем глобальный конфиг. Если запускаете команду не из папки проекта, задайте `--workdir` или `--config` явно.
- `sqwidix doctor` показывает, какой конфиг выбран и почему, модель, ключи `0600`, JEV и SSH; итог — последней строкой.
- **A20:** бюджеты задаются только `[limits].seconds` и `[limits].steps`/`[limits].cycles`; `max_tokens` провайдеру не отправляется. Старые ключи `[model].max_output_tokens` и `[model].provider_max_output_tokens` (а также в `fallback`/`mini`/`architect`/`editor` и `[profiles.<name>]`, включая `null`/`off`/`0`) теперь дают `ConfigError` с указанием A20 — удалите их из `harness.toml` до запуска.

### Desktop (Electron-only, Linux x64/arm64)

Desktop — только Electron: Tauri/Rust Desktop удалён в `0.1.4.0.7`, лицензия `harness-app/` остаётся AGPL-3.0-or-later. Workflow `.github/workflows/release-desktop.yml` собирает подписанные Linux `.deb` для архитектур `x64` и `arm64`, SBOM `.spdx.json`, `SHA256SUMS` и `SHA256SUMS.sigstore.json`, а затем создаёт **Draft Release** (черновик, не публикуется автоматически) с 8 вложениями: 2 `.deb`, 2 `.spdx.json`, `SHA256SUMS` (4 строки), `SHA256SUMS.sigstore.json`, `ACCEPTANCE-EVIDENCE.md`, `USER-GUIDE.md`.

Имена файлов: `Sqwidix-Electron-<внутренняя версия>-linux-<x64|arm64>.deb` и `Sqwidix-Electron-<x64|arm64>-deb.spdx.json`; отображение тега `v0.1.5.N` ↔ внутренней версии `0.1.(50+N)` (для `v0.1.5.2` — `0.1.52`). Архитектура хоста: `uname -m` → `x86_64` = `x64`, `aarch64`/`arm64` = `arm64`.

Где искать релиз и происхождение:
- GitHub Releases: `https://github.com/drakezakuru/harness/releases` (опубликованный релиз появляется только после отдельного решения владельца; черновик виден владельцу/мейнтейнерам).
- GitHub Actions: `https://github.com/drakezakuru/harness/actions/workflows/release-desktop.yml` — запуск workflow, сборка и подпись; журнал запуска и артефакты подтверждают происхождение.
- Точный тег, запуск, статус Draft, число вложений и результаты независимой проверки фиксируются в `main` в [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md), [WORK.md](./WORK.md) и [PLAN-QUEUE.md](../PLAN-QUEUE.md), а не в этом руководстве.

Установка `.deb` (после скачивания нужных файлов из одного релиза/черновика):
```bash
uname -m   # x86_64 -> x64; aarch64/arm64 -> arm64
sudo apt install ./Sqwidix-Electron-0.1.52-linux-x64.deb
# для arm64: sudo apt install ./Sqwidix-Electron-0.1.52-linux-arm64.deb
```

Проверка контрольных сумм и подписи (в каталоге со скачанными `SHA256SUMS` и `SHA256SUMS.sigstore.json`):
```bash
sha256sum --check --strict SHA256SUMS
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity "https://github.com/drakezakuru/harness/.github/workflows/release-desktop.yml@refs/tags/v0.1.5.2" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  SHA256SUMS
```

Приложенная к тегу или черновику копия этого `USER-GUIDE.md` — **предрелизный снимок** на момент подготовки релиза: она не фиксирует текущую фазу жизненного цикла, статус тега, Draft, вложений или приёмки. Актуальная проверка и доказательства — в `main` по ссылкам выше.

> Примечание о документации: `README.md` и `harness-app/README.md` в текущем `main` `5d31c67` содержат устаревшие или неточные подсказки (Tauri v2/AppImage в `harness-app/README.md`; `amd64` и отсутствие упоминания Draft в корневом `README.md`). Расхождения перечислены в [WORK.md](./WORK.md) и [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md).

## Что нового в 0.1.5.2

### Экспериментальный NextGen: только offline/fixture (CLI/API-only)

Эти команды не входят в 9 core-команд, не запускают модель, провайдера или постоянный сервис и предназначены для явно заданных fixtures/доверенных офлайн-проверок.

- **`sqwidix nextgen`** (`--fixture-root <dir>`, `--config <fixture-или-manifest>`, для lifecycle-команд `--state-dir <dir>`):
  - `start` и `status` дополнительных флагов не принимают; `stop` — необязательный `--program-adapter local-deterministic-program`; `run-once` — `--cycles` (по умолчанию 1), `--resume` и необязательный `--program-adapter local-deterministic-program`. Все четыре — детерминированный fixture lifecycle; `start` возвращает `durable_started: true`, `persistent_service: false`, `executor: "not-started"` и не поднимает демон.
  - `investigate-once --seconds <seconds>` — read-only разбор sealed offline evidence manifest внутри fixture-root;
  - `conformance-once --workers <1|2> --seconds <seconds> [--verify <prior-report>]` — измерение serial/ordered-two-worker conformance на sealed offline bundle, без провайдеров;
  - `--root` в CLI отклоняется (`root:prebound_adapter_required`): для реального worktree нужен явный prebound adapter, а не CLI-аргумент.
- **`python -m sqwidix.nextgen_provider_cli`** — две группы команд:
  - **По существующей композиции:** `validate`, `run-offline`, `inspect-once`, `run-once`, `status`, `stop` принимают `--composition <file> --state-dir <dir> [--harness-config <file>]`; `integrate-once` принимает те же `--composition`/`--state-dir`/`--harness-config` плюс `--destination <repo> --branch <branch> [--apply]`. `--harness-config` по умолчанию указывает на owner-specific литерал `/home/ubuntu/.config/sqwidix/harness.toml` из кода — в изолированных и offline-проверках всегда передавайте собственный временный файл; документация не читает реальные секреты и не заявляет реальный `~`/HOME.
  - **Подготовка (не принимают `--composition`/`--harness-config`):** `prepare-once` и `prepare-live-once` используют собственные аргументы: `--source-repository <repo>` **или** `--fixture-root <dir>` (для `prepare-live-once` — только существующий `--source-repository`), `--branch`, `--program-id`, `--task-id`, `--target`, `--content`, опциональный `--target-edit-source-sha256`, явные `--base-url`, `--model`, `--key-file`, `--seconds` (по умолчанию 30), `--output-dir`, `--state-dir` (подготовкой не создаётся); `prepare-live-once` дополнительно требует `--upstream-base-sha`, `--upstream-base-tree`, `--proposal-ack-id`, `--proposal-ack-path` (будущий ACK остаётся отдельным и здесь не создаётся/не расходуется).
  - `validate` — проверка композиции без провайдер-вызовов и без создания candidate;
  - `run-offline` — только literal loopback fixtures;
  - `inspect-once` — read-only повторное открытие state/receipt (`--recovery`, `--as-of-unix-s ...`);
  - `status`/`stop` — без провайдер-вызовов;
  - `prepare-once` — сборка offline-loopback входного набора без чтения секретов/провайдеров (передаёт `--output-dir` и будущий `--state-dir`, который подготовкой не создаётся);
  - `prepare-live-once` — сборка live-предложения без провайдер-вызовов/секретов и без создания/расходования owner ACK;
  - `run-once` — граница live-запуска, требующая точный одноразовый owner ACK `--live-ack <file>` (проверяется до разрешения секретов); offline-композиция на `run-once` отклоняется;
  - `integrate-once --destination <repo> --branch <branch>` — без `--apply` строго read-only; `--live-ack`/`--resume` отклоняются;
  - `--pair-reviews` принимается только для `validate`/`run-offline`/`run-once`; `run-once --pair-reviews` отклоняется до чтения credentials/ACK (`provider:pair_live_requires_distinct_ack`).
  - **Живые провайдеры, model-quality и unattended production supervisor этим релиз-кандидатом не заявляются и не активируются.** Подробный контракт и историческая фаза — в [NEXTGEN-PROVIDER-COMPOSITION.md](../NEXTGEN-PROVIDER-COMPOSITION.md).
- **`python -m sqwidix.nextgen_curated_memory_cli`:** offline operator-команды `status`/`put`/`forget`/`recall` с обязательными `--root`/`--workspace`/`--user`/`--profile`; `put`/`forget` требуют явный mutation context (`--approval-ref`, `--mutation-id`, `--operator-ref`, `--projection-ref`, опциональный `--head-token`) и bounded stdin-доказательство для `put`; `recall` — read-only с `--fact-id`/`--as-of` и опциональным `--head-token`; ошибки/результаты санитизированы. Это не автоматическая память проекта, не provider/model tool и не новая core-команда; полные флаги и примеры — в [NEXTGEN-OPERATOR-MEMORY.md](../NEXTGEN-OPERATOR-MEMORY.md).
- **`nextgensqx/` (Phase 0 intake/registry):** offline stdlib-валидатор `python3 nextgensqx/tools/check_intake.py` (декларации требуют четыре trusted source-аргумента, либо `--self-test`), bounded observation-модуль `verification_port.py` и `python3 nextgensqx/post_phase4/check_intent.py --self-test`. Registry/claims остаются provisional; прохождение валидатора не означает принятия фаз, supervisor fixtures или production deployment.

### Экспорт сессии и приватность

- Новый opt-in: `sqwidix sessions export <session_id> --summary [--json] [-o FILE]`.
  - Работает только с локальными сессиями; в профиле `[server]` нужен `--offline`, иначе exit 4.
  - По умолчанию печатает ограниченную Markdown-сводку; `--json` — один JSON-объект (`sqwidix-session-summary.v1`); `-o` сохраняет выбранный формат.
  - При изменении источника во время чтения — exit 3 и явная пометка `staleness=changed_during_read` (вывод/файл всё равно формируется с этой пометкой).
  - Сводка — читаемый снимок записанных данных: не контекст модели, не разрешение, не live-статус и не доказательство завершения/приёмки. Allowlist-поля, redaction, удаление control-символов и маркеры усечения сохраняются.
  - Без `--summary` экспорт остаётся прежним полным Markdown (`--json` без `--summary` игнорируется).
- Явный `-o` пишется атомарно с принудительным `0600` через общий export guard: проверяются symlink/hardlink/owner/regular-файл, запрещаются secret/VCS-пути и перекрытие с каталогом/файлами источника.
- Markdown-экспорт сообщает число пропущенных повреждённых строк журнала (`Пропущено повреждённых строк: N`) и не печатает их содержимое.
- `sqwidix sessions --help` и `sessions export --help` отражают все подкоманды и фактическое поведение; неподдерживаемые серверные подкоманды сессий отклоняются до доступа к owner/credentials/source.

### Обновление конфигурации, детей и подтверждений (важно)

- **A20 (breaking):** удалите `max_output_tokens`/`provider_max_output_tokens` из `harness.toml` (основной маршрут, вложенные маршруты, профили), иначе конфиг не загрузится.
- **Rewind:** файловый откат (`edit_and_resend` с файлами) отказывается работать, если у целевого хода нет `write_seq`-мэппинга в истории rewind (ошибка до любых file/checkpoint/journal side effects); явный `write_seq=0`, известный mapping и conversation-only rewind сохранены. История rewind пишется durable (fsync каталога при создании файла), torn-tail границы обрабатываются безопасно.
- **Сохранённые approvals:** schema 2 хранит наблюдаемую policy lineage/generation и сохраняет concurrent saves; прежние записи schema 1 читаются только как legacy Generation 0 / unknown для аудита и **никогда не дают разрешения** — после миграции нужно новое явное `always` на конкретный ресурс. Смешанные schema-1 и schema-2 писатели не поддерживаются.
- **Дети:** рецепты и pending bindings schema 2 привязаны к доверенному owner; unowned legacy schema-1 рецепты и непустые legacy schema-1 очереди отклоняются fail-closed (`child_recipe_owner_unknown`/`child_snapshot_legacy_unsupported`), live duplicate task ids и незавершённые spawned recipes блокируются; strict `isolation="worktree"` без `isolation_note` отказывает fail-closed (`worktree_unavailable`); снимок рецепта read-only, неудачный spawn откатывается.
- **Сессии:** пути `chat --session`, `run --resume` и rewind ограничены настроенным каталогом сессий (symlink/выход за пределы отклоняются); чтение и append metadata-файлов (`dead_end_notes.jsonl`, `bookmarks.jsonl`) идут через no-follow; жёсткие ссылки в legacy-hardening пропускаются (depth 5), нечитаемые журналы/checkpoint/rewind-history завершаются fail-closed.
- **Доставка:** `DeliveryLedger.ack()` неизвестного `delivery_id` поднимает `ValueError` и не создаёт выдуманную запись.

### Модель и таймауты

- `[model].timeout = "off"` или `null` (внутренне `None`) больше не приводит к `TypeError` в `ResilientModel`: отключённое окно ретраев обрабатывается явно (`wait_end=None`), а повторы по-прежнему ограничены `max_retries`, circuit breaker, конечным оставшимся временем и deadline; конечный `timeout` работает как раньше.
- В sidecar btw-модель сохраняет отключённый таймаут (`None`); для конечных значений по-прежнему действует ограничение `min(12, timeout)`.
- Это исправление PR #83 (`30912e9`, влит 2026-12-30 12:49:07Z); регрессии покрывают локальные fake-модели, без вызовов провайдеров/сети; качество живых провайдеров не заявляется.

### Прочие исправления

- **CLI/TUI/web/server/MCP/ACP:** безопасные edit/cancel pending follow-up сообщений; bounded/redacted unknown-записи в формате шагов; `cron tick` выполняет startup recovery; проверка receipt/self-install стала fail-closed; ACP v1 help и корреляция permission request/tool-call lifecycle; server-assigned MCP HTTP session id сохраняется между запросами; skill reading пропускает bounded read отказы по каждому entry; SSE malformed shape ограничиваются, `Retry-After-Ms` обрабатывается как fallback; provider budget receipts публикуются под lock; PostgreSQL task/feed lock ordering; server honor stop при model refusal; `GET /api/status?view=observed` — additive observed-view с типизированными freshness/ошибками и fail-closed redaction (default `/api/status` не меняется), finished checkpoint fallback и supersession устаревшего handoff receipt.
- **Desktop:** `FullAccessModal` портируется в top-layer keyboard modal (Tab/Shift+Tab, focus restore, Escape, неизменный risk gate); возвращён focus ring поля Message; pending plans/questions/permission очищаются на terminal-переходах; Studio drafts сохраняются при retry; preset import trust сбрасывается при выборе нового архива, preset-модалка корректно ведёт focus/cancel lifecycle; queued/authored текст сохраняется через verified composer receipts (без обрезки при лимите); подтверждение выхода при несохранённом черновике; passive cycle outcome notice; non-owner timeout/cancel не записываются как owner rejection. Header Share transcript (PR #81, `57711da`, влит 2026-12-30 12:34:16Z): меню Share в шапке чата сохраняет открытый диалог копирования переписки после выбора «Сохранить переписку (.txt)», закрывается по Escape или клику вне меню с возвратом фокуса на кнопку Share, а при переключении треда состояние Share и снимок переписки сбрасываются.

## Ограничения и приёмка

- NextGen-контур остаётся экспериментальным: `sqwidix nextgen` — fixture-only без провайдеров и сервисов; `nextgen_provider_cli` — CLI/API-only с offline loopback fixtures и явным одноразовым owner ACK для `run-once`; `nextgen_curated_memory_cli` — offline operator CLI; `nextgensqx` — provisional Phase 0. Живые провайдеры, model-quality и unattended production supervisor не заявляются.
- PR #83 (timeout `off`/null) проверен локальными fake-моделями/регрессиями; реальные вызовы провайдеров и model-quality не заявляются.
- Актуальные проверки, известные ограничения и статус релиза/приёмки смотрите в `main`: [ACCEPTANCE-EVIDENCE.md](./ACCEPTANCE-EVIDENCE.md), [WORK.md](./WORK.md), [PLAN-QUEUE.md](../PLAN-QUEUE.md), [CHANGELOG.md](../../CHANGELOG.md). Приложенная к тегу/черновику копия этого руководства — предрелизный снимок и не фиксирует текущий статус тега, Draft, вложений или публикации; публикация выполняется только по отдельному решению владельца.
