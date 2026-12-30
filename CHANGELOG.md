# Changelog Sqwidix

## v0.1.5.2

Внутренняя версия `0.1.52` (тег `v0.1.5.2` ↔ `0.1.52`; база — фактический `main` `30912e9`, 93 коммита / 248 файлов, 102734 вставки / 1769 удалений после `v0.1.5.1`, включая PR #83 `30912e9`, влит 2026-12-30 12:49:07Z, и PR #81 `57711da`, влит 2026-12-30 12:34:16Z). Статус: release candidate, `in_progress` до финального гейта, тега и проверки Draft; публикация не выполнялась.

- **NextGen — экспериментальный offline/fixture-контур (только CLI/API):**
  - `sqwidix nextgen` (`start`/`status`/`stop`/`run-once`/`investigate-once`/`conformance-once`) на явных `--fixture-root`, `--config` и `--state-dir` (для lifecycle-команд): только детерминированные fixture-сценарии, без вызовов провайдеров, без постоянного сервиса или демона; `--root` в CLI отклоняется (нужен prebound adapter).
  - `python -m sqwidix.nextgen_provider_cli`: `prepare-once`, `validate`, `run-offline`, `inspect-once`, `stop`, `status`, `prepare-live-once`, `integrate-once`. Offline-режим ограничен literal loopback fixtures; `run-once` — явная одноразовая граница owner ACK (`--live-ack` проверяется до разрешения секретов), offline-композиция на `run-once` отклоняется; `--pair-reviews` разрешён только для `validate`/`run-offline`/`run-once`, а `run-once --pair-reviews` отклоняется до чтения credentials/ACK (`provider:pair_live_requires_distinct_ack`); `integrate-once` без `--apply` строго read-only и отклоняет `--live-ack`/`--resume`.
  - `python -m sqwidix.nextgen_curated_memory_cli`: offline operator-команды `status`/`put`/`forget`/`recall` с обязательными `--root`/`--workspace`/`--user`/`--profile`, bounded stdin-доказательством, опциональным expiry для `put`, read-only `recall --as-of`, replay/head CAS, tombstones и санитизированным выводом.
  - Новый `nextgensqx/` (Phase 0 intake/registry): JSON-схемы, примеры, `nextgensqx/tools/check_intake.py` (требует четыре trusted source-аргумента либо `--self-test`), bounded observation-модуль `nextgensqx/tools/verification_port.py`, `nextgensqx/post_phase4/check_intent.py --self-test`. Registry и claims остаются provisional; принятый autonomous supervisor, production deployment или прохождение fixtures не заявляются.
- **A20 — breaking-ужесточение конфигурации:** ключи `max_output_tokens` и `provider_max_output_tokens` теперь отклоняются `ConfigError` с указанием A20 в `[model]`, вложенных маршрутах (`fallback`/`mini`/`architect`/`editor`) и `[profiles.<name>]` (включая значения `null`/`off`/`0`). Старые `harness.toml` с этими ключами не загрузятся: удалите ключи и задавайте бюджет только через `[limits].seconds` и `[limits].steps`.
- **Модель и таймауты (PR #83, `30912e9`, влит 2026-12-30 12:49:07Z):** `[model].timeout = "off"`/`null` (внутренне `None`) больше не падает с `TypeError` при расчёте окна ретраев: `ResilientModel` обрабатывает отключённое окно явно (`wait_end=None`), сохраняя ограничения по `max_retries`, circuit breaker, конечному оставшемуся времени и deadline; sidecar сохраняет отключённый btw-таймаут (`None`), а для конечных значений по-прежнему применяет `min(12, timeout)`. Добавлены регрессионные тесты `harness/tests/test_timeout_disabled_and_sidecar.py` на локальных fake-моделях (без вызовов провайдеров и сети); качество живых провайдеров не заявляется.
- **Сессии, приватность и экспорт:**
  - Новый opt-in `sqwidix sessions export <session_id> --summary [--json] [-o FILE]`: ограниченная читаемая сводка записи (`sqwidix-session-summary.v1`) только по локальным сессиям (в профиле `[server]` нужен `--offline`, иначе exit 4); allowlist-поля, redaction/удаление control-символов, маркеры усечения; при изменении источника во время чтения — exit 3 и пометка `staleness=changed_during_read`; сводка не является контекстом модели, разрешением или доказательством приёмки. Без `--summary` экспорт остаётся полным Markdown (`--json` игнорируется).
  - Общий `session_export_guard.py`: строгий `SESSION_ID.fullmatch` и secret/VCS-политика, no-follow чтение с проверкой private owner/mode, отказ на symlink/FIFO/non-regular без блокировки, атомарная запись явного `-o` с принудительным `0600`, no-follow проверками parent/target, hardlink/symlink/owner-проверками, отказом secret/VCS-путей и перекрытия с источником.
  - Экспорт Markdown сообщает число пропущенных повреждённых строк журнала (`Пропущено повреждённых строк: N`) без эха содержимого; разделение torn-tail записей журнала перед следующей полной строкой; fail-closed чтение журнала/checkpoint/rewind-history; containment путей `chat --session`, `run --resume` и rewind в настроенном каталоге сессий; metadata no-follow для `dead_end_notes.jsonl`/`bookmarks.jsonl`.
  - Durability/rewind: durable append истории rewind с fsync каталога при создании файла; отказ file-including rollback при отсутствии `write_seq`-мэппинга у целевого хода (до любых file/checkpoint/journal side effects); torn checkpoint tail boundary; hardlink skip и глубина hardening 5 для legacy-деревьев. PR #80 (`3ced760`, влит в `main` 2026-12-30 11:42:19Z) добавил safe dirfd-чтение журналов/истории, отказ rewind по мэппингу и hardlink skip; ранее влитые #76–#79 дали containment, fail-closed чтения, append-fsync и durable rewind.
- **Дети, approvals, доставка и устойчивость ядра:** сериализация известных workspace-writer и откат неудачного spawn; owner-bound schema-2 рецепты/pending bindings с fail-closed отказом для unowned legacy schema-1 рецептов и непустых legacy schema-1 очередей, запрет live duplicate task ids, fail-closed strict worktree isolation (`worktree_unavailable` без `isolation_note`), read-only snapshot рецепта; saved approvals schema 2 с наблюдаемой policy lineage/generation и сохранением concurrent saves, legacy schema 1 — только аудит (Generation 0) и не даёт разрешений; `DeliveryLedger.ack()` неизвестного id поднимает `ValueError` вместо выдуманной записи; hardening возобновляемых сессий после захвата handoff claim; fail-closed проверки receipt/self-install и observed status; ACP v1 help и корреляция permission request/tool-call lifecycle; сохранение server-assigned MCP HTTP session id; bounded отказ чтения по каждому skill entry; SSE shape failures и `Retry-After-Ms` hint; сериализованная публикация provider budget receipts под lock; PostgreSQL task/feed lock ordering и honor stop при model refusal во server runner.
- **CLI/TUI/web/Desktop:** `sessions` help отражает все подкоманды и честный `export --summary`; неподдерживаемые серверные подкоманды сессий отклоняются до owner/credential/source доступа; безопасные edit/cancel pending follow-up сообщений; bounded/redacted unknown-записи в TUI-форматтере; cron startup recovery на `cron tick`; `GET /api/status?view=observed` как additive observed-view с типизированными freshness/ошибками и fail-closed redaction, finished checkpoint fallback и supersession устаревшего handoff receipt. Desktop (Electron-only, AGPL-3.0-or-later не изменена): `FullAccessModal` как top-layer keyboard modal с Tab/Shift+Tab/focus-restore/Escape и неизменным risk gate, возвращённый focus ring поля Message, очистка pending plans/questions/permission на terminal-переходах, сохранение Studio drafts при retry, сброс preset import trust при новом выборе архива, focus/cancel-lifecycle preset-модалки, сохранение queued/authored текста через verified composer receipts, подтверждение выхода при несохранённом черновике, passive cycle outcome notice и truthful non-owner permission attribution. Header Share transcript (PR #81, `57711da`, влит 2026-12-30 12:34:16Z; 3 файла: `ConversationPane.tsx`, `transcriptExport.tsx`, новый `harness-app/tests/ui/header-share-transcript.test.tsx`): меню Share в шапке чата больше не теряет открытый диалог копирования переписки при выборе «Сохранить переписку (.txt)» (компонент остаётся смонтированным, пока открыт Share), закрывается по Escape или клику вне меню с возвратом фокуса на кнопку Share, а при переключении треда состояние Share и снимок переписки сбрасываются.
- **Честные ограничения и обновление:** NextGen-команды остаются экспериментальными (offline/fixture-only; `sqwidix nextgen` — детерминированные fixtures, не модель и не unattended production supervisor; `nextgen_provider_cli` — CLI/API-only, offline loopback fixtures и явный one-time owner ACK для `run-once`; живые провайдеры не заявляются и не активируются этим релиз-кандидатом; `nextgen_curated_memory_cli` — не автоматическая память проекта и не новая core-команда; `nextgensqx` — Phase 0 provisional). Старые child/approval stores с schema 1 требуют миграции/нового явного действия: unowned legacy child recipes и непустые legacy pending queues отклоняются fail-closed, legacy saved approvals не дают разрешений. Обновите `harness.toml` (удалите token caps), проверьте `sessions export --summary` только на локальных сессиях или с `--offline`. Финальный гейт/CI, аннотированный тег и Draft Release ещё не подтверждены; публикация не выполнялась.

## v0.1.5.1

Внутренняя версия `0.1.51`.

- **W1 — Реальное подключение хелперов `v0.1.5.0` в runtime и CLI:** добавлен `harness.runtime_context.RuntimeContext` (чистый stdlib, `PRODUCT_MODULES`). `loop.py` получил тонкие вызовы для `todo_merge`, `secret_bridge` (события/исключения/summary), `failure_intake` и metadata-only `trace_capture` (`0600`); `ChildManager` — `_get_runtime()`, `_refresh_swarm_view()` (`view.json` `0600`) и каскадный `cancel_spawn_tree`; `cli_extras.py` — `--work-profile` и `--standalone`.
- **W2 — Интеграция Desktop UX:** `Composer.tsx` (переключатель `Flash`/`Cardinal`/`Persistent`/`Crash Test` + настраиваемый шорткат `Enter` vs `Mod+Enter`), `ComposerModelPopover.tsx` (Favorites/Recent/Catalog + reasoning effort), `CodeReviewPanel.tsx` (срез/линзы + «Fix selected» в 1 клик), `CycleRightPane.tsx` (`attentionNotify` click-to-focus + переключатель ревью), `CycleFeed.tsx` (`Rewind` шага с подтверждением), `LeftSidebar.tsx` (`Unread` с bulk `Mark all read`, сворачиваемые `Projects`/`Pinned`, `+`).
- **W3 — Полная миграция legacy `.ss-*` → `.sx-*`:** все оставшиеся `.ss-*` селекторы в `settings.css`, `settings-mode.css`, `tokens.css`, `cycle.css`, 20 TSX-файлах и `e2e/studio-layout.spec.ts` переведены на `.sx-*` (7 коллизий вынесены в `.sx-s-*`, **0** `.ss-*` осталось). `studio-layout.spec.ts --workers=1` **18/18**, `mockups-visual.spec.ts --workers=1` **21/21**.
- **W4 — Ядро роя `v0.1.5.1`:** `mission_contract.py` (`mission.md`/`validation-contract.md` `0600` + `FailingTestFirstContract`), `wave_scheduler.py` (DAG wave scheduler + thread-safe `DagLockRegistry`), `peer_mailbox.py` (`0600` изоляция), `arena_race.py` (CoW worktree fork + 2-candidate Arena A20), `stacked_diffs.py` (inline diff comments → `midflight_steer`).
- **W5 — Память, диагностика, провайдеры и MCP:** `tiered_memory.py` (pinned read-only vs mutable + superseding fact chains + Knowledge Note), `session_transfer.py` (`/handoff`), `architect_editor.py` (`ArchitectPlan` + read-only `Librarian`), `lsp_adapter.py` (LSP diagnostics + stdlib repo map fallback), `key_rotation.py` (opaque IDs + cooldown, без логирования ключей), `mcp_elicitation.py` (Form/URL через `confirm.request` + stateless `resources/subscribe`), `otel_waterfall.py` (metadata-only `0600`).
- **W6 — Автономное UI-тестирование и удалённые сценарии:** `ui_selftest.py` (`--workers=1` + screenshot-diff), `host_takeover.py` (VPS snapshot, fail-closed SSH `Takeover` `ctrl+t`, одноразовые TTL `pair`-ссылки с отзывом), `adversary_idle.py` (Adversary Mode + Idle queue), `telegram_steering.py` (strict opt-in, allowlist, `0600`, запрет обхода `PermissionCard`).

## v0.1.5.0

Внутренняя версия `0.1.50`.

- **W1 — Чистка allowlist, `secret_manager`, `swarm_monitor` и роевые хелперы:** удалены `harness.sqlite_store`, `harness.tool_registry`, `harness.role_router` (+ прямые тесты); подключены `secret_manager` (`secret_bridge.py`) и `swarm_monitor` (`swarm_runtime.py`: `write_view_atomic` `0600` + `O_NOFOLLOW` + `fsync`, разделение `hung` ≠ `timeout`). Добавлены тонкие stdlib-хелперы через `swarm_helpers.py` (`todo_merge`, `promise_guard`, `temporal` A20, `spawn_idempotency`, `proc_reaper`, `delivery_ledger` `0600`, `unchanged_skip`, `trace_capture` `0600`, `failure_intake`, `bugfix_spec`, `scoped_steering`, `hook_trust`). `loop.py` не увеличен (`4 447` строк).
- **W2 — Remote mode, профили, Reviewer и worktree-ворота:** усилен и подключён `harness_remote.remote_mode` (`SecretScope`, outbound domain allowlist с блокировкой `169.254.169.254` / `metadata.google.internal`, фильтр proxy/TLS переменных из `.env`, ограниченный `timeout_s`, fail-closed через `remote_host.py`). Добавлены `work_profiles.py` (`Flash`/`Cardinal`/`Persistent`/`Crash Test`), `delta_review.py` (теги `bug`/`security`/`architecture`/`fyi`, taxonomy `behavioral`/`environment`/`reward-hacking`), `zone_merge.py` (`blocked_secret`, `protected_confirmed`, двусторонний fail-closed `owned_paths`), `plan_gate.py`, `midflight_steer.py`, `worktree_gate.py`, `trajectory_inspector.py`, `edit_memory.py` (≥ 2 чатов), `plugin_fallback.py` (`--standalone`) и `manifest_lock.py`.
- **W3 — `ui_cards`, `CycleFeed`, `SwarmMonitorCard` и UX Desktop:** подключён `harness.ui_cards` (`ui_cards_bridge.py`, `uiCardSchema.ts`, `UiCardBlock.tsx` строго через `sanitizeCardHtml`; все **7/7** запланированных записей allowlist закрыты). В `CycleFeed`: свёрнутый по умолчанию прогресс завершённых шагов; в `CycleRightPane`: full-width toggle и `SwarmMonitorCard` (воркеры, замечания Reviewer, Overview A20, `Follow agent` с автопаузой при прокрутке); в `LeftSidebar`: `Running`/`Pinned`/`Recent`; добавлены `workProfiles.ts`, `attentionNotify.ts` и `fileLinks.ts`.
- **W4 — Визуальный и адаптивный аудит:** `studio-layout.spec.ts --workers=1` (**18/18 passed** на `320×568`–`1280×800`, EN/RU, 18px).
- **W5 — Документация и CI:** `scripts/check-docs` расширен на авто-обнаружение `docs/sqwidix-v0.1.4.6+` и pre-tag проверку `--release-docs vX.Y.Z` (`ACCEPTANCE-EVIDENCE.md` + `USER-GUIDE.md`); актуализированы статусы `0.1.4.6`–`0.1.4.8` в `docs/PLAN-QUEUE.md`.

## v0.1.4.9

Внутренняя версия `0.1.20`.

- **Производительность и модульность Desktop (W1, `W049-01..04`):** `CycleFeed` переведён на `React.memo`/`useMemo`, стабильные ключи и окно последних 20 шагов с раскрытием ранних (`+N`). `StudioDiffViewer` мемоизирован (`PatchBody`) с сохранением 120-строчного окна `usePageWindow` и кнопкой «Показать всё / Свернуть к странице». Монолит `Composer.tsx` разбит на `ComposerMenus.tsx`, `ComposerModelPopover.tsx` и `ComposerChips.tsx` без смены поведения и CSS-классов. Закрыты устаревшие `TODO(merge)` в `settings/ui/controls.tsx` и `settings/ui/sx-tokens.css`; `workspace.tsx` сохранён (активно используется в `screens/index.tsx`).
- **Надёжность ядра и восстановление (W2, `W049-05..08`):** добавлены ограниченный экспоненциальный backoff (`reconnectBackoffMs`) и дедупликация событий по `seq` (`CycleSeqDeduper`) в `cycle/connection.ts` + сброс таймеров/`busy` в `cycle/store.tsx`. В `session.py` добавлены `fh.flush()` в `_append_jsonl`, `read_jsonl_diagnostics()` и `diagnose_session_journals()` (все записи уже используют `atomic_write_bytes(..., mode=0o600)`). В `children.py` гарантировано освобождение слотов `_live` и фиксация причины завершения при любом исключении в `_run_batch`, включая `cycles_exhausted`.
- **IPC 5 и безопасный импорт пресетов (W3, `W049-09..11`):** расширен IPC-контракт операцией `presets.import` (`confirmation: native`, `boolean`-параметр `presetImportTrust`) и RPC `preset.chooseArchive` (нативный `dialog.showOpenDialog` с проверками расширения, обычного файла без симлинков, размера `1..20 MiB` и одноразового токена `archiveId` без передачи абсолютного пути в renderer). Добавлены ленивый диалог `ImportPresetDialog.tsx` (`3.95 kB`) с предупреждением о `--trust` и `refs_only`, кнопка `Импорт…` в `PresetsSection.tsx` и тесты безопасности `tests/bridge-presets-import.test.ts`.
- **Ревизия хвостов (W4, `W049-12..14`):** зафиксирована разбивка `scripts/unwired-allowlist.json` (39: 15 `distributed*`, 15 серверных/внешних, 9 кандидатов на `0.1.5.0`) и аудит `BACKLOG.md` (остаётся только `S136-08` по явному запросу владельца). Визуальный прогон `mockups-visual.spec.ts --workers=1` — 21/21 PASS.

## v0.1.4.8

Внутренняя версия `0.1.19`.

- **Чистка и слияние дублей (W1, `W048-01..06`):** удалены дубли `settings/ui/icons.tsx` и `settings/ui/SquidAvatar.tsx` (все импорты переведены на канонические `components/icons.tsx` и `components/SquidAvatar.tsx`). `components/PermissionCard.tsx` переведён на собственные иконки и токены без `lucide-react` при полном сохранении безопасности. Удалён неиспользуемый legacy-слой (`LegacyWorkspace.tsx`, `core/{Center,LeftDock,RightInspector}.tsx`, `components/DiffViewer.tsx`, `tests/ui/workspace.test.tsx`). Настройки перегруппированы с 13 вкладок в **6 понятных разделов** (*Общее и вид*, *Модели и ключи*, *Субагенты и права*, *Пресеты*, *Инструменты*, *Данные и диагностика*) с раскрываемыми блоками и сохранением всех `LEGACY_MAP` deep links.
- **Единая дизайн-система (W2, `W048-07..10`):** в `styles/tokens.css` зафиксированы типографическая шкала (`11/12/13/14/16/20/24 px`), шаг отступов (`4/8 px`), 3 радиуса (`8/12/16 px`) и контраст `--fg-2`/`--fg-3` WCAG AA ≥ 4.5:1 во всех 4 темах. В `styles/primitives.css` добавлены единые `.sq-empty`/`.sq-loading`/`.sq-error-box`. Убраны двойные рамки карточек и дубли CSS в `app.css`, `chat.css`, `inspectors.css`, `cycle.css` и `settings-mode.css`.
- **Полировка экранов (W3, `W048-11..16`):** исправлен пустой блок иконки в футере сайдбара, адаптивная сетка пресетов, единая высота кнопок в карточках решений, тональное разделение `.si-file`/`.si-empty` в правой панели.
- **Визуальный аудит глазами (W4, `W048-17..19`):** `e2e/mockups-visual.spec.ts` расширен проверкой узких окон `360px`/`768px` без горизонтального переполнения (`dark` и `light`). По скриншотам исправлены 6 багов: размер `<h1>` в шапке (`14px` с ellipsis), отступ иконок в `.hc-line-toggle`, обрезка подписи пресета, резкая белая рамка фокуса `DecisionCard`, внутренняя рамка `textarea` в композере и утечка `planBeforeEdit = true/false` в русском UI.

## v0.1.4.7

Внутренняя версия `0.1.18`.

- **Настраиваемые лимиты субагентов и цикла (`W047-01..05`):** добавлена секция `[subagents]` (`max_parallel`, `max_spawns_per_call`, `max_live`) с валидацией и пробросом в `ChildManager`; добавлены опциональные `no_progress_read_only_steps` и `repeated_actions_read_only` + мягкое предупреждение за 2 шага до стопа по стагнации; в `--non-interactive` журнал `floor_denied` различает повторный отказ того же действия и разные заблокированные действия (`same_action`).
- **Событие протокола `todo.updated` (`W047-11`):** эмит из `todo_write` через `child_observer`, учёт в `_idle.record_progress()`, валидация в `cycle_protocol.py` / `protocol.ts` / `normalizer.ts` и заполнение `r.tasks` в Desktop reducer для реального счётчика «Задачи N/M».
- **UX и правая панель (`W047-06..10, 14`):** раскрытие `+N` в `CycleFeed`, `PlanCard` и `ContextXray`; полный заголовок задачи с CSS ellipsis и `title`; внутренний скролл и мягкая `:focus-visible` рамка у `DecisionCard`; счётчик открытых `Findings` и переключатель циклов папки в `CycleRightPane`. `EngineBadge.tsx` сохранён (используется тестом `offline-degradation.test.tsx`).
- **Пресеты (`W047-12`):** после `presets.apply` с созданной сессией окно переключается на тред `session:<id>`. Импорт `presets.import --trust` отложен до контракта IPC 5.

## v0.1.4.6

Внутренняя версия `0.1.17`.

- **Desktop-оболочка по макетам (`W046-05..13, 15`):** форма `Start cycle` заменена на composer (Enter запускает цикл с `{text, approval, phase, budget}`), добавлены меню режимов доступа/срока и модалка полного доступа с подтверждением. Карточки решений (вопрос, разрешение с построчным diff, план) показываются на месте composer.
- **Лента и правая панель (`W046-08/12`):** убраны `HarnessChibi`, пилюли «Фейковое ядро» над composer и тяжёлые карточки `CyclePanel` из ленты. `GlobalCycleRail`, `StatusCard` (Stop/Interrupt/Resume/экспорт), `ContextXray`, `FindingsCard` и `RewindTimeline` перенесены во вкладку `cycle-status` правой панели (`CycleRightPane`); в composer-доке остались только уведомления восстановления связи, очередь follow-up и ошибки.
- **Настройки, субагенты и пресеты (`W046-04, 14`):** настройки переведены в режим окна с поиском и разделами, добавлены редактор шаблонов субагентов и диалог/карточки пресетов с честными уведомлениями для web-preview и native.
- **Визуальные правки и контраст:** водяной знак-кальмар увеличен до макетного размера (~120 px), кнопка «Включить» переведена на токен `--bad-fg` (контраст 4.63–6.24:1), пустой экран выровнен в один столбец.
- **Проверки:** `mockups-visual` (9 состояний × 2 темы), `shell-composer`, `cycle-visual` и `first-five-minutes` (14 шагов в sandboxed Electron) зелёные; `unwired_guard`, `rename_guard`, `secret_scan`, `check-docs`, `typecheck` и `build` без ошибок.

## v0.1.4.5

Внутренняя версия `0.1.16`. Основа — [ревью и ручное использование 0.1.15](docs/sqwidix-v0.1.4.5/REVIEW.md).

- Все команды находят `harness.toml` проекта от текущей папки вверх до корня git; `doctor` показывает, какой конфиг выбран. Новые флаги `--approval` и `--phase` в `run` и `chat`; `--mode` работает как устаревший алиас. Подсказка при остановке называет флаг, который снимает причину.
- Файлы сессии создаются с правами `0600`, каталоги — `0700`; права старых сессий исправляются при возобновлении. В `--non-interactive` нарушение жёсткого запрета возвращается модели как `denied`, остановка — после двух отказов подряд. Карточка итога берёт изменения из журнала записей. Повтор действия: одно предупреждение, затем остановка.
- `sqwidix chat`: режим подтверждений больше не включает intake, intake — только по `--intake`/`/intake` и без выдуманных ответов. Мутирующие команды при занятом воркере отклоняются, новая задача предлагает очередь. `/status` без дублей, `/btw` отвечает текстом.
- Desktop: у панели цикла появились стили; Send с задачей открывает Start cycle, заметка — через «+ → Заметка». Язык интерфейса по системной локали.
- Проверки: CLI-smoke на mock-провайдере и guard неподключённых модулей в CI. README и `AGENTS.md` описывают Sqwidix, правила swarmdeck перенесены в `backend/AGENTS.md`; лицензии указаны явно (ядро и `harness-remote` — MIT, Desktop — AGPL-3.0-or-later).

## v0.1.4.4

Внутренняя версия `0.1.15`. Публикация не выполнена.

- Укреплены Linux-изоляция, запись изменений, загрузка Git-плагинов и обработка перенаправлений. Проверки отказов, повторов, claim и восстановления выполняются в рабочем цикле.
- В терминале подключены проверка доверия, диагностика, реестр MCP, память с ручным подтверждением, закладки и Sprint по времени. Параметры времени и шагов сохранены; ядро не получило зависимостей.
- В Electron отдельно работают `/btw`, подсказки, статусы и нативные точки отката. HTML-карточки ограничены разрешённой разметкой, а начальный JS-чанк разбит на ленивые модули.
- Добавлены сквозные сценарии и безопасный предпросмотр уборки старых worktree. Автоматический nightly на push использует сценарий HTTP 502 без живого провайдера.

## v0.1.4.3

В разработке, не опубликована. Внутренняя версия ядра и Desktop: `0.1.14`.

- **Глубокий Linux sandbox (`bwrap`/`seccomp`/`Landlock`/systemd, 5 пунктов):** запуск проверочных подпроцессов в transient systemd user scope с `KillMode=control-group` (`H08-S04-06`), чистый stdlib BPF `seccomp`-фильтр `no_network` с `--check` и fail-closed кодом `126` (`H08-S08-10`), `bwrap` `privateLoopback` с маскированием кредов `/dev/null` и пробросом `/etc/resolv.conf` (`H08-S09-02`), read-only `git-common-dir` и CoW `bwrap --overlay` с показом удалений `D` и замен `R` (`H08-S09-03`), fail-closed `exec_sandbox` с `O_NOFOLLOW`, `(st_dev, st_ino)` и отказом на `st_nlink > 1` (`H08-S10-13`).
- **Эволюция `AcceptanceBoard`, shadow git и MCP Ledger (6 пунктов):** общий bare-ish `ShadowGitStore` с дедупликацией `objects/` и pruning осиротевших refs (`H08-S03-06`), `McpLedger` с маркер-блоками, приоритетом пользовательских записей и проверкой хешей на старте (`H08-S07-05`), структурированные `evidenceRefs` с верификацией артефактов (`H08-S07-07`), стагнация по SHA-256 отпечатку дефектов + опциональная Ed25519-подпись плагинов и неизменяемый `CapabilityCeiling` (`H08-S07-08`), пост-ревью проверка `review-impact` (`H08-S08-03`), `EvidenceSpan` (±3 строки), 4-паттерновый детектор стагнации, `Watchdog` A20 от исходного `created_at` и ровно-1 ретрай по `idempotency_key` (`H08-S10-14`).
- **Многовкладочный UI, cron extras, opt-in память и clean-room UX (8 пунктов):** opt-in `/memory inbox` (off по умолчанию, только `propose` для агента, `0600`) (`H08-S01-10`), двустороннее зеркало `MEMORY.md` с сохранением ручных блоков и SQLite FTS5 поиском (`H08-S10-04`), Zero-Step Preflight (<150мс, 0 шагов LLM) + не-мутирующая подсказка раскладки `EN <-> RU` (`H08-S04-08`), destination-bound эфемерные HMAC-SHA256 теги секретов и адаптация edit-подсказок под семейство моделей (`H08-S04-10`), облегчённый TTSR (`ttsr.py`) на regex/AST (`H08-S05-07`), идемпотентный `turn_id`, `focus_wait`, L1-пресеты (`report_only`/`draft_only`/`watch_only`) и `public_safe_text` в `cron` (`H08-S07-09`), `advisory file claims` + жёсткая блокировка мутирующего Git при чужом активном шаге (`H08-S08-05`), вертикальный `CheckpointRail` в Electron UI (`H08-S08-06`).

## v0.1.4.2

В разработке, не опубликована. Внутренняя версия ядра и Desktop: `0.1.13`.

- **Чат, Electron UI и клавиатура (13 пунктов):** единый ephemeral `/btw` (`H08-S01-11` + `H08-S04-16`: `_DenyAllToolset`, max 2 steps A20, сохранение KV-кэша в `sqwidix chat` и Electron UI), стек Escape-слоёв `openLayers` (`H08-S02-05`), структурированный `plan → build` handover (`H08-S02-07`), неблокирующие suggestion-чипсы (`H08-S02-08`), карточки с `sandbox="allow-scripts"` и проверкой человеческого жеста + опциональный `Sprint`-режим A20 (`H08-S04-09`), сворачивание крупных вставок в `[Pasted text #n]` и разделение `Ctrl-S`/`Enter` (`H08-S04-17`), скрытие пустых сессий + уточнение подсказки прерывания + изоляция MCP-секретов пользователя (`H08-S05-09`), детектор конфликтов горячих клавиш `/keys` (`H08-S06-02`), санитизация ANSI/OSC в `sqwidix chat` (`H08-S07-02`), кнопка «Цитировать в ввод» в Electron UI (`H08-S07-06`, без Design Mode), двухуровневый классификатор простоя `120s/600s` `stalled` в `sqwidix chat` и `sqwidix web` (`H08-S08-02`), ленивая загрузка `docs/harness/index.md` с `mtime`/`stat`-кэшем (`H08-S08-04`).
- **Чекпоинты, `/rewind` и worktrees (4 пункта):** единый `/rewind` (`H08-S01-07` + `H08-S03-10`: 3 режима отката, закладки `/resume save <tag>`, просмотр ходов, edit-and-resend и fork), автоуборка немодифицированных worktree `maybeCleanup` (`H08-S01-08`), CoW-снапшоты через временный приватный `GIT_INDEX_FILE` и `<dead-end-note>` (`H08-S10-10`).
- **Инструменты, провайдеры и completion-gate (7 пунктов):** ссылки `env:VAR_NAME` и `!command` резолвер секретов в памяти (`H08-S05-04`), опциональный `hashline`-режим в `edit` (`H08-S05-05`), 1-строчный `shell-mismatch-hint` и подсказки нативных инструментов (`H08-S05-06`), опциональная rate-limited проверка ключа при сохранении и удержание кастомных gateway `headers` в хостовом слое (`H08-S08-12`), буферизация `start` при failover + типизированные кулдауны (`auth` 6 ч, `daily_cap` до `00:00 UTC`, `rate_limit` 60 с) + zero-cost проверка эндпоинтов в `doctor` (`H08-S09-05`), диагностика битого JSON аргументов и `archive_read` без неявного non-stream retry (`H08-S09-06`), одноразовый `completion-gate` перед `finish` (`H08-S10-02`).

## v0.1.4.1

В разработке, не опубликована. Внутренняя версия ядра и Desktop: `0.1.12`.

- **Безопасность, права, JEV и сеть (20 пунктов):** `ScoreAuthorization` + `prompt-user` (`H08-S01-06`), `explicitActions` (`H08-S01-09`), композитные policy rails + `EnsembleSecurityAnalyzer` (`H08-S02-01`), XML-delimiters и нормализация обфускации в JEV (`H08-S03-08`), `ProtectedController` floor (`H08-S03-09`), `_shell_secret_dumps.py` + `GitHold` (`H08-S04-14`), двухступенчатый `destructive_command_refusal` Deny/Reflect (`H08-S06-01`), закрытие записи Git-метаданных (`H08-S06-08`), хостовая классификация риска MCP и `~/Documents`/`~/Desktop` (`H08-S08-08`), точная привязка грантов + `neverBlanket` без авто-stash (`H08-S10-01`), `realpath`-защита памяти и `inspect`/`mutate` (`H08-S10-05`), самопроверка границ песочницы и `full`/`partial` completeness (`H08-S01-03`, `H08-S03-05`), локальный скоупинг `network=deny` (`H08-S02-09`), SSRF-нормализация hex/octal/decimal IPv4 + IP pinning + per-origin approvals + high-entropy query (`H08-S04-12`), trust discovery + глубины доверия + `--approve`/`--no-approve` (`H08-S01-04`, `H08-S05-01`), санитизация ANSI/bidi (`H08-S05-02`), `inherit_mcp_config` и preflight инструментов (`H08-S02-03`), `RLIMIT_AS`/`RLIMIT_CPU` для локальных MCP и `SecretManager` (`H08-S09-08`).
- **Плагины и хуки (11 пунктов):** `plugin-integrity` (`H08-S02-02` + `H08-S10-12` + `H08-S10-15`: canonical `package-digest`, внешнее хранилище грантов, throwaway git SHA pin, audit `argv+sha256`, worktree symlink self-check), update-diff consent (`H08-S01-05`), `sqwidix plugins inspect --deep` AST (`H08-S03-07`), argv-only + 5с stalled check (`H08-S07-04`), пре-инсталляционный сканер безопасности + fail-closed redaction env (`H08-S10-03`), content-addressed ключи хуков `v1:...` + `sqwidix hooks doctor`/`disable --broken` (`H08-S01-01`), `HookRuntimeObserver` (`H08-S02-06`), события `Interrupt` и `PermissionResult` (`H08-S04-03`), приватный снимок скриптов хуков `<session>/guardrails/` (`H08-S06-11`).
- **Локальный планировщик cron и блокировки (5 пунктов):** `owner_started_at` из `/proc/<pid>/stat` в `handoff.py` и `cron_store.py` (`H08-S02-04`), ограниченный `catch_up` с блокировкой при импорте/синхронизации/смене профиля (`H08-S08-09`), контракт preflight `check` (`0`/`1`/`2+`/timeout) + retry `ETXTBSY` (`H08-S09-07`), `executionId` lease-fencing + startup recovery + запрет запуска paused (`H08-S10-06`), жёсткий отказ исходящих мутаций (`git push`, write `gh`, `publish`) + локальная ветка + `realpath`/`XDG_*` (`H08-S10-09`).
- **Ядро цикла, кэш, протокол и crash-recovery (14 пунктов):** `prefix-cache-compaction` (`H08-S03-01` + `H08-S03-02` + `H08-S06-06`: `polling`-окно микро-компакции, `ClosedWindow` строго внутри polling, `PromptPrefixPin`), единый `RepeatGuard` (`H08-S06-12` + `H08-S10-08`), `no_progress_circuit_breaker` для `goal` (`H08-S06-10`), `takeOverStdout` и append-only `context_edit` (`H08-S05-08`), fail-closed квитанции/снимки с `0600` и `refuse, never downgrade` (`H08-S05-10`), хостовые статусы `summary_cards.py` (`H08-S06-05`), `-c core.fsmonitor=false -c core.quotePath=false` (`H08-S07-03`), `requested_model`/`model_fallback` и `workspace_status`/`effects_may_repeat` (`H08-S08-11`), Crash Recovery с `file_evidence` (`st_dev`/`st_ino`) и запретом слепого авто-реплея (`H08-S09-01`), `auto_background_timeout_ms` (`H08-S06-04`), трёх-осевая таксономия живости воркеров + `checked-seat-stop` + прогресс `wait_children`/ACP (`H08-S10-11`).

## v0.1.4.0.7

В разработке, не опубликована. Внутренняя версия ядра и Desktop: `0.1.11`.

- Удаление Tauri/Rust Desktop (вариант A по решению владельца, Electron остаётся единственным десктопным клиентом): удалены `harness-app/src-tauri/`, `harness-app/e2e-tauri/`, `@tauri-apps/cli` и все Tauri-сборки/проверки в CI (`release-desktop.yml`, `acceptance.yml`), `scripts/run-bench-matrix.sh` (пересчитана на 8/8: `core wheel server backend pg_roundtrip frontend desktop_engine electron`), `scripts/gen_secret_paths.py` и документации.
- Сохранение точечного системного Rust вне GUI: `harness/src/harness/rust_supervisor.rs` и `backend/scripts/h_rust_supervisor.rs` (под прямой компиляцией `rustc`, без Cargo/Tauri).
- Релизный конвейер переведён на Electron-only (`8` вложений Draft Release: 2 `.deb` + 2 `.spdx.json`, `SHA256SUMS` из `4` строк, подпись `cosign`, 2 документа).

## v0.1.4.0.6

Внутренняя версия ядра и Desktop: `0.1.10`.

- Локальный планировщик задач (`S138-09`, off по умолчанию, чистая MIT/stdlib-реализация): `cron_schedule.py` (подмножество RFC 5545 `FREQ=DAILY`/`FREQ=WEEKLY`/`BYDAY`, строгий IANA `zoneinfo` с корректной обработкой spring-forward/fall-back DST, политики `catch_up`, бюджет строго `seconds`/`steps` по A20), `cron_store.py` (`0700`/`0600` хранилище без симлинков, at-most-once `O_CREAT|O_EXCL` claim, доставка `local` и `telegram`), `cron_runner.py` и команда `sqwidix cron` (`status`, `enable-scheduler`, `disable-scheduler`, `add`, `list`, `enable`, `disable`, `validate`, `tick`, `history`).

## v0.1.4.0.5

Внутренняя версия ядра и Desktop: `0.1.9`.

- Тонкая web-поверхность наблюдения SSE/WebSocket (S138-05) и аутентификации (S138-06) в `sqwidix-remote`: `web_auth.py` (запрет wildcard-bind, одноразовый стартовый URL-токен → подписанная `HttpOnly`/`SameSite=Lax` cookie с `Secure` на HTTPS, `PairingStore` с `0600` и защитой от перебора, `Host`/`Origin` fence), `web_stream.py` (`ReplayRing` с `(epoch, seq)` и `truncation_watermark`, SSE + stdlib RFC 6455 WebSocket, только `status`/`review`/`steer` без чата/записи) и `web_gateway.py` + подкоманда `sqwidix web`.
- Вкладки осмотра разговора в Desktop/Studio UI (S134-15): 8 read-only вкладок (`files`, `commits`, `planner`, `terminal`, `browser`, `usage`, `project`, `tasklist`) в lazy `ConversationTabsPanel` и ограниченный resizable split `30%`–`65%` (pointer + клавиатура) без переполнения узких экранов.

## v0.1.4.0.4

Внутренняя версия ядра и Desktop: `0.1.8`.

- Сокращение OSS-ядра CLI и вынос extra-плоскости (S133-14): в базовом пакете `sqwidix` оставлены 9 ключевых команд (`run`, `chat`, `sessions`, `surfaces`, `doctor`, `init`, `status`, `cancel`, `plan`), добавлен контракт плагинов `CliPlugin`/`CliContext` (`sqwidix.cli_plugins`), локальные `cli_extras` и отдельный пакет `sqwidix-remote` (`harness-remote/`) с 17 вынесенными модулями (`server`, `sync`, `self-install`, `parity`, `desktop-*`, `execution-policy`, `sidecar`, `handoff`) и проверкой `minimal_cli_wheel.py`.
- Переключатель бэкендов в Desktop/Studio UI с per-backend scoping (S134-01): добавлены `backends.ts`, `BackendSwitcher.tsx`, изоляция настроек, LLM-профилей (API-ключи только в памяти), MCP, автоматизаций и режима cycle engine на бэкенд со строгой валидацией URL.

## v0.1.4.0.3

Внутренняя версия ядра и Desktop: `0.1.7`.

- Неблокирующий local turn в `sqwidix chat` (S133-09): задача выполняется в фоновом worker-потоке через `run_task`, промпт остаётся доступен; добавлены `/queue` (FIFO до 8 задач, `--queue-limit`), `/status`, `/steer` (через `SteerStore` + `LocalSteerTransport`), `/stop-worker [--clear]`, Ctrl-C семантика и флаг `--blocking-turn` для синхронного режима.
- Структурированные карточки итога из `finish` (S133-11): `summary-card.json` (схема v1, атомарная запись `0600`, best-effort событие `summary_card` / `summary_card_failed`), команда `sqwidix sessions card <session_id> [--json|--html]`, безопасный HTML-рендеринг со строгим CSP и экранированием без скриптов.

## v0.1.4.0.2

Внутренняя версия ядра и Desktop: `0.1.6`.

- В интерактивном цикле профиль `simple` включён по умолчанию. После каждого шага доступен снимок рабочей папки для `/undo` и `/redo`. Прежний реестр циклов, откат и экспорт доступны в профиле `advanced`.
- Команды `sqwidix recipe validate`, `render`, `run` и `deeplink` работают с рецептами в YAML и JSON. Запуск требует доверенной папки. Повтор после неудачной проверки доступен для команд, явно разрешённых в конфигурации хоста.
- Реестр расширений проверяет совместимость по `engines`. Для пакетов добавлены проверка SHA-256 и согласование запрошенных прав. Общий индекс описывает скиллы, команды, хуки и MCP-серверы.
- Сценарий `EDIT-01` проверяет правку существующего модуля по тестам и списку допустимых изменений. После неудачной проверки предусмотрена вторая попытка.

## v0.1.4.0.1

- Главная фича: автодробление широкого плана на зоны по владению файлами (union-find, пересечения — ошибка до spawn), волновой runner 2–3 зоны в изолированных worktree, самодостаточные брифы с sha256, последовательный merge с проверкой ownership и post-merge проверками, машинный отчёт `zones.json`/`PLAN-RUN.md`. Зоны запускает внутренний `spawn_zone`; модельный `spawn` не может породить `implementer`.
- Права: единый движок `[permissions]` и `.harness/policy.toml` (prefix/glob/линейный regex, last-match-wins, `deny` до JEV, path-glob только внутри workspace); сохранённые решения `once/always/reject` с project-store `0600` и policy epoch; события прав пишутся в `session.jsonl`.
- Приёмка: `AcceptanceBoard` с ревизиями — `tool_result` закрывается только успешным вызовом в текущей ревизии, steer и замечание ревьюера повышают ревизию, `finish` блокируется open/blocked критериями.
- Делегирование child-разговором: `target`, `isolation`, обязательный `brief`, `isolation_note` при деградации, `parent_conversation_id`; worktree-изоляция без тихого перехода в shared.
- Инструменты и контекст: `sqwidix compare` (Arena-lite) с diff/метриками и ручным `pick`; несколько источников скиллов (`sqwidix`/`claude`, `0600`, HTTPS-only); path-triggered rules в `extended_content` результата инструмента с dedupe.
- Исправления интеграции: события прав больше не создают псевдо-агента в `sessions list`; worktree-план вынесен в ядро (S136-02); user-level path-rules не теряются при включённых `[instructions]`.
- Release: тег `v0.1.4.0.1` соответствует внутренней semver-версии `0.1.5`; артефакты 0.1.5 (Cargo принимает только три числовых компонента).

## v0.1.4.0

- Собраны 75 принятых предложений из серии аудитов 0.1.3.2–0.1.3.9 (фазы A–M): A20 — бюджеты только время и шаги, токены нигде не лимит; пустые ответы и обрывы вывода — отдельные классы без штрафа K2; повторы действий, no-progress и truncated-write guard; system-reminder канал; финальный ход.
- Провайдеры и надёжность: сохранённые LLM-профили `[profiles.*]` с probe и переключением `/model`; маршруты architect/editor; человеческие approvals, auto-approve по классам и жёсткий пол SAFETY; ACP stdio-сервер; Streamable HTTP MCP за network_gate; секреты ACP только в памяти.
- Субагенты: фоновый spawn с событием завершения, JSON-схемы результатов ролей, возобновляемые рецепты, deny-list/inject_agents_md, спавн-гарды; реальная изоляция worktree.
- Контекст и инструкции: иерархия AGENTS.md, glob-правила fail-closed, @path/@dir с artifact offload, модельная компакция; план/билд режимы с plan_write и waiting_plan, goal-verifier по свежим tool-доказательствам.
- Инструменты: code-map, SEARCH/REPLACE edit с fallback на write, фоновые read-only инструменты, skill base dir, opt-in auto-commit; строгий импорт skill-архивов и opt-in vision.
- Архитектура: минимальный исполнимый профиль, граница ядро/продукт, optional distributed, карта расширений `docs/harness/РАСШИРЕНИЯ.md`, workspace trust gate.
- Desktop: токен-лимиты убраны из UI (A20), фикс нормализаторов Rust/TS для новых полей question, ретраи 5xx по S138-07.
- Release: тег `v0.1.4.0` соответствует внутренней semver-версии `0.1.4`; артефакты 0.1.4.
- Проверки: полный сьют 2902 passed; корпус 6/6 (CAN-02 model — безлимитный прогон по решению владельца); матрица 10/10; acceptance.yml + nightly.yml зелёные.

## v0.1.3

- Точные коррекции протокола: отклонённый финальный ответ получает подсказку по классу нарушения — нативный вызов инструмента (DSML/`tool_calls`), неэкранированные переносы внутри строки JSON или плоское действие кроме `finish`. Код ошибки (`invalid_json`/`invalid_schema`) и строгость не изменились: плоский `write` — ошибка, действия из рассуждений не исполняются, коррекция остаётся шагом в общих лимитах.
- Системное сообщение ограничивает самопроверку: после записи — одно проверяющее действие и `finish` с явными ограничениями; повторные проверки без новой информации не нужны.
- `checks/corpus.py summary` собирает журнал корпуса из `result.json` (markdown и JSON, детерминированный порядок, пометки `missing_result`/`unreadable_result`, exit 2 на нечитаемый файл). Ручная правка цифр больше не нужна.
- `checks/run_corpus.sh` — корпус одной командой: профили × сценарии, health gate провайдера перед каждым кейсом, один санкционированный повтор для `model_error` с подтверждённой внешней классификацией (`retry-*`), финальная сводка, `--dry-run`, exit 0/1/2.
- `checks/corpus.py health` — проверка доступности провайдера и наличия Model ID в каталоге до траты токенов (exit 0/1/2).
- `scripts/run-bench-matrix.sh` — исполняемый рецепт стендовой матрицы: снимки из `git archive`, `TMPDIR` wheel-сьюта на диске, apparmor/userns для Electron и Tauri, автоматический поиск Node.js для `REPO-05` (`^22.22.2 || ^24.15.0 || >=26`) с явной причиной до обращения к модели; `--print-plan`.
- `REPO-04` проверяет фактический объём изоляции: сценарий пишет `netns_inode`, раннер сравнивает со своим, сетевое действие обязано дать `ENETUNREACH`; при недоступном `unshare -n` фиксируются точная ошибка и ограничение с условием повторной проверки.
- CI исполняет браузерные артефактные проверки (`browser_artifacts`) с установленным Playwright, без пропуска. [Руководство v0.1.3](docs/sqwidix-v0.1.3/USER-GUIDE.md)

## v0.1.2

- Штатный запуск без подсказки оператора: система сама требует ровно один финальный JSON `action/params` с плоским `finish` для завершения. Пустой финал, неверный JSON и нарушение схемы получают одну короткую типизированную коррекцию в общих лимитах; коррекция при обрыве ответа называет лимит вывода.
- Потолок вывода `max_output_tokens` (по умолчанию 16384) и `timeout` задаются в профиле `[model]`. Исходные задачи генерации проходят через `run --non-interactive` без ручной подсказки о JSON.
- Восстановление: одну сессию продолжает один запуск (`session_busy` при конкуренции), подтверждённая запись учитывается один раз, контрольные точки v0.1.1 продолжаются текущей версией. При неизвестном исходе остановленного действия Desktop показывает причину и шаг и запрашивает решение перед повтором.
- Проверки артефактов корпуса (SVG, факел, патруль, часы) выполняются независимо от исхода CLI с положительными и дефектными фикстурами; корпус и smoke делегирования запускаются повторяемыми командами `checks/run_can.sh` и `checks/run_smoke.sh`.
- Действия принимаются только из финального ответа: содержимое поля рассуждений не исполняется. Отказы неподключённых инструментов остаются честными ошибками инструмента. [Руководство v0.1.2](docs/sqwidix-v0.1.2/USER-GUIDE.md)

## v0.1.1

- CLI показывает доступность каталога и наличие точного Model ID. По явному запросу `doctor --test-generation` выполняет одну короткую проверку генерации.
- Обработка ошибок различает доступ, квоту, временное ограничение запросов, сбой сервера, таймаут, обрыв соединения и неизвестный расход. Ожидание учитывает бюджет, дедлайн и `Retry-After`.
- `run --non-interactive` фиксирует допущения, объясняет остановку перед обязательным согласованием и указывает, как продолжить с контрольной точки. Действия принимаются из финального JSON-ответа.
- Electron и Tauri показывают диагностику, задержку, отмену ожидания, резервную модель и доступность контрольной точки на русском и английском. Кнопки диагностики доступны с клавиатуры.
- Поставка охватывает Linux x64 и arm64. [Руководство v0.1.1](docs/sqwidix-v0.1.1/USER-GUIDE.md)

## v0.1.0

- Базовая версия с локальным CLI и двумя вариантами Desktop для Linux x64 и arm64. [Руководство v0.1.0](docs/sqwidix-v0.1.0/USER-GUIDE.md)
